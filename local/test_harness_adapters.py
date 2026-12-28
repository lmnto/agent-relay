import base64
import json
import unittest
from unittest.mock import patch

from harness_adapters import (
    AdapterUnavailable,
    GenericStubAdapter,
    OpenCodeHTTPAdapter,
    WorkBuddyStubAdapter,
    adapter_from_environment,
)


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status = status
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        if self.payload is None:
            return b""
        return json.dumps(self.payload).encode("utf-8")


class RecordingOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        if not self.responses:
            raise AssertionError("unexpected extra HTTP request")
        return self.responses.pop(0)


class HarnessAdapterTests(unittest.TestCase):
    def test_all_six_opencode_contract_methods_use_official_routes(self):
        opener = RecordingOpener([
            FakeResponse(200, {"ready": True}),
            FakeResponse(200, {"data": [{"id": "s1"}], "cursor": {}}),
            FakeResponse(200, {"data": {"id": "m1"}}),
            FakeResponse(204),
            FakeResponse(200, {"data": [{"id": "m1"}]}),
            FakeResponse(200, {"interrupted": True}),
        ])
        adapter = OpenCodeHTTPAdapter(
            base_url="http://127.0.0.1:49374",
            password="mock-existing-password",
            opener=opener,
        )

        self.assertTrue(adapter.status()["ok"])
        self.assertEqual(adapter.list_sessions()["data"][0]["id"], "s1")
        self.assertEqual(adapter.prompt("session/1", "continue", message_id="m1", resume=True),
                         {"data": {"id": "m1"}})
        self.assertEqual(adapter.wait("session/1"), {})
        self.assertEqual(adapter.result("session/1")["data"][0]["id"], "m1")
        self.assertTrue(adapter.cancel("session/1")["interrupted"])

        requests = [request for request, _timeout in opener.requests]
        self.assertEqual([request.get_method() for request in requests],
                         ["GET", "GET", "POST", "POST", "GET", "POST"])
        self.assertEqual([request.full_url for request in requests], [
            "http://127.0.0.1:49374/api/info",
            "http://127.0.0.1:49374/api/session?limit=50&order=desc",
            "http://127.0.0.1:49374/api/session/session%2F1/prompt",
            "http://127.0.0.1:49374/api/experimental/session/session%2F1/wait",
            "http://127.0.0.1:49374/api/session/session%2F1/message",
            "http://127.0.0.1:49374/api/session/session%2F1/interrupt?resume=false",
        ])
        self.assertEqual(json.loads(requests[2].data.decode()),
                         {"text": "continue", "id": "m1", "resume": True})
        self.assertIsNone(requests[3].data)
        self.assertIsNone(requests[5].data)
        for request in requests:
            auth = request.get_header("Authorization")
            self.assertTrue(auth.startswith("Basic "))
            self.assertEqual(base64.b64decode(auth.removeprefix("Basic ")).decode(),
                             "opencode:mock-existing-password")
        self.assertNotIn("mock-existing-password", repr(adapter))
        self.assertEqual(opener.responses, [])

    def test_workbuddy_and_generic_stubs_implement_six_methods_without_invocation(self):
        for adapter in (WorkBuddyStubAdapter(), GenericStubAdapter()):
            with self.subTest(adapter=type(adapter).__name__):
                self.assertFalse(adapter.status()["ok"])
                with self.assertRaises(AdapterUnavailable):
                    adapter.list_sessions()
                with self.assertRaises(AdapterUnavailable):
                    adapter.prompt("s1", "no-op")
                with self.assertRaises(AdapterUnavailable):
                    adapter.wait("s1")
                with self.assertRaises(AdapterUnavailable):
                    adapter.result("s1")
                with self.assertRaises(AdapterUnavailable):
                    adapter.cancel("s1")
        workbuddy = WorkBuddyStubAdapter().status()
        self.assertIn("codebuddy -c -p", workbuddy["detail"])
        self.assertIn("unverified", workbuddy["detail"])

    def test_opencode_configuration_is_required_before_any_request(self):
        opener = RecordingOpener([])
        adapter = OpenCodeHTTPAdapter(opener=opener)
        with self.assertRaisesRegex(AdapterUnavailable, "OPENCODE_SERVER_URL"):
            adapter.status()
        self.assertEqual(opener.requests, [])
        with patch.dict("os.environ", {"AGENT_BUS_HARNESS": "opencode"}, clear=True):
            self.assertIsInstance(adapter_from_environment(), OpenCodeHTTPAdapter)
        with patch.dict("os.environ", {}, clear=True):
            default_adapter = adapter_from_environment()
            self.assertIsInstance(default_adapter, OpenCodeHTTPAdapter)
            with self.assertRaisesRegex(AdapterUnavailable, "OPENCODE_SERVER_URL"):
                default_adapter.status()

    def test_only_loopback_or_tailnet_origins_are_accepted(self):
        with self.assertRaisesRegex(ValueError, "loopback or a Tailnet IP"):
            OpenCodeHTTPAdapter(base_url="http://203.0.113.20:49374", password="x")
        with self.assertRaisesRegex(ValueError, "credentials must not be embedded"):
            OpenCodeHTTPAdapter(base_url="http://opencode:secret@127.0.0.1:49374", password="x")
        adapter = OpenCodeHTTPAdapter(base_url="http://100.65.29.63:49374", password="x")
        self.assertEqual(adapter.base_url, "http://100.65.29.63:49374")


if __name__ == "__main__":
    unittest.main()
