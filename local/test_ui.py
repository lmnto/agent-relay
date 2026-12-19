import json, os, sys, tempfile, threading, unittest, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ui_server as ui
from http.server import ThreadingHTTPServer


def contrast(fg, bg):
    def lum(h):
        rgb = [int(h[i:i+2], 16) / 255 for i in (1, 3, 5)]
        rgb = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    l1, l2 = lum(fg), lum(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


class UiServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.cfg = {"root": cls.tmp, "state_dir": os.path.join(cls.tmp, ".st"),
                   "relay_base_url": "https://127.0.0.1:9",  # unreachable -> fallback
                   "current_session_id": "ses_general", "general_title": "General"}
        os.makedirs(os.path.join(cls.tmp, "doing-projects", "agent-bus", "target", "debug"), exist_ok=True)
        orig = ui.bus_ping
        ui.bus_ping = lambda cfg, text: False
        cls._orig = orig
        ui.Handler.cfg = cls.cfg
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), ui.Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        ui.bus_ping = cls._orig

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_page_loopback_no_external_refs_picker_default(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
            html = r.read().decode()
        self.assertIn('value="human:manto" selected', html)
        for bad in ["https://", "http://", "cdn."]:
            self.assertNotIn(bad, html)

    def test_state_fallback_shape(self):
        code, st = self.call("/api/state")
        self.assertEqual(code, 200)
        self.assertIn(st["source"], ("local-fallback", "relay-v4"))
        self.assertTrue(st["projects"])
        self.assertTrue(any(i["agent_id"] == "human:manto" for i in st["identities"]))

    def test_ping_channel_gate(self):
        code, resp = self.call("/api/ping", {"author_id": "muse:cloud", "text": "hi"})
        self.assertEqual(code, 403)
        code, resp = self.call("/api/ping", {"author_id": "human:manto",
                                             "scope": "broadcast", "text": "hello project"})
        self.assertEqual(code, 200)
        self.assertEqual(resp["author_id"], "human:manto")
        self.assertEqual(resp["scope"], "broadcast")

    def test_vendor_served_locally_and_traversal_rejected(self):
        for path, ctype in [("/vendor/markdown-it.min.js", "javascript"),
                            ("/vendor/purify.min.js", "javascript"),
                            ("/vendor/katex.min.js", "javascript"),
                            ("/vendor/katex.min.css", "css")]:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(ctype, r.headers.get_content_type() + r.headers.get("Content-Type", ""))
                self.assertGreater(len(r.read()), 1000)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/vendor/fonts/", timeout=10):
                self.fail("directory listing must not be served")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 404)
        for bad in ["/vendor/../config.json", "/vendor/%2e%2e/config.json",
                    "/vendor/README.md"]:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{bad}", timeout=10) as r:
                    self.assertNotIn("relay_base_url", r.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 404)

    def test_render_pipeline_escape_first_and_adaptive_poll(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
            html = r.read().decode()
        self.assertIn("/vendor/markdown-it.min.js", html)
        self.assertIn("/vendor/purify.min.js", html)
        self.assertIn("/vendor/katex.min.js", html)
        self.assertIn("/vendor/katex.min.css", html)
        self.assertIn("html:false", html)
        self.assertIn("DOMPurify.sanitize", html)
        self.assertIn("katex.renderToString", html)
        self.assertIn("visibilitychange", html)
        self.assertIn("TIERS=[3000,10000,30000,60000]", html)
        self.assertIn('setAttribute("rel","noopener")', html)

    def test_cap_events_limits(self):
        evs = [{"body": "y", "author_id": "a"}] * 100
        evs.append({"body": "x" * 25000, "author_id": "a"})
        capped = ui.cap_events(evs)
        self.assertLessEqual(len(capped), ui.MAX_EVENTS)
        self.assertLessEqual(len(capped[-1]["body"]), ui.MAX_BODY_CHARS)
        self.assertTrue(any(e.get("body_truncated") for e in capped))

    def test_health_summary_shape_and_cache(self):
        canned = {"version": 5, "server_time": "2026-12-14T11:34:43Z",
                  "daemon": {"fresh": True, "daemons": [
                      {"agent_id": "local:opencode:general", "machine": "Toto",
                       "fresh": True, "last_heartbeat": "2026-12-14T11:34:31Z"}]},
                  "jobs": {"by_state": {"done": 29, "dead": 2}, "pending": 0, "dead": 2},
                  "events": {"dead_letter_alerts": 1},
                  "egress": {"month": "2026-12", "bytes_out_estimate": 23538666,
                             "budget_bytes": 800000000, "pct": 2.94, "level": "ok"},
                  "caps": {"max_body": 131072, "max_instruction": 32768,
                           "max_event_body": 8192, "max_final_text": 16384}}
        calls = {"n": 0}
        orig = ui.relay_try

        def fake(cfg, path):
            calls["n"] += 1
            return canned

        ui.relay_try = fake
        ui._HEALTH_CACHE.update(ts=0.0, data=None)
        try:
            h = ui.health_summary({}, now=1000.0)
            h2 = ui.health_summary({}, now=1010.0)  # within TTL: no extra call
        finally:
            ui.relay_try = orig
        self.assertEqual(h["version"], 5)
        self.assertEqual(h["egress"]["pct"], 2.94)
        self.assertEqual(h["dead"], 2)
        self.assertEqual(h["caps"]["max_event_body"], 8192)
        self.assertEqual(h["daemons"][0]["agent_id"], "local:opencode:general")
        self.assertEqual(calls["n"], 1)

    def test_ping_local_liveness_no_relay(self):
        code, resp = self.call("/api/ping-local")
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["service"], "project-view")

    def test_todo_endpoint_gate_and_add(self):
        code, resp = self.call("/api/todo", {"author_id": "muse:cloud", "text": "x"})
        self.assertEqual(code, 403)
        code, resp = self.call("/api/todo", {"author_id": "human:manto",
                                             "text": "friday quota ping", "due_at": 1797570000})
        self.assertEqual(code, 200)
        self.assertTrue(resp["record"]["id"].startswith("todo_"))
        code, st = self.call("/api/state")
        self.assertTrue(any(t["text"] == "friday quota ping" for t in st["tasks"]["todos"]))

    def test_contrast_main_text_pairs(self):
        self.assertGreaterEqual(contrast("#1a1a1a", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#f7f6f1"), 4.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
