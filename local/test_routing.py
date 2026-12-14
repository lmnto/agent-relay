import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import routing as rt


def cards(**over):
    base = {
        rt.LOCAL: {"agent_id": rt.LOCAL, "presence": "busy"},
        rt.PERIHEL: {"agent_id": rt.PERIHEL, "presence": "idle"},
        rt.MUSE_CLOUD: {"agent_id": rt.MUSE_CLOUD, "presence": "online"},
        rt.MUSE_VM: {"agent_id": rt.MUSE_VM, "presence": "offline"},
    }
    base.update(over)
    return list(base.values())


class RoutingTests(unittest.TestCase):
    def test_write_always_local(self):
        d = rt.decide("code_change", cards())
        self.assertEqual(d["assignee"], rt.LOCAL)
        down = cards(**{rt.LOCAL: {"agent_id": rt.LOCAL, "presence": "offline"}})
        d2 = rt.decide("build_test", down)
        self.assertIsNone(d2["assignee"])
        self.assertIn("never route to a VM", d2["reason"])

    def test_readonly_fallback_order(self):
        self.assertEqual(rt.decide("local_check", cards())["assignee"], rt.LOCAL)
        down = cards(**{rt.LOCAL: {"agent_id": rt.LOCAL, "presence": "offline"}})
        self.assertEqual(rt.decide("summarise_file", down)["assignee"], rt.PERIHEL)

    def test_reasoning_cloud_then_vm_only_when_fresh(self):
        self.assertEqual(rt.decide("review", cards())["assignee"], rt.MUSE_CLOUD)
        no_cloud = [c for c in cards() if c["agent_id"] != rt.MUSE_CLOUD]
        d = rt.decide("review", no_cloud)  # muse_vm offline -> none
        self.assertIsNone(d["assignee"])
        fresh_vm = no_cloud + [{"agent_id": rt.MUSE_VM, "presence": "idle"}]
        fresh_vm = [c for c in fresh_vm if c["agent_id"] != rt.MUSE_VM] + \
                   [{"agent_id": rt.MUSE_VM, "presence": "idle"}]
        self.assertEqual(rt.decide("design", fresh_vm)["assignee"], rt.MUSE_VM)

    def test_fetch_lightpanda_never_assignee(self):
        d = rt.decide("fetch", cards())
        self.assertEqual(d["tool"], "lightpanda-untrusted")
        self.assertNotIn("lightpanda", d["assignee"])

    def test_assignee_mismatch_exact_error(self):
        err = rt.check_assignee({"assignee": rt.PERIHEL}, rt.LOCAL)
        self.assertIn("assignee mismatch", err)
        self.assertIsNone(rt.check_assignee({"assignee": rt.LOCAL}, rt.LOCAL))
        self.assertIsNone(rt.check_assignee({}, rt.LOCAL))


if __name__ == "__main__":
    unittest.main(verbosity=2)
