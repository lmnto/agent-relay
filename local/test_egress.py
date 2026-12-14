import gzip, json, os, sys, tempfile, unittest, urllib.error, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
import ui_server as ui


class FakeResp:
    def __init__(self, body=b"", status=200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class EgressClientTests(unittest.TestCase):
    def test_since_limit_etag_gzip(self):
        seen = {}
        payload = json.dumps({"events": [{"seq": 7, "kind": "ping", "body": "hi"}]}).encode()
        gz = gzip.compress(payload)

        def opener(req, timeout=None):
            seen["url"] = req.full_url
            seen["headers"] = dict(req.header_items())
            return FakeResp(gz, 200, {"Content-Encoding": "gzip", "ETag": '"v7"'})

        c = dm.RelayClient("https://relay.invalid", "tok", opener=opener)
        evs = c.list_events(since=5, limit=200)  # limit must clamp to 50
        self.assertEqual(evs[0]["seq"], 7)
        self.assertIn("since=5", seen["url"])
        self.assertIn("limit=50", seen["url"])
        self.assertNotIn("limit=200", seen["url"])
        hdrs = {k.lower(): v for k, v in seen["headers"].items()}
        self.assertEqual(hdrs.get("accept-encoding"), "gzip")

        # second identical poll sends If-None-Match; 304 -> []
        def opener304(req, timeout=None):
            seen["headers2"] = dict(req.header_items())
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, None)

        c._open = opener304
        self.assertEqual(c.list_events(since=5, limit=50), [])
        hdrs2 = {k.lower(): v for k, v in seen["headers2"].items()}
        self.assertEqual(hdrs2.get("if-none-match"), '"v7"')

    def test_410_raises_cursor_too_old(self):
        def opener410(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, None)

        c = dm.RelayClient("https://relay.invalid", "tok", opener=opener410)
        with self.assertRaises(dm.CursorTooOld):
            c.list_events(since=999, limit=50)


class DaemonCursorTests(unittest.TestCase):
    def test_explicit_result_advances_cursor(self):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from test_daemon import FakeRelay, make_daemon, FakeOpenCode
        tmp = tempfile.mkdtemp()
        oc = FakeOpenCode()
        sid = oc.create_session("general", tmp)
        d = make_daemon(tmp, oc=oc, current=sid)
        d.relay.events = [
            {"seq": 1, "job_id": "other", "kind": "output",
             "body": json.dumps({"final_text": "nope"})},
            {"seq": 2, "job_id": "egress1", "kind": "output",
             "body": json.dumps({"final_text": "yes"})},
        ]
        env = d.process_one({"job_id": "egress1", "conversation_id": "conv_e",
                             "session_mode": "current", "folder": ".", "timeout_s": 5})
        self.assertEqual(env["final_text"], "yes")
        self.assertEqual(d._event_cursor, 2)


class UiIncrementalTests(unittest.TestCase):
    def setUp(self):
        ui._EVENT_CURSOR = 0
        ui._EVENT_CACHE = []

    def test_cursor_advances_and_merges(self):
        calls = []

        class FakeClient:
            def list_events(self, since=None, limit=50):
                calls.append((since, limit))
                if since == 0:
                    return [{"seq": 1, "body": "a"}, {"seq": 2, "body": "b"}]
                return []

        orig = ui.relay_client
        ui.relay_client = lambda cfg: FakeClient()
        try:
            first = ui.fetch_events_incremental({})
            second = ui.fetch_events_incremental({})
        finally:
            ui.relay_client = orig
        self.assertEqual([e["seq"] for e in first], [1, 2])
        self.assertEqual(calls, [(0, 50), (2, 50)])  # second poll is incremental
        self.assertEqual(ui._EVENT_CURSOR, 2)
        self.assertEqual([e["seq"] for e in second], [1, 2])  # cache kept

    def test_cursor_too_old_resyncs_once(self):
        calls = []

        class FakeClient:
            def list_events(self, since=None, limit=50):
                calls.append(since)
                if since:
                    raise dm.CursorTooOld("410")
                return [{"seq": 9, "body": "fresh"}]

        orig = ui.relay_client
        ui.relay_client = lambda cfg: FakeClient()
        ui._EVENT_CURSOR = 500
        try:
            out = ui.fetch_events_incremental({})
        finally:
            ui.relay_client = orig
        self.assertEqual(calls, [500, 0])
        self.assertEqual(ui._EVENT_CURSOR, 9)
        self.assertEqual(out[0]["body"], "fresh")


if __name__ == "__main__":
    unittest.main(verbosity=2)
