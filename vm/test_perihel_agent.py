#!/usr/bin/env python3
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import perihel_agent as pa


class PerihelAgentTest(unittest.TestCase):
    def test_identity_constants(self):
        self.assertEqual(pa.AGENT_ID, "vm:perihel:opencode")
        self.assertEqual(pa.LIGHTPANDA_ID, "vm:perihel:lightpanda")
        self.assertTrue(pa.RELAY_BASE.startswith("http://127.0.0.1"))

    def test_meminfo_shape(self):
        mem = pa.meminfo()
        self.assertGreater(mem["total_mib"], 0)
        self.assertGreaterEqual(mem["available_mib"], 0)

    def test_credentials_count_only(self):
        creds = pa.opencode_credentials()
        self.assertIn("credentials", creds)
        self.assertNotIn("key", str(creds).lower().replace("credentials", ""))

    def test_backoff_exponential_capped(self):
        self.assertEqual(pa.backoff_seconds(0), pa.POLL_SECONDS)
        seq = [pa.backoff_seconds(n) for n in range(1, 10)]
        self.assertEqual(seq, sorted(seq))
        self.assertEqual(seq[-1], 300)
        self.assertGreaterEqual(seq[0], 10)

    def test_job_action_assignee_isolation(self):
        base = {"assignee_id": pa.AGENT_ID, "allow_write": False,
                "state": "pending"}
        self.assertEqual(pa.job_action(base), "execute")
        self.assertEqual(pa.job_action(
            {**base, "assignee_id": "local:opencode:general"}),
            "skip-not-assigned")
        self.assertEqual(pa.job_action({**base, "assignee_id": None}),
                         "skip-not-assigned")
        self.assertEqual(pa.job_action({**base, "allow_write": True}),
                         "release-write-refused")
        self.assertEqual(pa.job_action({**base, "state": "done"}),
                         "skip-state")

    def test_no_http_claim_endpoints(self):
        src = open(os.path.join(os.path.dirname(__file__),
                                "perihel_agent.py")).read()
        self.assertNotIn('"/relay/agent/claim"', src)
        self.assertNotIn('"/relay/agent/heartbeat"', src)
        self.assertNotIn('"/relay/daemon/claim"', src)

    def test_snapshot_headings(self):
        snap = pa.snapshot_summary()
        if "headings" in snap:
            self.assertTrue(snap["headings"][0].startswith("#"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
