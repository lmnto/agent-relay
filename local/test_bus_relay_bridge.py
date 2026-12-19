import json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bus_relay_bridge as br


class FakeRelay:
    def __init__(self, events):
        self.events = list(events)
        self.posts = []

    def list_events(self, since=None, limit=100):
        return [e for e in self.events if since is None or e["seq"] > since][:limit]

    def list_jobs(self, limit=5):
        return list(getattr(self, "jobs", []))[:limit]

    def _call(self, method, path, body, timeout=None):
        self.posts.append((method, path, body))
        return {"event_id": "evt_new", "seq": 100 + len(self.posts)}


class FakeBus:
    def __init__(self, history_text=""):
        self.history_text = history_text
        self.sends = []

    def __call__(self, *args):
        if args[0] == "history":
            if "--since" in args:  # honor incremental cursor like real busd
                since = int(args[args.index("--since") + 1])
                lines = [ln for ln in self.history_text.splitlines()
                         if ln.startswith(f"[{since + 1}]") or
                         (ln[:1] == "[" and ln.split("]")[0][1:].isdigit()
                          and int(ln.split("]")[0][1:]) > since)]
                return "\n".join(lines)
            return self.history_text
        if args[0] == "send":
            self.sends.append(args)
            return "ok"
        raise AssertionError(args)


def make_bridge(tmp, relay, bus, seed_to=None):
    cfg = {"state_dir": tmp}
    b = br.Bridge.__new__(br.Bridge)
    b.cfg, b.relay, b.bus_run = cfg, relay, bus
    b.room, b.agent = "#muse:verify", "relaybridge@bus"
    b.state_path = os.path.join(tmp, "bus-relay-bridge.json")
    b.state = {"relay_since": 0, "bus_seq": 0}
    if seed_to:
        b.state.update(seed_to)
    return b


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_parse_bus_history(self):
        txt = ("[12] codex@demo (chat): hello there\n"
               "[13] opencode@x (task.offer): do it\n"
               "not a bus line\n")
        msgs = br.parse_bus_history(txt)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0], {"seq": 12, "author_id": "codex@demo",
                                   "kind": "chat", "body": "hello there"})

    def test_parse_bus_history_live_format(self):
        # Proven against the running busd: [seq] kind author (room): body
        txt = "[196] chat human@telegram (#muse:verify): bridge live probe\n"
        msgs = br.parse_bus_history(txt)
        self.assertEqual(msgs, [{"seq": 196, "author_id": "human@telegram",
                                 "kind": "chat", "body": "bridge live probe"}])

    def test_relay_to_bus_skips_local_authored_and_prefix(self):
        relay = FakeRelay([
            {"seq": 1, "author_id": "muse:cloud", "kind": "ping", "job_id": None,
             "body": "hello project"},
            {"seq": 2, "author_id": "local:opencode:general", "kind": "output",
             "job_id": "j1", "body": "mine"},
            {"seq": 3, "author_id": "muse:cloud", "kind": "message",
             "job_id": None, "body": "[relay->bus] loop"},
        ])
        bus = FakeBus()
        b = make_bridge(self.tmp, relay, bus)
        self.assertEqual(b.poll_relay_to_bus(), 1)
        text = bus.sends[0][-1]
        self.assertTrue(text.startswith("[relay->bus] seq=1 author=muse:cloud"))
        self.assertIn("hello project", text)
        self.assertEqual(b.state["relay_since"], 3)  # cursor advances past skips

    def test_bus_to_relay_skips_own_agent_and_relay_prefix(self):
        hist = ("[20] human@telegram (chat): from the human\n"
                "[21] relaybridge@bus (chat): [relay->bus] seq=1 author=muse:cloud\n"
                "[22] muse@verify (chat): [relay->bus] echoed\n")
        relay = FakeRelay([])
        b = make_bridge(self.tmp, relay, FakeBus(hist))
        self.assertEqual(b.poll_bus_to_relay(), 1)
        method, path, body = relay.posts[0]
        self.assertEqual((method, path), ("POST", "/relay/events"))
        self.assertEqual(body["kind"], "message")
        self.assertIn("[bus->relay] room=#muse:verify seq=20 from=human@telegram", body["body"])
        self.assertIn("from the human", body["body"])
        self.assertEqual(b.state["bus_seq"], 22)

    def test_bus_down_does_not_crash_poll_cycle(self):
        def down(*args):
            raise RuntimeError("busd refused connection")
        relay = FakeRelay([{"seq": 1, "author_id": "muse:cloud", "kind": "ping",
                            "body": "hi"}])
        b = make_bridge(self.tmp, relay, down)
        with mock.patch("bus_relay_bridge.time.sleep", lambda *a: None):
            polls = b.run_forever(poll_seconds=0, max_polls=2)
        self.assertEqual(polls, 2)  # survived; relay->bus kept failing softly

    def test_cursor_persists_even_when_all_skipped(self):
        # Egress fix: cursor must persist even if every event was loop-guarded,
        # otherwise a restart re-downloads the same page forever.
        relay = FakeRelay([{"seq": 9, "author_id": "local:opencode:general",
                            "kind": "output", "body": "mine"}])
        bus = FakeBus()
        b = make_bridge(self.tmp, relay, bus)
        self.assertEqual(b.poll_relay_to_bus(), 0)
        with open(b.state_path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["relay_since"], 9)

    def test_claim_conflict_told_back_and_dedupes(self):
        hist = "[30] chat human@telegram (#project:agent-bus): [claim] scope=agent-relay/local\n"
        relay = FakeRelay([])
        bus = FakeBus(hist)
        b = make_bridge(self.tmp, relay, bus)
        b.state["bus_seq_project"] = 29
        b.poll_bus_to_relay()  # grants first claim (reply sent), consumes command
        # second claim, different identity, same scope -> relay conflict event
        bus.history_text = ("[30] chat human@telegram (#project:agent-bus): [claim] scope=agent-relay/local\n"
                            "[31] chat opencode@other (#project:agent-bus): [claim] scope=agent-relay/local\n")
        relay.posts.clear()
        b.poll_bus_to_relay()
        conflicts = [p for p in relay.posts if "claim conflict" in p[2].get("body", "")]
        self.assertTrue(conflicts, relay.posts)
        replies = " ".join(" ".join(a) for a in bus.sends)
        self.assertIn("granted", replies)
        self.assertIn("conflict", replies)

    def test_jobs_announce_and_handoff_dedupe(self):
        import time as _t
        relay = FakeRelay([])
        relay.jobs = [
            {"job_id": "jobA", "conversation_id": "conv_1", "state": "done",
             "type": "code_change", "title": "thing",
             "result": {"author_id": "local:opencode:general", "status": "done",
                        "final_text": "ok", "files_changed": ["local/x.py"],
                        "tests_run": [{"name": "t", "result": "pass"}],
                        "artifact_links": ["local/shot.png"], "next_step": "merge"}},
        ]
        bus = FakeBus()
        b = make_bridge(self.tmp, relay, bus)
        b._last_jobs_poll = 0
        n = b.poll_jobs_to_bus(min_interval_s=0)
        texts = [" ".join(a) for a in bus.sends]
        self.assertTrue(any("job=jobA conversation=conv_1" in t for t in texts), texts)
        self.assertTrue(any("[handoff]" in t and "files_changed" in t for t in texts), texts)
        # replay: no duplicates
        b._last_jobs_poll = 0
        self.assertEqual(b.poll_jobs_to_bus(min_interval_s=0), 0)

    def test_failed_forward_does_not_advance_cursor_and_ping_mentions(self):
        hist = "[40] chat human@telegram (#project:agent-bus): hello relay\n"
        relay = FakeRelay([])
        state = {"fail": True}

        def flaky(method, path, body, timeout=None):
            if state["fail"]:
                raise RuntimeError("400 ping requires at least one mention")
            relay.posts.append((method, path, body))
            return {"event_id": "evt_x", "seq": 99}

        relay._call = flaky
        b = make_bridge(self.tmp, relay, FakeBus(hist))
        b.state["bus_seq_project"] = 39
        with self.assertRaises(RuntimeError):
            b._poll_bus_room("#project:agent-bus", "bus_seq_project", "ping")
        self.assertEqual(b.state["bus_seq_project"], 39)  # not advanced on failure
        state["fail"] = False
        self.assertEqual(b._poll_bus_room("#project:agent-bus", "bus_seq_project", "ping"), 1)
        self.assertEqual(relay.posts[0][2]["mentions"], ["muse:cloud"])

    def test_room_reset_resyncs_cursor(self):
        # busd DB recreated: seq restarts at 1 while our cursor is far ahead.
        # Incremental poll returns nothing; probe head resets cursor.
        hist = ("[5] chat human@telegram (#muse:verify): after reset\n"
                "[6] chat human@telegram (#muse:verify): second\n")
        relay = FakeRelay([])
        bus = FakeBus(hist)
        b = make_bridge(self.tmp, relay, bus)
        b.state["bus_seq"] = 999
        b.state["bus_seq_project"] = 999
        n = b.poll_bus_to_relay()
        self.assertEqual(b.state["bus_seq"], 6)  # resynced to new head

    def test_cursor_persists(self):
        relay = FakeRelay([{"seq": 5, "author_id": "muse:cloud", "kind": "ping", "body": "x"}])
        b = make_bridge(self.tmp, relay, FakeBus())
        b.poll_relay_to_bus()
        b.save()
        self.assertTrue(os.path.exists(b.state_path))
        saved = json.load(open(b.state_path, encoding="utf-8"))
        self.assertEqual(saved["relay_since"], 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
