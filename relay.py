#!/usr/bin/env python3
"""Telegram <-> Notion relay. Disabled until explicitly configured and reviewed."""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta

IN_DB = "12c375bc-2f76-4905-91f4-3a97fafed628"
OUT_DB = "54af158a-9314-444a-b6be-8342a4753642"
MSK = timezone(timedelta(hours=3))
API_TIMEOUT = 10
READ_ATTEMPTS = 3
MAX_RETRY_WAIT = 5
MAX_READ_PAGES = 10
INCOMING_MODES = {"polling", "external_webhook"}


class RelayError(RuntimeError):
    """A safe diagnostic: never includes credentials, URLs or message text."""


def req(url, data=None, headers=None, method=None, *, safe=False, operation="API"):
    body = json.dumps(data).encode() if data is not None else None
    attempts = READ_ATTEMPTS if safe else 1
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=body, method=method)
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        delay = 0.25 * (2 ** attempt)
        try:
            with urllib.request.urlopen(request, timeout=API_TIMEOUT) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            retryable = error.code == 429 or 500 <= error.code < 600
            if not safe or not retryable or attempt == attempts - 1:
                raise RelayError("%s: HTTP %s" % (operation, error.code)) from None
            retry_after = (error.headers or {}).get("Retry-After")
            if retry_after is not None:
                try:
                    delay = max(0, float(retry_after))
                except ValueError:
                    raise RelayError("%s: invalid Retry-After; stopped" % operation) from None
                if delay > MAX_RETRY_WAIT:
                    raise RelayError("%s: Retry-After exceeds retry budget; stopped" % operation) from None
        except (urllib.error.URLError, OSError, ValueError):
            if attempt == attempts - 1:
                raise RelayError("%s: transport or response failure" % operation) from None
        time.sleep(delay)


class Client:
    def __init__(self, telegram_token, notion_token):
        self.telegram_token = telegram_token
        self.notion_headers = {
            "Authorization": "Bearer " + notion_token,
            "Notion-Version": "2022-06-28",
        }

    def tg(self, method, **params):
        response = req(
            "https://api.telegram.org/bot%s/%s" % (self.telegram_token, method),
            data=params, safe=method in {"getUpdates", "getMe", "getWebhookInfo"},
            operation="Telegram " + method,
        )
        if not isinstance(response, dict) or response.get("ok") is not True:
            raise RelayError("Telegram %s: API did not confirm success" % method)
        return response.get("result")

    def notion(self, path, data=None, method="POST"):
        safe = method == "GET" or (method == "POST" and path.endswith("/query"))
        response = req(
            "https://api.notion.com/v1/" + path, data=data,
            headers=self.notion_headers, method=method, safe=safe,
            operation="Notion %s %s" % (method, path.split("/")[0]),
        )
        if not isinstance(response, dict) or response.get("object") == "error":
            raise RelayError("Notion: invalid or error response")
        return response


def results(response):
    rows = response.get("results")
    if not isinstance(rows, list):
        raise RelayError("Notion: missing result list")
    return rows


def read_all(client, path, data=None, method="POST"):
    collected, cursor = [], None
    for _ in range(MAX_READ_PAGES):
        payload = dict(data or {})
        payload["page_size"] = 100
        if cursor:
            payload["start_cursor"] = cursor
        if method == "GET":
            response = client.notion(
                path + "?" + urllib.parse.urlencode(payload), method="GET")
        else:
            response = client.notion(path, payload)
        collected.extend(results(response))
        if not response.get("has_more"):
            return collected
        cursor = response.get("next_cursor")
        if not cursor:
            raise RelayError("Notion: incomplete pagination")
    raise RelayError("Notion: read limit reached; stopped without assuming completion")


def record_block(record):
    text = json.dumps({"nox_relay": 1, **record}, ensure_ascii=False)
    return {
        "object": "block", "type": "code",
        "code": {"language": "json", "rich_text": [
            {"type": "text", "text": {"content": text[i:i + 1900]}}
            for i in range(0, len(text), 1900)
        ]},
    }


def records(client, page_id):
    found = []
    for block in read_all(client, "blocks/%s/children" % page_id, method="GET"):
        if block.get("type") != "code":
            continue
        text = "".join(x.get("plain_text", x.get("text", {}).get("content", ""))
                       for x in block.get("code", {}).get("rich_text", []))
        try:
            record = json.loads(text)
        except ValueError:
            if '"nox_relay"' in text:
                raise RelayError("Notion: damaged relay record; manual review required") from None
            continue
        if isinstance(record, dict) and "nox_relay" in record:
            if record["nox_relay"] != 1:
                raise RelayError("Notion: unsupported relay record version")
            found.append(record)
    return found


def append_record(client, page_id, record):
    response = client.notion("blocks/%s/children" % page_id,
                             {"children": [record_block(record)]}, method="PATCH")
    if not any(block.get("id") for block in results(response)):
        raise RelayError("Notion: record write was not confirmed")


def set_status(client, page_id, status):
    response = client.notion("pages/" + page_id, {
        "properties": {"Статус": {"select": {"name": status}}},
    }, method="PATCH")
    if response.get("id") != page_id:
        raise RelayError("Notion: status write was not confirmed")


def inbound_page(client, chat_id, message_id):
    pages = read_all(client, "databases/%s/query" % IN_DB, {
        "filter": {"property": "TG ID", "number": {"equals": message_id}},
    })
    matches = []
    for page in pages:
        entries = [r for r in records(client, page["id"]) if r.get("kind") == "inbound"]
        if not entries:
            raise RelayError("Legacy TG ID has no chat receipt; manual review required")
        same = [r for r in entries
                if r.get("chat_id") == chat_id and r.get("message_id") == message_id]
        if same:
            matches.append((page["id"], same))
    if len(matches) > 1:
        raise RelayError("Multiple pages claim the same chat/message; manual review required")
    return matches[0] if matches else (None, [])


def webhook_present(client):
    metadata = client.tg("getWebhookInfo")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("url"), str):
        raise RelayError("Telegram webhook metadata is not confirmed")
    return bool(metadata["url"])


def pull(client, chat_id):
    # Guard the operation itself, including direct callers outside main().
    if webhook_present(client):
        raise RelayError("Polling blocked by an existing webhook; webhook left unchanged")
    updates = client.tg("getUpdates", timeout=0)
    if not isinstance(updates, list):
        raise RelayError("Telegram getUpdates: missing update list")
    if any(not isinstance(u, dict) or not isinstance(u.get("update_id"), int)
           for u in updates):
        raise RelayError("Telegram getUpdates: invalid update ID")
    count = 0
    for update in sorted(updates, key=lambda u: u["update_id"]):
        message = update.get("message") or update.get("edited_message")
        if not message or message.get("chat", {}).get("id") != chat_id:
            continue
        text = (message.get("text") or message.get("caption") or "").strip()
        if not text:
            continue
        message_id = message["message_id"]
        page_id, previous = inbound_page(client, chat_id, message_id)
        if any(r.get("update_id") == update["update_id"] for r in previous):
            continue
        when = datetime.fromtimestamp(
            message.get("edit_date", message["date"]), MSK).isoformat()
        record = {"kind": "inbound", "chat_id": chat_id, "message_id": message_id,
                  "update_id": update["update_id"], "source_time": when, "text": text}
        if page_id:
            # Preserve the original properties and human edits; append the revision.
            append_record(client, page_id, record)
        else:
            response = client.notion("pages", {
                "parent": {"database_id": IN_DB},
                "properties": {
                    "Название": {"title": [{"text": {"content": text[:60]}}]},
                    "Текст": {"rich_text": [{"text": {"content": text[:1900]}}]},
                    "TG ID": {"number": message_id},
                    "Дата": {"date": {"start": when}},
                    "Статус": {"status": {"name": "Not started"}},
                },
                "children": [record_block(record)],
            })
            if not response.get("id"):
                raise RelayError("Notion: incoming page write was not confirmed")
        count += 1
    # Calling with this offset ACKNOWLEDGES updates: do it only after durable writes.
    if updates:
        client.tg("getUpdates", offset=max(u["update_id"] for u in updates) + 1, timeout=0)
    return count


def push(client, chat_id):
    queue = results(client.notion("databases/%s/query" % OUT_DB, {
        "filter": {"property": "Статус", "select": {"equals": "К отправке"}},
        "page_size": 20,
    }))
    sent = 0
    for page in queue:
        page_id = page["id"]
        text = "".join(x.get("plain_text", x.get("text", {}).get("content", ""))
                       for x in page["properties"].get("Текст", {}).get("rich_text", [])).strip()
        if not text:
            continue
        digest = hashlib.sha256(text.encode()).hexdigest()
        if len(text) > 4096:
            raise RelayError("Outgoing text exceeds Telegram limit; split it before queueing")
        entries = records(client, page_id)
        receipts = [r for r in entries if r.get("kind") == "outgoing_receipt"]
        attempts = [r for r in entries if r.get("kind") == "outgoing_attempt"]
        if any(r.get("page_id") != page_id for r in receipts + attempts):
            raise RelayError("Outgoing record page identity is missing or conflicts; manual review required")
        if receipts:
            if any(r.get("chat_id") != chat_id or r.get("text_sha256") != digest
                   or not isinstance(r.get("message_id"), int) or r["message_id"] <= 0
                   for r in receipts):
                raise RelayError("Outgoing receipt conflicts with current input; manual review required")
            set_status(client, page_id, "Отправлено")
            continue  # Repair bookkeeping without sending again or counting an old send.
        if attempts:
            set_status(client, page_id, "Ошибка")
            raise RelayError("Outgoing attempt has no receipt; delivery is uncertain; resend blocked")

        attempt = {"kind": "outgoing_attempt", "page_id": page_id, "attempt_id": str(uuid.uuid4()),
                   "chat_id": chat_id, "text_sha256": digest,
                   "started_at": datetime.now(timezone.utc).isoformat()}
        # Durable guard precedes the non-idempotent Telegram side effect.
        append_record(client, page_id, attempt)
        try:
            message = client.tg("sendMessage", chat_id=chat_id, text=text,
                                disable_web_page_preview=True)
            if (not isinstance(message, dict)
                    or not isinstance(message.get("message_id"), int)
                    or message["message_id"] <= 0
                    or message.get("chat", {}).get("id") != chat_id):
                raise RelayError("Telegram sendMessage: missing or mismatched receipt")
            append_record(client, page_id, {
                "kind": "outgoing_receipt", "page_id": page_id, "attempt_id": attempt["attempt_id"],
                "chat_id": chat_id, "message_id": message["message_id"],
                "text_sha256": digest, "confirmed_at": datetime.now(timezone.utc).isoformat(),
            })
        except RelayError:
            try:
                set_status(client, page_id, "Ошибка")
            except RelayError:
                pass  # The durable attempt still prevents a blind resend.
            raise
        set_status(client, page_id, "Отправлено")
        sent += 1  # Only new Telegram confirmations with saved receipts count.
    return sent


class ReadOnlyClient(Client):
    """Diagnostics may read only identity, webhook metadata and the two schemas."""

    def tg(self, method, **params):
        if method not in {"getMe", "getWebhookInfo"} or params:
            raise RelayError("Read-only check rejected a Telegram operation")
        return super().tg(method)

    def notion(self, path, data=None, method="POST"):
        if (method != "GET" or data is not None
                or path not in {"databases/" + IN_DB, "databases/" + OUT_DB}):
            raise RelayError("Read-only check rejected a Notion operation")
        return super().notion(path, method="GET")


def check_error(error):
    """Do not serialize arbitrary exception text or response bodies into CI logs."""
    code = re.search(r"\bHTTP ([1-5]\d\d)\b", str(error)) if isinstance(error, RelayError) else None
    result = {"ok": False, "error": "api_error" if isinstance(error, RelayError) else "invalid_response"}
    if code:
        result["http_status"] = int(code.group(1))
    return result


def check_schema(client, database_id, required_fields, required_options):
    database = client.notion("databases/" + database_id, method="GET")
    if (database.get("object") != "database"
            or uuid.UUID(database.get("id", "")) != uuid.UUID(database_id)):
        raise RelayError("Notion schema identity is not confirmed")
    properties = database.get("properties", {})
    if not isinstance(properties, dict):
        raise RelayError("Notion schema properties are not available")
    fields = {name: isinstance(properties.get(name), dict)
              and properties[name].get("type") == kind
              for name, kind in required_fields.items()}
    status_kind = required_fields["Статус"]
    status = properties.get("Статус", {})
    options = status.get(status_kind, {}).get("options", []) if fields["Статус"] else []
    actual_options = {x.get("name") for x in options if isinstance(x, dict)}
    option_checks = {name: name in actual_options for name in required_options}
    active = not database.get("archived", False) and not database.get("in_trash", False)
    return {"ok": active and all(fields.values()) and all(option_checks.values()),
            "schema_identity_confirmed": True, "active": active,
            "required_field_types": fields, "required_status_options": option_checks,
            "write_permission_verified": False, "workspace_capacity_verified": False}


def check_main(env=None):
    """Read-only preflight; RELAY_ENABLED has no effect on this diagnostic route."""
    env = os.environ if env is None else env
    incoming = env.get("RELAY_INCOMING_MODE", "polling").strip().lower()
    mode_valid = incoming in INCOMING_MODES
    report = {"mode": "read_only", "checked_at_utc": datetime.now(timezone.utc).isoformat(),
              "production_ready": False, "messages_sent": 0, "notion_writes": 0,
              "updates_polled_or_acknowledged": False, "webhook_changed": False,
              "configuration": {
                  "telegram_token_present": bool(env.get("TG_TOKEN")),
                  "notion_token_present": bool(env.get("NOTION_TOKEN")),
                  "chat_id_numeric": bool(re.fullmatch(r"-?[1-9]\d*", env.get("TG_CHAT_ID", "").strip())),
                  "incoming_mode": incoming if mode_valid else "invalid",
                  "incoming_mode_valid": mode_valid,
              }, "checks": {}}
    client = ReadOnlyClient(env.get("TG_TOKEN", ""), env.get("NOTION_TOKEN", ""))
    checks = report["checks"]
    if report["configuration"]["telegram_token_present"]:
        try:
            identity = client.tg("getMe")
            if (not isinstance(identity, dict) or identity.get("is_bot") is not True
                    or type(identity.get("id")) is not int or identity["id"] <= 0):
                raise RelayError("Telegram identity is not confirmed")
            checks["telegram_identity"] = {
                "ok": True,
                "bot_id_fingerprint": hashlib.sha256(str(identity["id"]).encode()).hexdigest()[:16],
            }
        except Exception as error:
            checks["telegram_identity"] = check_error(error)
        try:
            webhook = client.tg("getWebhookInfo")
            if not isinstance(webhook, dict) or not isinstance(webhook.get("url"), str):
                raise RelayError("Telegram webhook metadata is not confirmed")
            checks["telegram_webhook"] = {"ok": True, "webhook_present": bool(webhook["url"])}
        except Exception as error:
            checks["telegram_webhook"] = check_error(error)
    else:
        checks["telegram_identity"] = {"ok": False, "error": "missing_credential"}
        checks["telegram_webhook"] = {"ok": False, "error": "missing_credential"}
    schemas = (
        ("notion_input_schema", IN_DB,
         {"Название": "title", "Текст": "rich_text", "TG ID": "number", "Дата": "date", "Статус": "status"},
         {"Not started"}),
        ("notion_output_schema", OUT_DB, {"Текст": "rich_text", "Статус": "select"},
         {"К отправке", "Отправлено", "Ошибка"}),
    )
    for label, database_id, fields, options in schemas:
        if not report["configuration"]["notion_token_present"]:
            checks[label] = {"ok": False, "error": "missing_credential"}
            continue
        try:
            checks[label] = check_schema(client, database_id, fields, options)
        except Exception as error:
            checks[label] = check_error(error)
    passed = all(check.get("ok") is True for check in checks.values())
    webhook_found = checks["telegram_webhook"].get("webhook_present")
    report["read_checks_passed"] = passed
    report["polling_blocked_by_webhook"] = webhook_found if webhook_found is not None else "unknown"
    compatible = mode_valid and webhook_found is not None and (
        (incoming == "polling" and not webhook_found)
        or (incoming == "external_webhook" and webhook_found))
    report["selected_mode_ready"] = passed and report["configuration"]["chat_id_numeric"] and compatible
    report["local_incoming_processing"] = "none" if incoming == "external_webhook" else "polling" if mode_valid else "invalid"
    report["unverified"] = ["single_consumer_and_sender", "target_chat_access", "delivery",
                            "notion_write_permission", "notion_workspace_capacity"]
    if incoming == "external_webhook":
        report["unverified"].append("external_webhook_owner_and_delivery")
    if not passed or not report["configuration"]["chat_id_numeric"] or not mode_valid:
        report["status"], exit_code = "read_checks_failed", 1
    elif incoming == "polling" and webhook_found:
        report["status"], exit_code = "read_checks_passed_polling_blocked", 3
    elif incoming == "external_webhook" and not webhook_found:
        report["status"], exit_code = "read_checks_passed_external_webhook_missing", 3
    else:
        report["status"], exit_code = "read_checks_passed", 0
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return exit_code


def main(env=None):
    env = os.environ if env is None else env
    if env.get("RELAY_ENABLED", "").lower() != "true":
        print("relay disabled: RELAY_ENABLED=true is required after review", file=sys.stderr)
        return 2
    raw_chat = env.get("TG_CHAT_ID", "").strip()
    if not re.fullmatch(r"-?[1-9]\d*", raw_chat):
        print("relay disabled: TG_CHAT_ID must be an explicit numeric allowlist target", file=sys.stderr)
        return 2
    if not env.get("TG_TOKEN") or not env.get("NOTION_TOKEN"):
        print("relay disabled: required credentials are missing", file=sys.stderr)
        return 2
    incoming = env.get("RELAY_INCOMING_MODE", "polling").strip().lower()
    if incoming not in INCOMING_MODES:
        print("relay disabled: RELAY_INCOMING_MODE must be polling or external_webhook", file=sys.stderr)
        return 2
    try:
        client = Client(env["TG_TOKEN"], env["NOTION_TOKEN"])
        if incoming == "polling":
            got = pull(client, int(raw_chat))
        else:
            if not webhook_present(client):
                raise RelayError("External webhook mode requires an existing webhook; no polling fallback")
            got = None  # The external handler owns incoming traffic; no local ingestion claim.
        sent = push(client, int(raw_chat))
    except RelayError as error:
        print("relay failed:", error, file=sys.stderr)
        return 1
    if incoming == "polling":
        print("incoming=polling, pulled %d, sent %d" % (got, sent))
    else:
        print("incoming=external_webhook, local_polling=false, sent %d" % sent)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read-only Telegram identity/webhook and Notion schema preflight")
    arguments = parser.parse_args()
    sys.exit(check_main() if arguments.check else main())
