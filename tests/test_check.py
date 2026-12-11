import contextlib
import copy
import io
import json
import unittest
from unittest.mock import patch

import relay


class ReadCheckTests(unittest.TestCase):
    def setUp(self):
        self.guard = patch("urllib.request.urlopen", side_effect=AssertionError("Network forbidden in tests"))
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.env = {"TG_TOKEN": "private-telegram-token", "NOTION_TOKEN": "private-notion-token", "TG_CHAT_ID": "321"}
        self.calls = []
        self.webhook = ""
        self.schemas = {}
        for database_id, fields, option_names in (
            (relay.IN_DB, {"Название": "title", "Текст": "rich_text", "TG ID": "number", "Дата": "date", "Статус": "status"}, ["Not started"]),
            (relay.OUT_DB, {"Текст": "rich_text", "Статус": "select"}, ["К отправке", "Отправлено", "Ошибка"]),
        ):
            properties = {name: {"type": kind, kind: {}} for name, kind in fields.items()}
            properties["Статус"][fields["Статус"]]["options"] = [{"name": name} for name in option_names]
            self.schemas[database_id] = {"object": "database", "id": database_id, "properties": properties,
                                         "title": [{"plain_text": "Private database title"}]}

    def transport(self, url, data=None, headers=None, method=None, **kwargs):
        self.calls.append((url, data, method))
        if url.endswith("/getMe"):
            return {"ok": True, "result": {"id": 913579247, "is_bot": True, "username": "PrivateBotIdentity"}}
        if url.endswith("/getWebhookInfo"):
            return {"ok": True, "result": {"url": self.webhook}}
        for database_id in self.schemas:
            if url == "https://api.notion.com/v1/databases/" + database_id:
                self.assertEqual(method, "GET")
                self.assertIsNone(data)
                return copy.deepcopy(self.schemas[database_id])
        raise AssertionError("Unexpected operation in read check")

    def run_check(self, env=None, transport=None):
        output = io.StringIO()
        with patch("relay.req", side_effect=transport or self.transport), contextlib.redirect_stdout(output):
            code = relay.check_main(self.env if env is None else env)
        return code, json.loads(output.getvalue()), output.getvalue()

    def test_check_runs_without_enable_flag_and_never_uses_mutating_methods(self):
        initial = dict(self.env)
        code, result, raw = self.run_check()
        self.assertEqual(code, 0)
        self.assertTrue(result["read_checks_passed"])
        self.assertFalse(result["production_ready"])
        self.assertEqual(result["messages_sent"], 0)
        self.assertEqual(result["notion_writes"], 0)
        self.assertFalse(result["updates_polled_or_acknowledged"])
        self.assertFalse(result["webhook_changed"])
        self.assertEqual(self.env, initial)
        self.assertEqual(len(self.calls), 4)
        self.assertTrue(self.calls[0][0].endswith("/getMe"))
        self.assertTrue(self.calls[1][0].endswith("/getWebhookInfo"))
        for secret in [*self.env.values(), "913579247", "PrivateBotIdentity", "Private database title"]:
            self.assertNotIn(secret, raw)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(relay.main(self.env), 2)
        self.assertEqual(len(self.calls), 4)

    def test_existing_webhook_is_reported_without_url_or_removal(self):
        self.webhook = "https://private.example/secret-webhook-token"
        code, result, raw = self.run_check()
        self.assertEqual(code, 3)
        self.assertTrue(result["read_checks_passed"])
        self.assertTrue(result["polling_blocked_by_webhook"])
        self.assertFalse(result["selected_mode_ready"])
        self.assertEqual(result["status"], "read_checks_passed_polling_blocked")
        self.assertNotIn(self.webhook, raw)
        self.assertEqual(len(self.calls), 4)

    def test_external_webhook_mode_is_read_ready_without_masking_polling_conflict(self):
        self.webhook = "https://private.example/existing-handler"
        code, result, raw = self.run_check(env={**self.env, "RELAY_INCOMING_MODE": "external_webhook"})
        self.assertEqual(code, 0)
        self.assertTrue(result["read_checks_passed"])
        self.assertTrue(result["selected_mode_ready"])
        self.assertTrue(result["polling_blocked_by_webhook"])
        self.assertEqual(result["local_incoming_processing"], "none")
        self.assertFalse(result["production_ready"])
        self.assertIn("external_webhook_owner_and_delivery", result["unverified"])
        self.assertNotIn(self.webhook, raw)
        self.assertEqual(len(self.calls), 4)

    def test_external_mode_without_webhook_is_not_read_ready(self):
        code, result, _ = self.run_check(env={**self.env, "RELAY_INCOMING_MODE": "external_webhook"})
        self.assertEqual(code, 3)
        self.assertTrue(result["read_checks_passed"])
        self.assertFalse(result["selected_mode_ready"])
        self.assertEqual(result["status"], "read_checks_passed_external_webhook_missing")
        self.assertEqual(result["local_incoming_processing"], "none")

    def test_invalid_mode_is_reported_without_echoing_its_value(self):
        code, result, raw = self.run_check(env={**self.env, "RELAY_INCOMING_MODE": "private-invalid-mode-value"})
        self.assertEqual(code, 1)
        self.assertTrue(result["read_checks_passed"])
        self.assertFalse(result["selected_mode_ready"])
        self.assertEqual(result["configuration"]["incoming_mode"], "invalid")
        self.assertNotIn("private-invalid-mode-value", raw)

    def test_missing_credentials_do_not_make_requests(self):
        code, result, _ = self.run_check(env={})
        self.assertEqual(code, 1)
        self.assertFalse(result["read_checks_passed"])
        self.assertEqual(self.calls, [])

    def test_missing_one_credential_still_checks_other_service(self):
        code, result, _ = self.run_check(env={"TG_TOKEN": "test-only-token", "TG_CHAT_ID": "321"})
        self.assertEqual(code, 1)
        self.assertTrue(result["checks"]["telegram_identity"]["ok"])
        self.assertEqual(result["checks"]["notion_input_schema"]["error"], "missing_credential")
        self.assertEqual(len(self.calls), 2)

    def test_schema_type_mismatch_is_a_failure(self):
        self.schemas[relay.IN_DB]["properties"]["TG ID"]["type"] = "rich_text"
        code, result, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertFalse(result["checks"]["notion_input_schema"]["required_field_types"]["TG ID"])

    def test_missing_required_status_option_is_a_failure(self):
        self.schemas[relay.OUT_DB]["properties"]["Статус"]["select"]["options"].pop()
        code, result, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertFalse(result["checks"]["notion_output_schema"]["required_status_options"]["Ошибка"])

    def test_wrong_schema_identity_is_a_failure(self):
        self.schemas[relay.OUT_DB]["id"] = relay.IN_DB
        code, result, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertFalse(result["checks"]["notion_output_schema"]["ok"])

    def test_http_failure_only_exposes_status_not_exception_body(self):
        def broken(url, **kwargs):
            if url.endswith("/getMe"):
                raise relay.RelayError("Telegram: HTTP 401 private-telegram-token https://secret.invalid")
            return self.transport(url, **kwargs)
        code, result, raw = self.run_check(transport=broken)
        self.assertEqual(code, 1)
        self.assertEqual(result["checks"]["telegram_identity"]["http_status"], 401)
        self.assertNotIn("private-telegram-token", raw)
        self.assertNotIn("https://secret.invalid", raw)

    def test_ambiguous_chat_id_is_not_considered_ready(self):
        code, result, _ = self.run_check(env={**self.env, "TG_CHAT_ID": "@unknown"})
        self.assertEqual(code, 1)
        self.assertTrue(result["read_checks_passed"])
        self.assertFalse(result["configuration"]["chat_id_numeric"])

    def test_readonly_client_rejects_all_polling_and_write_routes(self):
        client = relay.ReadOnlyClient("test-only-token", "test-only-notion")
        with patch("relay.req") as request:
            for name in ["getUpdates", "sendMessage", "deleteWebhook", "setWebhook", "getChat"]:
                with self.subTest(method=name), self.assertRaises(relay.RelayError):
                    client.tg(name)
            for path, data, method in [
                ("pages", {}, "POST"),
                ("databases/" + relay.IN_DB, {}, "PATCH"),
                ("databases/" + relay.IN_DB, {}, "GET"),
                ("pages/unrelated", None, "GET"),
            ]:
                with self.subTest(path=path, method=method), self.assertRaises(relay.RelayError):
                    client.notion(path, data, method)
            request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
