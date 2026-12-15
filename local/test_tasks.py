import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
import tasks as tsk
import secretscan as secs
from test_daemon import FakeOpenCode, make_daemon


class TaskTreeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = tsk.TaskStore(self.tmp)

    def test_tree_rollup_and_caps(self):
        root = self.store.add_subtask(None, "parent")
        a = self.store.add_subtask(root["id"], "child a")
        b = self.store.add_subtask(root["id"], "child b", job_id="job1")
        self.assertEqual(self.store.rollup(root["id"]), "pending")
        self.store.set_status(a["id"], "done")
        self.assertEqual(self.store.rollup(root["id"]), "running")
        self.store.set_status(b["id"], "done")
        self.assertEqual(self.store.rollup(root["id"]), "done")
        with self.assertRaises(ValueError):
            self.store.add_subtask("sub_missing", "orphan")

    def test_depth_cap(self):
        cur = self.store.add_subtask(None, "d0")
        for i in range(tsk.MAX_DEPTH - 1):
            cur = self.store.add_subtask(cur["id"], f"d{i+1}")
        with self.assertRaises(ValueError):
            self.store.add_subtask(cur["id"], "too deep")

    def test_assign_and_bid_records(self):
        r = self.store.assign_direct("do it", "local:opencode:general", "human:manto")
        self.assertEqual(r["assignee"], "local:opencode:general")
        n = self.store.bid_notice("anyone?", "human:manto")
        self.assertIn("no auto-reassign", n["note"])


class TodoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = tsk.TaskStore(self.tmp)

    def test_crud_overdue_and_sort(self):
        a = self.store.add_todo("later", due_at=2000, author="human:manto")
        b = self.store.add_todo("past due", due_at=500, author="human:manto")
        todos = self.store.list_todos(now=1000.0)
        self.assertEqual([t["id"] for t in todos], [b["id"], a["id"]])  # by due
        self.assertTrue(todos[0]["overdue"])
        self.assertFalse(todos[1]["overdue"])
        self.store.set_todo_done(b["id"], True)
        self.assertFalse(self.store.list_todos(now=1000.0)[0]["overdue"])  # done clears
        self.assertTrue(self.store.delete_todo(a["id"]))

    def test_empty_text_rejected(self):
        with self.assertRaises(ValueError):
            self.store.add_todo("   ")


class ApprovalGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_blocks_then_owner_approves_then_proceeds(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        job = {"job_id": "gate1", "conversation_id": "cg", "session_mode": "current",
               "folder": ".", "type": "task", "destructive": True, "timeout_s": 5}
        env = d.process_one(job)
        self.assertEqual(env["status"], "released")
        self.assertIn("blocked-approval", env["exact_error"])
        store = tsk.TaskStore(os.path.join(self.tmp, ".state"))
        rec = store.decide_approval("gate1", True, "human:manto")
        self.assertEqual(rec["decision"], "approved")
        self.assertTrue(store.approval_valid("gate1"))
        env2 = d.process_one(job)
        self.assertEqual(env2["status"], "done")

    def test_non_owner_decision_not_valid(self):
        store = tsk.TaskStore(self.tmp)
        store.block_approval("gate2", "destructive")
        store.decide_approval("gate2", True, "muse:cloud")
        self.assertFalse(store.approval_valid("gate2"))


class SecretScanTests(unittest.TestCase):
    def test_fake_secrets_redacted(self):
        text = ("key AKIAIOSFODNN7EXAMPLE and password=hunter2fake "
                "pairing 145E-BD4A-77C0 sk-abcdefghijklmnop123456 done")
        cleaned, kinds = secs.redact(text)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", cleaned)
        self.assertNotIn("hunter2fake", cleaned)
        self.assertNotIn("145E-BD4A-77C0", cleaned)
        self.assertNotIn("sk-abcdefghijklmnop123456", cleaned)
        self.assertIn("aws-access-key", kinds)
        self.assertIn("[redacted:aws-access-key]", cleaned)

    def test_clean_text_untouched(self):
        cleaned, kinds = secs.redact("ordinary status text about relays")
        self.assertEqual(kinds, [])
        self.assertEqual(cleaned, "ordinary status text about relays")


class FolderAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_traversal_and_absolute_rejected(self):
        for bad in ["../outside", "a/../../outside", r"C:\Windows", "/etc/passwd",
                    r"\\server\share"]:
            with self.assertRaises(dm.JobError, msg=bad):
                dm.resolve_folder(self.tmp, bad)
        self.assertTrue(os.path.isdir(dm.resolve_folder(self.tmp, ".")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
