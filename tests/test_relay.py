import copy
import hashlib
import io
import json
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import relay

CHAT = 123456


def block(record):
    return {"id": "block", "type": "code", "code": {
        "rich_text": [{"text": {"content": json.dumps({"nox_relay": 1, **record})}}],
    }}


def decode(block_value):
    return json.loads("".join(item["text"]["content"]
                              for item in block_value["code"]["rich_text"]))


def update(update_id, message_id, text="hello", chat_id=CHAT, edited=False):
    return {"update_id": update_id, "edited_message" if edited else "message": {
        "message_id": message_id, "date": 1700000000, "chat": {"id": chat_id}, "text": text,
    }}


class FakeAPI:
    """Stateful in-memory API; no actual requests, secrets or user content."""
    def __init__(self):
        self.updates = []
        self.pages = {}
        self.blocks = {}
        self.events = []
        self.send_calls = 0
        self.fail_poll = False
        self.fail_send = False
        self.fail_create_at = None
        self.create_calls = 0
        self.fail_receipt = False
        self.fail_sent_status = False
        self.create_then_timeout = False
        self.webhook_url = ""

    def outgoing(self, text="outgoing"):
        page_id = "out-1"
        self.pages[page_id] = {"id": page_id, "outgoing": True, "properties": {
            "Текст": {"rich_text": [{"plain_text": text}]},
            "Статус": {"select": {"name": "К отправке"}},
        }}
        self.blocks[page_id] = []
        return page_id

    def inbound(self, message_id, receipt=None):
        page_id = "in-%d" % (len(self.pages) + 1)
        self.pages[page_id] = {"id": page_id, "outgoing": False,
                               "properties": {"TG ID": {"number": message_id}}}
        self.blocks[page_id] = [] if receipt is None else [block(receipt)]
        return page_id

    def tg(self, method, **params):
        self.events.append(("telegram", method, copy.deepcopy(params)))
        if method == "getWebhookInfo":
            return {"url": self.webhook_url}
        if method == "getUpdates":
            if self.fail_poll:
                raise relay.RelayError("Telegram getUpdates: HTTP 409")
            return [] if "offset" in params else copy.deepcopy(self.updates)
        self.send_calls += 1
        if self.fail_send:
            raise relay.RelayError("Telegram sendMessage: transport or response failure")
        return {"message_id": 9000 + self.send_calls, "chat": {"id": CHAT}}

    def notion(self, path, data=None, method="POST"):
        self.events.append(("notion", method, path))
        if path == "databases/%s/query" % relay.IN_DB:
            message_id = data["filter"]["number"]["equals"]
            selected = [p for p in self.pages.values() if not p["outgoing"]
                        and p["properties"]["TG ID"]["number"] == message_id]
            return {"results": copy.deepcopy(selected), "has_more": False}
        if path == "databases/%s/query" % relay.OUT_DB:
            selected = [p for p in self.pages.values() if p["outgoing"]
                        and p["properties"]["Статус"]["select"]["name"] == "К отправке"]
            return {"results": copy.deepcopy(selected[:20]), "has_more": False}
        if path == "pages":
            self.create_calls += 1
            if self.create_calls == self.fail_create_at:
                raise relay.RelayError("Notion POST pages: HTTP 503")
            page_id = "in-%d" % (len(self.pages) + 1)
            self.pages[page_id] = {"id": page_id, "outgoing": False,
                                   "properties": copy.deepcopy(data["properties"])}
            self.blocks[page_id] = copy.deepcopy(data["children"])
            self.events.append(("durable", page_id))
            if self.create_then_timeout:
                self.create_then_timeout = False
                raise relay.RelayError("Notion POST pages: transport or response failure")
            return {"object": "page", "id": page_id}
        if path.startswith("blocks/"):
            page_id = path.split("/")[1]
            if method == "GET":
                return {"results": copy.deepcopy(self.blocks[page_id]), "has_more": False}
            value = decode(data["children"][0])
            if value["kind"] == "outgoing_receipt" and self.fail_receipt:
                raise relay.RelayError("Notion PATCH blocks: HTTP 503")
            self.blocks[page_id].extend(copy.deepcopy(data["children"]))
            self.events.append(("durable", value["kind"]))
            return {"results": [{"id": "written-block"}]}
        if path.startswith("pages/") and method == "PATCH":
            page_id = path.split("/")[1]
            status = data["properties"]["Статус"]["select"]["name"]
            if status == "Отправлено" and self.fail_sent_status:
                self.fail_sent_status = False
                raise relay.RelayError("Notion PATCH pages: transport or response failure")
            self.pages[page_id]["properties"]["Статус"]["select"]["name"] = status
            return {"object": "page", "id": page_id}
        raise AssertionError("Unexpected fake API operation")

    def acknowledgments(self):
        return [event[2]["offset"] for event in self.events
                if event[:2] == ("telegram", "getUpdates") and "offset" in event[2]]


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.guard = patch("urllib.request.urlopen",
                           side_effect=AssertionError("Network disabled in offline tests"))
        self.guard.start()
        self.addCleanup(self.guard.stop)

    def test_disabled_or_non_numeric_chat_cannot_make_requests(self):
        with redirect_stderr(io.StringIO()), patch.object(relay, "Client") as factory:
            self.assertEqual(relay.main({}), 2)
            self.assertEqual(relay.main({"RELAY_ENABLED": "true", "TG_CHAT_ID": "@channel"}), 2)
            self.assertEqual(relay.main({"RELAY_ENABLED": "true", "TG_CHAT_ID": "0"}), 2)
            factory.assert_not_called()

    def test_polling_error_is_failure_and_never_reaches_push(self):
        api = FakeAPI()
        api.fail_poll = True
        output, error = io.StringIO(), io.StringIO()
        env = {"RELAY_ENABLED": "true", "TG_CHAT_ID": str(CHAT),
               "TG_TOKEN": "fixture-only", "NOTION_TOKEN": "fixture-only"}
        with patch.object(relay, "Client", return_value=api), redirect_stdout(output), redirect_stderr(error):
            self.assertEqual(relay.main(env), 1)
        self.assertIn("HTTP 409", error.getvalue())
        self.assertNotIn("fixture-only", error.getvalue())
        self.assertNotIn("sent", output.getvalue())
        self.assertEqual(api.send_calls, 0)
        self.assertFalse(any(event[0] == "notion" for event in api.events))

    def enabled_env(self, mode="polling"):
        return {"RELAY_ENABLED": "true", "RELAY_INCOMING_MODE": mode, "TG_CHAT_ID": str(CHAT),
                "TG_TOKEN": "fixture-only", "NOTION_TOKEN": "fixture-only"}

    def test_polling_guard_stops_before_getupdates_or_sending_with_webhook(self):
        api = FakeAPI()
        api.webhook_url = "https://private.example/existing-handler"
        api.outgoing()
        with patch.object(relay, "Client", return_value=api), redirect_stderr(io.StringIO()):
            self.assertEqual(relay.main(self.enabled_env()), 1)
        self.assertEqual(api.events, [("telegram", "getWebhookInfo", {})])
        self.assertEqual(api.send_calls, 0)
        self.assertEqual(api.webhook_url, "https://private.example/existing-handler")

    def test_direct_pull_also_checks_webhook_before_polling(self):
        api = FakeAPI()
        api.webhook_url = "https://private.example/existing-handler"
        with self.assertRaises(relay.RelayError):
            relay.pull(api, CHAT)
        self.assertEqual(api.events, [("telegram", "getWebhookInfo", {})])

    def test_external_webhook_mode_sends_only_and_never_polls_or_imports(self):
        api = FakeAPI()
        api.webhook_url = "https://private.example/existing-handler"
        api.updates = [update(5, 1)]
        page_id = api.outgoing()
        output = io.StringIO()
        with patch.object(relay, "Client", return_value=api), redirect_stdout(output):
            self.assertEqual(relay.main(self.enabled_env("external_webhook")), 0)
        self.assertEqual(api.send_calls, 1)
        self.assertEqual(api.acknowledgments(), [])
        self.assertFalse(any(e[:2] == ("telegram", "getUpdates") for e in api.events))
        self.assertFalse(any(e[0] == "notion" and relay.IN_DB in e[2] for e in api.events))
        self.assertEqual(set(api.pages), {page_id})
        self.assertIn("local_polling=false", output.getvalue())
        self.assertNotIn("pulled", output.getvalue())

    def test_external_mode_missing_webhook_has_no_polling_fallback_or_send(self):
        api = FakeAPI()
        api.outgoing()
        with patch.object(relay, "Client", return_value=api), redirect_stderr(io.StringIO()):
            self.assertEqual(relay.main(self.enabled_env("external_webhook")), 1)
        self.assertEqual(api.events, [("telegram", "getWebhookInfo", {})])
        self.assertEqual(api.send_calls, 0)

    def test_invalid_mode_is_rejected_before_client_creation(self):
        with patch.object(relay, "Client") as factory, redirect_stderr(io.StringIO()):
            self.assertEqual(relay.main(self.enabled_env("automatic")), 2)
        factory.assert_not_called()

    def test_external_mode_still_requires_explicit_enable(self):
        env = self.enabled_env("external_webhook")
        env.pop("RELAY_ENABLED")
        with patch.object(relay, "Client") as factory, redirect_stderr(io.StringIO()):
            self.assertEqual(relay.main(env), 2)
        factory.assert_not_called()

    def test_polling_mode_without_webhook_keeps_ingress_and_egress(self):
        api = FakeAPI()
        api.updates = [update(5, 1)]
        api.outgoing()
        output = io.StringIO()
        with patch.object(relay, "Client", return_value=api), redirect_stdout(output):
            self.assertEqual(relay.main(self.enabled_env()), 0)
        self.assertEqual(api.acknowledgments(), [6])
        self.assertEqual(api.send_calls, 1)
        self.assertIn("incoming=polling, pulled 1, sent 1", output.getvalue())

    def test_allowlist_and_ack_after_durable_write(self):
        api = FakeAPI()
        api.updates = [update(5, 1, chat_id=999), update(6, 2)]
        self.assertEqual(relay.pull(api, CHAT), 1)
        self.assertEqual(len(api.pages), 1)
        self.assertEqual(api.acknowledgments(), [7])
        durable_index = next(i for i, e in enumerate(api.events) if e[0] == "durable")
        ack_index = next(i for i, e in enumerate(api.events)
                         if e[:2] == ("telegram", "getUpdates") and "offset" in e[2])
        self.assertLess(durable_index, ack_index)

    def test_partial_batch_retry_deduplicates_before_ack(self):
        api = FakeAPI()
        api.updates = [update(10, 1), update(11, 2)]
        api.fail_create_at = 2
        with self.assertRaises(relay.RelayError):
            relay.pull(api, CHAT)
        self.assertEqual(api.acknowledgments(), [])
        api.fail_create_at = None
        self.assertEqual(relay.pull(api, CHAT), 1)
        self.assertEqual(len(api.pages), 2)
        self.assertEqual(api.acknowledgments(), [12])

    def test_unknown_create_outcome_is_reconciled_without_duplicate(self):
        api = FakeAPI()
        api.updates = [update(15, 3)]
        api.create_then_timeout = True
        with self.assertRaises(relay.RelayError):
            relay.pull(api, CHAT)
        self.assertEqual(api.acknowledgments(), [])
        self.assertEqual(relay.pull(api, CHAT), 0)
        self.assertEqual(len(api.pages), 1)
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(api.acknowledgments(), [16])

    def test_legacy_id_without_chat_receipt_fails_closed(self):
        api = FakeAPI()
        api.inbound(5)
        api.updates = [update(20, 5)]
        with self.assertRaisesRegex(relay.RelayError, "Legacy"):
            relay.pull(api, CHAT)
        self.assertEqual(api.acknowledgments(), [])
        self.assertEqual(api.create_calls, 0)

    def test_same_message_id_in_different_proven_chat_is_not_a_duplicate(self):
        api = FakeAPI()
        api.inbound(5, {"kind": "inbound", "chat_id": 999, "message_id": 5, "update_id": 1})
        api.updates = [update(20, 5)]
        self.assertEqual(relay.pull(api, CHAT), 1)
        self.assertEqual(len(api.pages), 2)

    def test_edit_appends_revision_and_preserves_original_and_full_text(self):
        api = FakeAPI()
        original = "A" * 2500
        api.updates = [update(1, 10, original)]
        self.assertEqual(relay.pull(api, CHAT), 1)
        page_id = next(iter(api.pages))
        self.assertEqual(len(api.pages[page_id]["properties"]["Текст"]["rich_text"][0]["text"]["content"]), 1900)
        self.assertEqual(decode(api.blocks[page_id][0])["text"], original)
        api.updates = [update(2, 10, "edited", edited=True)]
        self.assertEqual(relay.pull(api, CHAT), 1)
        self.assertEqual(len(api.pages), 1)
        self.assertEqual(len(api.blocks[page_id]), 2)
        self.assertEqual(decode(api.blocks[page_id][1])["text"], "edited")
        self.assertEqual(relay.pull(api, CHAT), 0)
        self.assertEqual(len(api.blocks[page_id]), 2)

    def test_success_saves_guard_then_message_receipt_and_counts_one(self):
        api = FakeAPI()
        page_id = api.outgoing()
        self.assertEqual(relay.push(api, CHAT), 1)
        self.assertEqual(api.send_calls, 1)
        saved = [decode(b) for b in api.blocks[page_id]]
        self.assertEqual([r["kind"] for r in saved], ["outgoing_attempt", "outgoing_receipt"])
        self.assertEqual(saved[1]["message_id"], 9001)
        self.assertEqual(saved[1]["chat_id"], CHAT)
        self.assertEqual(saved[0]["attempt_id"], saved[1]["attempt_id"])
        self.assertTrue(all(record["page_id"] == page_id for record in saved))
        self.assertEqual(api.pages[page_id]["properties"]["Статус"]["select"]["name"], "Отправлено")
        guard_index = api.events.index(("durable", "outgoing_attempt"))
        send_index = next(i for i, e in enumerate(api.events) if e[:2] == ("telegram", "sendMessage"))
        self.assertLess(guard_index, send_index)

    def test_failed_send_never_marks_sent_and_guard_blocks_manual_requeue(self):
        api = FakeAPI()
        page_id = api.outgoing()
        api.fail_send = True
        with self.assertRaises(relay.RelayError):
            relay.push(api, CHAT)
        self.assertEqual(api.pages[page_id]["properties"]["Статус"]["select"]["name"], "Ошибка")
        self.assertEqual(len(api.blocks[page_id]), 1)
        api.pages[page_id]["properties"]["Статус"]["select"]["name"] = "К отправке"
        api.fail_send = False
        with self.assertRaisesRegex(relay.RelayError, "uncertain"):
            relay.push(api, CHAT)
        self.assertEqual(api.send_calls, 1)

    def test_receipt_write_failure_never_resends_confirmed_message(self):
        api = FakeAPI()
        page_id = api.outgoing()
        api.fail_receipt = True
        with self.assertRaises(relay.RelayError):
            relay.push(api, CHAT)
        api.pages[page_id]["properties"]["Статус"]["select"]["name"] = "К отправке"
        api.fail_receipt = False
        with self.assertRaisesRegex(relay.RelayError, "uncertain"):
            relay.push(api, CHAT)
        self.assertEqual(api.send_calls, 1)

    def test_status_failure_repairs_from_receipt_without_resending_or_counting(self):
        api = FakeAPI()
        page_id = api.outgoing()
        api.fail_sent_status = True
        with self.assertRaises(relay.RelayError):
            relay.push(api, CHAT)
        self.assertEqual(relay.push(api, CHAT), 0)
        self.assertEqual(api.send_calls, 1)
        self.assertEqual(api.pages[page_id]["properties"]["Статус"]["select"]["name"], "Отправлено")

    def test_changed_text_cannot_reuse_old_receipt(self):
        api = FakeAPI()
        page_id = api.outgoing("new text")
        api.blocks[page_id] = [block({
            "kind": "outgoing_receipt", "page_id": page_id, "chat_id": CHAT, "message_id": 123,
            "text_sha256": hashlib.sha256(b"old text").hexdigest(),
        })]
        with self.assertRaisesRegex(relay.RelayError, "conflicts"):
            relay.push(api, CHAT)
        self.assertEqual(api.send_calls, 0)

    def test_copied_sent_page_does_not_inherit_delivery(self):
        api = FakeAPI()
        original_id = api.outgoing("same text")
        self.assertEqual(relay.push(api, CHAT), 1)
        copy_id = "out-copy"
        api.pages[copy_id] = copy.deepcopy(api.pages[original_id])
        api.pages[copy_id]["id"] = copy_id
        api.pages[copy_id]["properties"]["Статус"]["select"]["name"] = "К отправке"
        api.blocks[copy_id] = copy.deepcopy(api.blocks[original_id])
        with self.assertRaisesRegex(relay.RelayError, "page identity"):
            relay.push(api, CHAT)
        self.assertEqual(api.send_calls, 1)  # Only the original was sent.
        self.assertEqual(api.pages[copy_id]["properties"]["Статус"]["select"]["name"], "К отправке")
        self.assertEqual(api.pages[original_id]["properties"]["Статус"]["select"]["name"], "Отправлено")
        self.assertEqual(api.blocks[copy_id], api.blocks[original_id])

    def test_outgoing_record_without_page_identity_fails_closed(self):
        for kind in ("outgoing_attempt", "outgoing_receipt"):
            with self.subTest(kind=kind):
                api = FakeAPI()
                page_id = api.outgoing("same text")
                api.blocks[page_id] = [block({
                    "kind": kind, "chat_id": CHAT, "message_id": 123,
                    "text_sha256": hashlib.sha256(b"same text").hexdigest(),
                })]
                with self.assertRaisesRegex(relay.RelayError, "page identity"):
                    relay.push(api, CHAT)
                self.assertEqual(api.send_calls, 0)
                self.assertEqual(api.pages[page_id]["properties"]["Статус"]["select"]["name"], "К отправке")

    def test_valid_receipt_does_not_override_conflicting_attempt_identity(self):
        api = FakeAPI()
        page_id = api.outgoing("same text")
        digest = hashlib.sha256(b"same text").hexdigest()
        api.blocks[page_id] = [
            block({"kind": "outgoing_attempt", "page_id": "another-page", "chat_id": CHAT,
                   "text_sha256": digest}),
            block({"kind": "outgoing_receipt", "page_id": page_id, "chat_id": CHAT,
                   "message_id": 123, "text_sha256": digest}),
        ]
        with self.assertRaisesRegex(relay.RelayError, "page identity"):
            relay.push(api, CHAT)
        self.assertEqual(api.send_calls, 0)
        self.assertEqual(api.pages[page_id]["properties"]["Статус"]["select"]["name"], "К отправке")

    def test_oversized_text_is_blocked_before_any_send_attempt(self):
        api = FakeAPI()
        page_id = api.outgoing("A" * 4097)
        with self.assertRaisesRegex(relay.RelayError, "Telegram limit"):
            relay.push(api, CHAT)
        self.assertEqual(api.send_calls, 0)
        self.assertEqual(api.blocks[page_id], [])

    def test_safe_read_retries_are_bounded_and_timeout_is_set(self):
        error = urllib.error.HTTPError("https://example.invalid", 503, "failed", {}, None)
        with patch("urllib.request.urlopen", side_effect=[error, io.BytesIO(b'{"ok":true}')]) as opener, patch("time.sleep") as wait:
            self.assertEqual(relay.req("https://example.invalid", safe=True), {"ok": True})
        self.assertEqual(opener.call_count, 2)
        self.assertEqual(opener.call_args.kwargs["timeout"], relay.API_TIMEOUT)
        wait.assert_called_once()
        with patch("urllib.request.urlopen", side_effect=error) as opener, patch("time.sleep"):
            with self.assertRaises(relay.RelayError):
                relay.req("https://example.invalid", safe=True)
        self.assertEqual(opener.call_count, relay.READ_ATTEMPTS)

    def test_non_idempotent_write_is_not_retried_and_url_is_not_logged(self):
        error = urllib.error.HTTPError("https://example.invalid/fixture-secret", 503, "failed", {}, None)
        with patch("urllib.request.urlopen", side_effect=error) as opener, patch("time.sleep") as wait:
            with self.assertRaises(relay.RelayError) as caught:
                relay.req("https://example.invalid/fixture-secret", data={"x": 1}, operation="write")
        self.assertEqual(opener.call_count, 1)
        wait.assert_not_called()
        self.assertNotIn("fixture-secret", str(caught.exception))

    def test_retry_after_is_respected_or_stops_without_an_early_retry(self):
        error = urllib.error.HTTPError("https://example.invalid", 429, "limited", {"Retry-After": "30"}, None)
        with patch("urllib.request.urlopen", side_effect=error) as opener, patch("time.sleep") as wait:
            with self.assertRaisesRegex(relay.RelayError, "budget"):
                relay.req("https://example.invalid", safe=True)
        self.assertEqual(opener.call_count, 1)
        wait.assert_not_called()

    def test_telegram_api_requires_ok_confirmation(self):
        with patch.object(relay, "req", return_value={"ok": False}):
            with self.assertRaisesRegex(relay.RelayError, "confirm success"):
                relay.Client("fixture", "fixture").tg("sendMessage", chat_id=CHAT, text="fixture")


if __name__ == "__main__":
    unittest.main()
