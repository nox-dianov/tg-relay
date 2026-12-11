#!/usr/bin/env python3
"""Telegram <-> Notion relay. Disabled until explicitly configured and reviewed."""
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
            data=params, safe=method == "getUpdates", operation="Telegram " + method,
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


def pull(client, chat_id):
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
    try:
        client = Client(env["TG_TOKEN"], env["NOTION_TOKEN"])
        got = pull(client, int(raw_chat))
        sent = push(client, int(raw_chat))
    except RelayError as error:
        print("relay failed:", error, file=sys.stderr)
        return 1
    print("pulled %d, sent %d" % (got, sent))
    return 0


if __name__ == "__main__":
    sys.exit(main())
