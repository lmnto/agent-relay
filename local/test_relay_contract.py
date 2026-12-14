"""In-process contract test: daemon heartbeat payload vs real relay.py.

No ports, no network: loads ../relay.py, calls Relay.heartbeat directly
with the exact payload Daemon.heartbeat_payload() builds.
"""
import importlib.util, os, sys, tempfile, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
from test_daemon import FakeOpenCode, make_daemon


def load_relay():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "relay.py")
    spec = importlib.util.spec_from_file_location("agent_relay_server", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RelayContractTests(unittest.TestCase):
    def test_heartbeat_upserts_without_rejections(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "proj"))
        oc = FakeOpenCode()
        general_sid = oc.create_session("general", tmp)
        oc.session_active = lambda: {general_sid: {"type": "running"}}
        d = make_daemon(tmp, oc=oc, current=general_sid)
        d.cfg["general_conversation_id"] = "conv_general"
        d.cfg["subagents"] = [{"id": "b1", "display_name": "build one",
                               "parent_id": "local:opencode:general"}]
        d.conversations.put("conv_a", "ses_mapped_a", "proj", title="relay:conv_a")

        payload = d.heartbeat_payload()
        relay_mod = load_relay()
        relay = relay_mod.Relay(os.path.join(tmp, "relay.db"))
        resp = relay.heartbeat(payload)
        self.assertEqual(resp["identities_rejected"], [], resp)
        self.assertIn("local:opencode:general", resp["identities_upserted"])
        self.assertIn("local:opencode:conv_a", resp["identities_upserted"])
        self.assertIn("local:opencode:conv_general", resp["identities_upserted"])
        self.assertIn("local:subagent:b1", resp["identities_upserted"])
        # result author validation the relay performs:
        self.assertEqual(relay.require_identity("local:opencode:conv_a")["agent_id"],
                         "local:opencode:conv_a")
        with self.assertRaises(ValueError):
            relay.require_identity("local:opencode:never_registered")
        # daemon could never have registered human/muse via this payload:
        payload_bad = dict(payload)
        payload_bad["identities"] = payload["identities"] + [
            {"agent_id": "human:manto", "kind": "human", "trust": "owner"}]
        resp2 = relay.heartbeat(payload_bad)
        self.assertTrue(any("human:manto" in r for r in resp2["identities_rejected"]), resp2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
