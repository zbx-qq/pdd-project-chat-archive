"""Public documentation example and mocked gateway responses; no real API calls."""
import json
import tempfile
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from pdd_tool.core import Store, ToolError
from pdd_tool.official import (Credentials, NoRedirect, OfficialClient, build_signed_request,
                               sign_parameters, signature_self_check)


class OfficialApiTests(unittest.TestCase):
    def setUp(self):
        # Deliberately synthetic credentials, never sent to a real gateway.
        self.credentials = Credentials("test-client", "test-secret", "test-token")

    def response(self, result):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(result).encode()
        return response

    def test_exact_public_official_signature_example(self):
        result = signature_self_check()
        self.assertTrue(result["verified"])
        self.assertFalse(result["network_request_performed"])

    def test_ascii_sort_utf8_values_and_ignore_existing_signature(self):
        import hashlib
        expected = hashlib.md5("sA1b中文s".encode("utf-8")).hexdigest().upper()
        self.assertEqual(sign_parameters({"b": "中文", "A": 1, "sign": "ignored"}, "s"), expected)

    def test_scalar_serialization_and_reject_unverified_nested_serialization(self):
        payload = build_signed_request("pdd.goods.cat.rule.get", {"cat_id": 1, "test_boolean": False}, self.credentials, 123)
        self.assertEqual(payload["timestamp"], "123")
        self.assertEqual(payload["test_boolean"], "false")
        self.assertNotIn("client_secret", payload)
        for value in (None, 1.5, {"nested": "x"}, [1, 2]):
            with self.assertRaises(ToolError):
                build_signed_request("pdd.goods.cat.rule.get", {"x": value}, self.credentials, 123)

    def test_prevent_public_parameter_override_and_secret_leak(self):
        for key in ("type", "access_token", "sign", "timestamp", "client_secret"):
            with self.assertRaises(ToolError):
                build_signed_request("pdd.goods.cat.rule.get", {key: "override"}, self.credentials)
        self.assertNotIn("test-secret", repr(self.credentials))
        self.assertNotIn("test-token", repr(self.credentials))

    def test_missing_credentials_do_not_print_values(self):
        with patch.dict("os.environ", {"PDD_CLIENT_ID": "test-client", "PDD_CLIENT_SECRET": "", "PDD_ACCESS_TOKEN": "test-token"}, clear=True):
            with self.assertRaises(ToolError) as error:
                Credentials.from_environment()
        self.assertNotIn("test-token", str(error.exception))
        self.assertIn("PDD_CLIENT_SECRET", str(error.exception))

    def test_no_draft_publication_deletion_or_auth_write_can_reach_network(self):
        client = OfficialClient(self.credentials)
        client.opener = MagicMock()
        for method in ("pdd.goods.edit.goods.commit", "pdd.goods.submit.goods.commit", "pdd.goods.add",
                       "pdd.delete.draft.commit", "pdd.goods.information.update", "pdd.pop.auth.token.create"):
            with self.subTest(method=method), self.assertRaises(ToolError):
                client.call_read(method, {})
        client.opener.open.assert_not_called()

    def test_authorized_read_format_without_live_gateway(self):
        client = OfficialClient(self.credentials)
        client.opener = MagicMock()
        result = {"goods_cat_rule_get_response": {"test_only": True}}
        client.opener.open.return_value = self.response(result)
        self.assertEqual(client.call_read("pdd.goods.cat.rule.get", {"cat_id": 1}), result)
        request = client.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://gw-api.pinduoduo.com/api/router")
        self.assertEqual(request.method, "POST")
        self.assertNotIn(b"test-secret", request.data)

    def test_permission_denial_no_retry_and_no_raw_error_or_credentials_in_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            try:
                client = OfficialClient(self.credentials, store)
                client.opener = MagicMock()
                client.opener.open.return_value = self.response({"error_response": {"error_code": 20031, "error_msg": "test-token"}})
                with self.assertRaises(ToolError) as error:
                    client.call_read("pdd.goods.cat.rule.get", {"cat_id": 1})
                self.assertEqual(error.exception.code, "API_PERMISSION_DENIED")
                self.assertEqual(client.opener.open.call_count, 1)
                text = (store.root / "run.jsonl").read_text(encoding="utf-8")
                self.assertIn("20031", text)
                self.assertNotIn("test-token", text + str(error.exception))
            finally:
                store.close()

    def test_transient_read_error_limited_retry_then_success(self):
        client = OfficialClient(self.credentials)
        client.opener = MagicMock()
        success = {"goods_cat_rule_get_response": {"test_only": True}}
        client.opener.open.side_effect = [self.response({"error_response": {"error_code": 52103}}), self.response(success)]
        with patch("pdd_tool.official.time.sleep"):
            self.assertEqual(client.call_read("pdd.goods.cat.rule.get", {"cat_id": 1}), success)
        self.assertEqual(client.opener.open.call_count, 2)

    def test_http_403_and_risk_code_do_not_retry(self):
        client = OfficialClient(self.credentials)
        client.opener = MagicMock()
        client.opener.open.side_effect = urllib.error.HTTPError("https://gw-api.pinduoduo.com/api/router", 403, "denied", {}, None)
        with self.assertRaises(ToolError):
            client.call_read("pdd.goods.cat.rule.get", {"cat_id": 1})
        self.assertEqual(client.opener.open.call_count, 1)
        client.opener = MagicMock()
        client.opener.open.return_value = self.response({"error_response": {"error_code": 70034}})
        with self.assertRaises(ToolError):
            client.call_read("pdd.goods.cat.rule.get", {"cat_id": 1})
        self.assertEqual(client.opener.open.call_count, 1)

    def test_redirect_and_unrecognized_json_do_not_pass_as_success(self):
        with self.assertRaises(ToolError):
            NoRedirect().redirect_request(None, None, 307, "redirect", {}, "https://example.invalid")
        client = OfficialClient(self.credentials)
        client.opener = MagicMock()
        client.opener.open.return_value = self.response({"login_required": True})
        with self.assertRaises(ToolError) as error:
            client.call_read("pdd.goods.cat.rule.get", {"cat_id": 1})
        self.assertEqual(error.exception.code, "API_RESPONSE_INVALID")


if __name__ == "__main__":
    unittest.main()
