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
        self.assertIn(st["source"], ("local-fallback", "relay-v3"))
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

    def test_contrast_main_text_pairs(self):
        self.assertGreaterEqual(contrast("#1a1a1a", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#f7f6f1"), 4.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
