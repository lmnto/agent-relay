import json, os, sys, tempfile, threading, unittest, urllib.request, urllib.error
from unittest import mock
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

    def call(self, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers=request_headers,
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

    def test_python_fallback_rejects_untrusted_host_and_origin(self):
        code, response = self.call("/", headers={"Host": f"0.0.0.0:{self.port}"})
        self.assertEqual(code, 403)
        self.assertIn("loopback", response["error"])
        code, response = self.call("/api/ping", {"text": "blocked"},
                                   headers={"Origin": f"http://localhost:{self.port}"})
        self.assertEqual(code, 403)
        self.assertIn("same-origin", response["error"])

    def test_presence_accepts_relay_iso_and_epoch_timestamps(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc).timestamp()
        iso = "2026-12-23T11:59:30Z"
        self.assertEqual(ui.validated_presence({"agent_id": "a", "presence": "busy",
                                                "last_seen": iso}, now=now), "busy")
        self.assertEqual(ui.validated_presence({"agent_id": "a", "presence": "idle",
                                                "last_seen": now - 30}, now=now), "idle")
        self.assertEqual(ui.validated_presence({"agent_id": "a", "presence": "online",
                                                "last_seen": "bad-time"}, now=now), "offline")

    def test_bus_history_uses_bounded_main_contract_and_unwraps_ui_metadata(self):
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            cfg = {"root": root}
            bus = os.path.join(root, "doing-projects", "agent-bus", "target", "debug", "bus.exe")
            os.makedirs(os.path.dirname(bus))
            open(bus, "wb").close()
            lines = [f"[{i}] chat human@telegram (#muse:verify): message {i}" for i in range(1, 200)]
            lines.append("[200] chat human@telegram (#muse:verify): "
                         "[ui id=abcdef0123456789 scope=conversation from=human%3Amanto "
                         "to=Cue%20local conversation=ui-123456] hello")
            old_cursor, old_cache = ui._BUS_CURSOR, ui._BUS_EVENT_CACHE
            ui._BUS_CURSOR, ui._BUS_EVENT_CACHE = 0, []
            try:
                with mock.patch.object(ui.subprocess, "run",
                                       return_value=subprocess.CompletedProcess([], 0, "\n".join(lines), "")) as run:
                    events = ui.bus_history(cfg)
            finally:
                ui._BUS_CURSOR, ui._BUS_EVENT_CACHE = old_cursor, old_cache
            args = run.call_args.args[0]
            self.assertEqual(args[1:], ["history", "--room", "#muse:verify", "--since", "0", "--limit", "200"])
            self.assertEqual(len(events), 40)
            self.assertEqual(events[0]["seq"], 161)
            self.assertEqual(events[-1]["conversation_id"], "ui-123456")
            self.assertEqual(events[-1]["to"], "Cue local")
            self.assertEqual(events[-1]["body"], "hello")
            self.assertEqual(events[-1]["message_id"], "abcdef0123456789")

    def test_bus_history_advances_cursor_on_followup_reads(self):
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            cfg = {"root": root}
            bus = os.path.join(root, "doing-projects", "agent-bus", "target", "debug", "bus.exe")
            os.makedirs(os.path.dirname(bus))
            open(bus, "wb").close()
            outputs = ["[41] local:opencode:general (chat): first\n",
                       "[42] local:opencode:general (chat): second\n"]
            calls = []

            def fake_run(args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, outputs[len(calls) - 1], "")

            old_cursor, old_cache = ui._BUS_CURSOR, ui._BUS_EVENT_CACHE
            ui._BUS_CURSOR, ui._BUS_EVENT_CACHE = 0, []
            try:
                with mock.patch.object(ui.subprocess, "run", side_effect=fake_run):
                    first = ui.bus_history(cfg)
                    second = ui.bus_history(cfg)
            finally:
                ui._BUS_CURSOR, ui._BUS_EVENT_CACHE = old_cursor, old_cache
            self.assertEqual(first[-1]["seq"], 41)
            self.assertEqual([event["seq"] for event in second], [41, 42])
            self.assertEqual([[args[args.index("--since") + 1], args[args.index("--limit") + 1]]
                              for args in calls], [["0", "200"], ["41", "200"]])

    def test_relay_event_polling_is_capped_at_twenty_pages(self):
        calls = []

        class FullPageRelay:
            def list_events(self, since, limit):
                calls.append((since, limit))
                return [{"seq": since + n + 1} for n in range(limit)]

        old_cursor, old_cache = ui._EVENT_CURSOR, ui._EVENT_CACHE
        old_client = ui.relay_client
        ui._EVENT_CURSOR, ui._EVENT_CACHE = 0, []
        ui.relay_client = lambda cfg: FullPageRelay()
        try:
            events = ui.fetch_events_incremental({})
        finally:
            ui._EVENT_CURSOR, ui._EVENT_CACHE = old_cursor, old_cache
            ui.relay_client = old_client
        self.assertEqual(len(calls), 20)
        self.assertTrue(all(limit == 50 for _since, limit in calls))
        self.assertEqual(calls[-1][0], 950)
        self.assertEqual(len(events), 80)

    def test_relay_state_merges_bus_messages_without_bridge_duplicates(self):
        relay_event = {"seq": 9, "author_id": "local:opencode:general", "kind": "message",
                       "conversation_id": "general",
                       "body": "[bus->relay] room=#muse:verify seq=7 from=human@telegram kind=chat\nhello"}
        bus_event = {"seq": 7, "author_id": "human@telegram", "kind": "chat",
                     "conversation_id": "general", "body": "hello"}
        ui_event = ui.unwrap_ui_message({"seq": 8, "author_id": "human@telegram", "kind": "chat",
                     "conversation_id": "general",
                     "body": "[ui id=abcdef0123456789 scope=conversation from=human%3Amanto "
                             "to=Cue%20local conversation=general] local hello"})

        class Relay:
            def list_events(self, since, limit):
                return [relay_event]

        original = (ui.relay_try, ui.relay_client, ui.bus_history, ui._EVENT_CURSOR,
                    ui._EVENT_CACHE, list(ui.LOCAL_EVENTS))
        ui.relay_try = lambda cfg, path: ({"projects": [{"project_id": "agent-bus",
            "conversations": [{"conversation_id": "general", "title": "General"}]}]}
            if path == "/relay/projects" else {"jobs": []})
        ui.relay_client = lambda cfg: Relay()
        ui.bus_history = lambda cfg: [bus_event, ui_event]
        ui._EVENT_CURSOR, ui._EVENT_CACHE = 0, []
        ui.LOCAL_EVENTS.clear()
        try:
            source, _projects, events = ui.collect_state(self.cfg)
        finally:
            ui.relay_try, ui.relay_client, ui.bus_history = original[:3]
            ui._EVENT_CURSOR, ui._EVENT_CACHE = original[3:5]
            ui.LOCAL_EVENTS[:] = original[5]
        self.assertEqual(source, "relay")
        self.assertEqual([event.get("seq") for event in events], [9, 8])
        self.assertEqual(events[-1]["body"], "local hello")
        self.assertEqual(events[-1]["to"], "Cue local")

    def test_new_conversation_persists_and_is_searchable(self):
        code, created = self.call("/api/conversations", {"title": "New UI thread"})
        self.assertEqual(code, 201)
        cid = created["conversation"]["conversation_id"]
        self.assertRegex(cid, r"^ui-[0-9a-f]{24}$")
        self.assertFalse(os.path.exists(os.path.join(self.cfg["state_dir"], "conversations.json")))
        code, state = self.call("/api/state")
        self.assertEqual(code, 200)
        self.assertTrue(any(c.get("conversation_id") == cid
                            for p in state["projects"] for c in p["conversations"]))
        code, found = self.call("/api/search?q=New%20UI%20thread")
        self.assertEqual(code, 200)
        self.assertEqual(found["results"][0]["conversation_id"], cid)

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
        self.assertRegex(html, r"TIERS=\[[0-9,]+\]")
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
        self.assertEqual(resp["record"]["text"], "friday quota ping")
        self.assertEqual(resp["record"]["author"], "human:manto")
        self.assertEqual(resp["record"]["due_at"], 1797570000)
        code, st = self.call("/api/state")
        self.assertEqual(code, 200)
        summaries = st["tasks"]["todos"]
        self.assertTrue(any(todo["status_code"] == "queued" for todo in summaries))
        self.assertTrue(all(set(todo) == {"status_code", "status", "rationale"}
                            for todo in summaries))
        self.assertNotIn("friday quota ping", json.dumps(summaries))

    def test_todo_summaries_omit_private_fields_from_state_and_tasks(self):
        import tasks as task_module
        with tempfile.TemporaryDirectory() as root:
            state_dir = os.path.join(root, "state")
            store = task_module.TaskStore(state_dir)
            store.data["todos"] = [{
                "id": "todo_private_identifier", "text": "PRIVATE TODO DESCRIPTION",
                "author": "private-author@example.test", "due_at": 1797570000,
                "done": False, "ts": 1234567890,
            }, {
                "id": "todo_another_private_identifier", "text": "ANOTHER PRIVATE TODO",
                "author": "another-private-author", "due_at": 1797570100,
                "done": True, "ts": 1234567891,
            }]
            store.save()
            cfg = {"state_dir": state_dir}
            with (mock.patch.object(ui.Handler, "cfg", cfg),
                  mock.patch.object(ui, "collect_state", return_value=("local-fallback", [], [])),
                  mock.patch.object(ui, "identities_view", return_value=[]),
                  mock.patch.object(ui, "health_summary", return_value={})):
                for path in ("/api/state", "/api/tasks"):
                    with self.subTest(path=path):
                        code, response = self.call(path)
                        self.assertEqual(code, 200)
                        summaries = (response["tasks"]["todos"] if path == "/api/state"
                                     else response["todos"])
                        self.assertEqual(summaries, [
                            {"status_code": "queued", "status": "Queued",
                             "rationale": "Work is waiting to start."},
                            {"status_code": "completed", "status": "Completed",
                             "rationale": "Work is marked complete."},
                        ])
                        serialized = json.dumps(response)
                        for private_value in ("PRIVATE TODO DESCRIPTION", "todo_private_identifier",
                                              "private-author@example.test", "1797570000",
                                              "ANOTHER PRIVATE TODO", "todo_another_private_identifier",
                                              "another-private-author", "1797570100"):
                            self.assertNotIn(private_value, serialized)

    def test_task_status_summary_does_not_leak_raw_task_metadata(self):
        import tasks as task_module
        with tempfile.TemporaryDirectory() as root:
            state_dir = os.path.join(root, "state")
            store = task_module.TaskStore(state_dir)
            store.data.update({
                "subtasks": {"sub_private": {"id": "sub_private", "title": "private task text",
                                               "status": "running", "job_id": "job_private"}},
                "approvals": {"job_private": {"job_id": "job_private", "state": "blocked-approval",
                                                 "reason": "private approval reason",
                                                 "blocked_by": "private-author"}},
                "assignments": [{"task": "private assignment body", "assignee": "private-recipient",
                                 "author": "private-author"}],
                "bid_notices": [{"task": "private notice body", "author": "private-author"}],
            })
            store.save()
            summary = json.dumps(ui.tasks_summary({"state_dir": state_dir}))
        for private_value in ("private task text", "job_private", "private approval reason",
                              "private-author", "private assignment body", "private-recipient",
                              "private notice body"):
            self.assertNotIn(private_value, summary)

    def test_contrast_main_text_pairs(self):
        self.assertGreaterEqual(contrast("#1a1a1a", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#47514b", "#f7f6f1"), 4.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
