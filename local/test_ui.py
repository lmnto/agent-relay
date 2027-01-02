import json, os, sys, tempfile, threading, unittest, urllib.request, urllib.error
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ui_server as ui
from http.server import ThreadingHTTPServer


class RelaySourceLabelTests(unittest.TestCase):
    def test_collect_state_uses_version_neutral_relay_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"state_dir": os.path.join(tmp, "state")}

            def relay_try(_cfg, path):
                if path == "/relay/projects":
                    return {"projects": [{"project_id": "agent-bus",
                                          "title": "agent-bus",
                                          "conversations": []}]}
                if path.startswith("/relay/jobs"):
                    return {"jobs": []}
                return {}

            with mock.patch.object(ui, "relay_try", side_effect=relay_try), \
                 mock.patch.object(ui, "fetch_events_incremental", return_value=[]), \
                 mock.patch.object(ui, "bus_history", return_value=[]):
                source, projects, events = ui.collect_state(cfg)

        self.assertEqual(source, "relay")
        self.assertEqual(projects[0]["project_id"], "agent-bus")
        self.assertEqual(events, [])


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
        self.assertIn(st["source"], ("local-fallback", "relay"))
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

    def test_contrast_main_text_pairs(self):
        self.assertGreaterEqual(contrast("#1a1a1a", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#f7f6f1"), 4.5)

    def test_bus_history_uses_sender_identity_and_extracts_ui_id(self):
        wire = "[ui id=abcdef0123456789 conversation human:manto] hello"
        proc = ui.subprocess.CompletedProcess(["bus", "history"], 0,
            stdout=f"[7] chat human@telegram (#muse:verify): {wire}\n")
        with mock.patch.object(ui.os.path, "exists", return_value=True), \
             mock.patch.object(ui.subprocess, "run", return_value=proc) as run:
            events = ui.bus_history(self.cfg)
        self.assertEqual(events[0]["seq"], 7)
        self.assertEqual(events[0]["message_id"], "abcdef0123456789")
        self.assertEqual(events[0]["body"], "hello")
        self.assertEqual(run.call_args.kwargs["env"]["AGENT_ID"], ui.BUS_AGENT_ID)

    def test_bus_ping_requires_exact_history_confirmation(self):
        wire = "[ui id=abcdef0123456789 conversation human:manto] harmless probe"
        send = ui.subprocess.CompletedProcess(["bus", "send"], 0, stdout="")
        seen = ui.subprocess.CompletedProcess(["bus", "history"], 0,
            stdout=f"[8] chat human@telegram (#muse:verify): {wire}\n")
        with mock.patch.object(ui.os.path, "exists", return_value=True), \
             mock.patch.object(ui.subprocess, "run", side_effect=[send, seen]) as run:
            self.assertTrue(type(self)._orig(self.cfg, wire))
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(c.kwargs["env"]["AGENT_ID"] == ui.BUS_AGENT_ID
                            for c in run.call_args_list))

    def test_bus_ping_does_not_claim_receipt_when_history_misses(self):
        send = ui.subprocess.CompletedProcess(["bus", "send"], 0, stdout="")
        history = ui.subprocess.CompletedProcess(["bus", "history"], 0, stdout="")
        with mock.patch.object(ui.os.path, "exists", return_value=True), \
             mock.patch.object(ui.subprocess, "run", side_effect=[send, history]):
            self.assertFalse(type(self)._orig(self.cfg, "[ui id=abcdef0123456789] absent"))

    def test_event_merge_dedupes_bridge_echo_and_keeps_local_status(self):
        relay = [{"seq": 9, "author_id": "local:opencode:general", "kind": "message",
                  "body": "[bus->relay] room=#muse:verify seq=7 from=human@telegram kind=chat\n"
                          "[ui id=abcdef0123456789 conversation human:manto] hello"}]
        mirrored_bus = {"seq": 7, "author_id": "human@telegram", "kind": "chat",
                        "body": "[ui id=abcdef0123456789 conversation human:manto] hello",
                        "message_id": "abcdef0123456789"}
        local_echo = {"author_id": "human:manto", "body": "hello",
                      "message_id": "abcdef0123456789",
                      "delivery_status": "Local echo only; delivery unverified."}
        merged = ui.merge_message_sources(relay, [mirrored_bus], [local_echo])
        self.assertEqual(len(merged), 1)
        self.assertIn("does not confirm Muse received", ui.PAGE)
        self.assertIn("delivery_status", ui.PAGE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
