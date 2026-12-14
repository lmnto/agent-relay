import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import baton


def sample(**kw):
    base = dict(round_no=1, from_agent="muse:cloud", to_agent="local:opencode:general",
                conversation_id="conv_1", job_id="job-1", relay_seq_head=10,
                session_ids={"muse:cloud": "ses_m"}, summary="go",
                artifacts=[{"path": "local/x.py", "sha": "abc", "size": 42}],
                model_id="muse-ember-1.1-free", now=1000.0)
    base.update(kw)
    return baton.make_packet(**base)


class BatonTests(unittest.TestCase):
    def test_deterministic_id_and_ok(self):
        p = sample()
        self.assertEqual(p["packet_id"], baton.packet_id(1, "muse:cloud", "job-1"))
        self.assertEqual(baton.validate(p, now=1001.0)[0], "ok")
        self.assertTrue(p["markers"][0].startswith("BATON-R2-") or p["markers"][0].startswith("BATON-R1-"))

    def test_expired_and_hop_cap_stop(self):
        p = sample(now=0.0)
        self.assertEqual(baton.validate(p, now=99999.0)[0], "stop")
        p2 = sample(hop_count=9, now=1000.0)
        self.assertEqual(baton.validate(p2, now=1001.0)[0], "stop")

    def test_duplicate_idempotent(self):
        p = sample(now=1000.0)
        self.assertEqual(baton.validate(p, seen_ids={p["packet_id"]}, now=1001.0)[0], "duplicate")

    def test_summary_secret_and_blob_rejected(self):
        p = sample(now=1000.0)
        p["summary"] = "x" * 501  # bypass make_packet truncation: validate must catch
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")
        p = sample(summary="key AKIAIOSFODNN7EXAMPLE inside", now=1000.0)
        st, errs = baton.validate(p, now=1001.0)
        self.assertEqual(st, "invalid")
        self.assertTrue(any("secret" in e for e in errs))
        p = sample(artifacts=[{"path": "x", "content": "..."}], now=1000.0)
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")

    def test_bad_marker_and_id_mismatch(self):
        p = sample(now=1000.0)
        p["markers"] = ["NOPE"]
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")
        p = sample(now=1000.0)
        p["packet_id"] = "deadbeefdead"
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")

    def test_complete_hop_recomputes_packet_id_and_validates(self):
        p = sample(now=1000.0)
        n = baton.complete_hop(p, "local:opencode:general", session_id="ses_local")
        self.assertNotEqual(n["packet_id"], p["packet_id"])
        self.assertEqual(n["packet_id"], baton.packet_id(n["round"], n["from_agent"], n["job_id"]))
        self.assertEqual(baton.validate(n, now=1001.0)[0], "ok")

    def test_malformed_types_invalid_not_raise(self):
        for bad in ({"expires_at": "soon"}, {"hop_count": "many"},
                    {"hop_count": True}, {"expires_at": True}, {"round": "1"}):
            p = sample(now=1000.0)
            p.update(bad)
            st, errs = baton.validate(p, now=1001.0)
            self.assertEqual(st, "invalid", bad)
            self.assertTrue(errs)

    def test_forged_or_missing_marker_rejected(self):
        p = sample(now=1000.0)
        p["markers"] = ["BATON-R999-MUSE-CLOUD-OK"]
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")
        p = sample(now=1000.0)
        p["markers"] = []
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")

    def test_unbounded_tests_and_next_step_capped(self):
        p = sample(now=1000.0)
        p["tests_run"] = ["t"] * 51
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")
        p = sample(now=1000.0)
        p["next_step"] = "n" * 501
        self.assertEqual(baton.validate(p, now=1001.0)[0], "invalid")

    def test_complete_hop_advances(self):
        p = sample(now=1000.0)
        n = baton.complete_hop(p, "local:opencode:general", session_id="ses_local")
        self.assertEqual(n["hop_count"], p["hop_count"] + 1)
        self.assertEqual(n["session_ids"]["local:opencode:general"], "ses_local")
        self.assertTrue(n["markers"][-1].startswith("BATON-R2-LOCAL-OPENCODE-GENERAL-OK"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
