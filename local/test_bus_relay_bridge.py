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

    def _call(self, method, path, body, timeout=None):
        self.posts.append((method, path, body))
        return {"event_id": "evt_new", "seq": 100 + len(self.posts)}


class FakeBus:
    def __init__(self, history_text=""):
        self.history_text = history_text
        self.sends = []

    def __call__(self, *args):
        if args[0] == "history":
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
