#!/usr/bin/env python3
"""Pure-logic tests for dispatcher.py: fallback planning, job building, launch guard.

Run: python -I local/test_dispatcher.py   (or python -m unittest local.test_dispatcher)
No network, no token, no app launched.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatcher as d  # noqa: E402


def cfg_fixture():
    here = Path(__file__).resolve().parent
    with open(here / "lineup.json", encoding="utf-8") as f:
        return json.load(f)


class PlanChain(unittest.TestCase):
    def setUp(self):
        self.cfg = cfg_fixture()

    def test_primary_must_exist_and_be_summonable(self):
        with self.assertRaises(ValueError):
            d.plan_chain({"harness": "nope", "prompt": "x"}, self.cfg)
        with self.assertRaises(ValueError):
            d.plan_chain({"harness": "muse-cloud", "prompt": "x"}, self.cfg)

    def test_chain_dedupes_and_keeps_order(self):
        chain = d.plan_chain({"harness": "oracle-micro1", "fallback": ["zcode", "oracle-micro1", "opencode-muse-vm"],
                              "prompt": "x"}, self.cfg)
        self.assertEqual([h["id"] for h in chain], ["oracle-micro1", "zcode", "opencode-muse-vm"])

    def test_fallback_only_for_mailbox_primary(self):
        with self.assertRaises(ValueError):
            d.plan_chain({"harness": "cue-desktop", "fallback": ["zcode"], "prompt": "x"}, self.cfg)
        with self.assertRaises(ValueError):
            d.plan_chain({"harness": "oracle-micro1", "fallback": ["cue-desktop"], "prompt": "x"}, self.cfg)

    def test_every_mailbox_member_needs_identity(self):
        c = json.loads(json.dumps(self.cfg))
        for h in c["harnesses"]:
            if h["id"] == "oracle-micro1":
                h["identity"] = None
        with self.assertRaises(ValueError):
            d.plan_chain({"harness": "oracle-micro1", "prompt": "x"}, c)

    def test_chain_cap(self):
        fb = ["zcode", "opencode-muse-vm", "manus-vm", "cue-sandbox", "opencode-local"]
        with self.assertRaises(ValueError):
            d.plan_chain({"harness": "oracle-micro1", "fallback": fb, "prompt": "x"}, self.cfg)


class ShouldReassign(unittest.TestCase):
    job = lambda self, **kw: {"state": "pending", "claimed_by": None, "attempts": 0, **kw}  # noqa: E731

    def test_reassign_when_pending_untried_and_timed_out(self):
        self.assertTrue(d.should_reassign(self.job(), 0, 3, 95, 90))

    def test_no_reassign_before_timeout(self):
        self.assertFalse(d.should_reassign(self.job(), 0, 3, 60, 90))

    def test_no_reassign_once_claimed(self):
        self.assertFalse(d.should_reassign(self.job(claimed_by="x", state="claimed"), 0, 3, 95, 90))

    def test_no_reassign_when_attempted(self):
        self.assertFalse(d.should_reassign(self.job(attempts=1), 0, 3, 95, 90))

    def test_no_reassign_when_chain_exhausted(self):
        self.assertFalse(d.should_reassign(self.job(), 2, 3, 95, 90))


class BuildJob(unittest.TestCase):
    def test_job_shape_matches_worker_contract(self):
        cfg = cfg_fixture()
        chain = d.plan_chain({"harness": "oracle-micro1", "fallback": ["zcode"], "prompt": "say hi"}, cfg)
        job = d.build_job(cfg, chain[0], {"prompt": "say hi", "type": "ping", "model": "p/m", "agent": "build"},
                          chain, "abcdef123456")
        self.assertEqual(job["assignee_id"], "muse:vm:oracle-micro1")
        self.assertEqual(job["type"], "ping")
        self.assertEqual(job["session_mode"], "new")
        self.assertFalse(job["allow_write"])
        self.assertEqual(job["dispatch"]["fallback_chain"], ["local:zcode:general"])
        self.assertEqual(job["dispatch"]["model"], "p/m")
        self.assertIn(chain[0]["label"], job["title"])
        self.assertLessEqual(len(job["title"]), 200)
        self.assertTrue(job["job_id"].endswith("dispatch-123456"))  # last 6 of the 12-char dispatch id

    def test_bad_type_falls_back_to_task(self):
        cfg = cfg_fixture()
        h = d.by_id(cfg)["zcode"]
        job = d.build_job(cfg, h, {"prompt": "x", "type": "delete_everything"}, [h], "ffffffffffff")
        self.assertEqual(job["type"], "task")

    def test_parse_model(self):
        self.assertEqual(d.parse_model("nvidia/nemotron-4"), {"providerID": "nvidia", "modelID": "nemotron-4"})
        self.assertIsNone(d.parse_model("nomodel"))
        self.assertIsNone(d.parse_model(""))


class LaunchGuard(unittest.TestCase):
    def test_only_known_schemes(self):
        for bad in ("file:///C:/Windows", "calc.exe", "\\\\server\\share", "javascript:alert(1)"):
            with self.assertRaises(ValueError):
                d.launch({}, bad)
        opened = []
        for good in ("cue://desktop/app/agents/x", "manus://", "workbuddy-ai://", "http://127.0.0.1:47121/"):
            # os.startfile is stubbed so nothing actually opens
            if os.name == "nt":
                os.startfile = lambda t: opened.append(t)
            self.assertTrue(d.launch({}, good)["ok"])
        self.assertEqual(len(opened), 4 if os.name == "nt" else 0)


class Store(unittest.TestCase):
    def test_roundtrip_newest_first(self):
        with tempfile.TemporaryDirectory() as td:
            s = d.Store(td)
            s.put({"id": "a", "created_at": "2027-01-02T10:00:00Z"})
            s.put({"id": "b", "created_at": "2027-01-02T11:00:00Z"})
            s.put({"id": "a", "created_at": "2027-01-02T12:00:00Z"})
            self.assertEqual([r["id"] for r in d.Store(td).all()], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
