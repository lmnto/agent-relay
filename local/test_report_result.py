import json, os, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import report_result as rr


class ReportResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_load_envelope_flags_override_file(self):
        path = os.path.join(self.tmp, "env.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"final_text": "from file", "status": "done",
                       "files_changed": ["x.py"]}, f)
        args = mock.Mock(envelope=path, stdin=False, final_text="from flag",
                         status=None, next_step=None, conversation_id=None,
                         project_id=None, exact_error=None, files=None,
                         tests=None, artifacts=None)
        env = rr.load_envelope(args)
        self.assertEqual(env["final_text"], "from flag")
        self.assertEqual(env["files_changed"], ["x.py"])

    def test_publish_posts_output_event_with_token_stamped_author(self):
        cfg = {"relay_base_url": "https://relay.invalid", "state_dir": self.tmp}
        called = {}

        class FakeClient:
            def __init__(self, base, token):
                called["token"] = token
                called["base"] = base

            def _call(self, method, path, body, timeout=None):
                called["method"] = method
                called["path"] = path
                called["body"] = body
                return {"event_id": "evt_1", "seq": 9,
                        "author_id": "local:opencode:general", "kind": "output"}

        with mock.patch.object(rr.dm, "ensure_token", return_value="tok123"), \
             mock.patch.object(rr.dm, "RelayClient", FakeClient):
            resp = rr.publish(cfg, "job123", {
                "final_text": "DONE", "files_changed": ["a.py"],
                "tests_run": [{"name": "t", "result": "pass"}]})

        self.assertEqual(called["method"], "POST")
        self.assertEqual(called["path"], "/relay/events")
        self.assertEqual(called["token"], "tok123")
        body = called["body"]
        self.assertEqual(body["job_id"], "job123")
        self.assertEqual(body["kind"], "output")
        self.assertEqual(body["project_id"], "agent-bus")
        parsed = json.loads(body["body"])
        self.assertEqual(parsed["final_text"], "DONE")
        self.assertEqual(parsed["files_changed"], ["a.py"])
        self.assertEqual(parsed["tests_run"], [{"name": "t", "result": "pass"}])
        # No impersonation: body must not assert a human/cloud author.
        self.assertNotIn("human:", body["body"])
        self.assertNotIn("muse:", body["body"])
        self.assertEqual(resp["event_id"], "evt_1")

    def test_instruction_wrapper_contains_exact_command_with_job_id(self):
        # The daemon must tell the agent the exact report_result command.
        import daemon as dm
        oc = dm.OpenCodeClient()
        d = dm.Daemon({"root": self.tmp, "state_dir": self.tmp,
                       "current_session_id": "ses_general"}, None, oc)
        job = {"job_id": "jobXYZ", "instruction": "do work",
               "session_mode": "current", "folder": ".", "timeout_s": 5}
        # Rebuild the instruction string the same way process_one does.
        # Read it via a stubbed admit that captures the text.
        captured = {}

        class CapOC:
            def admit_synthetic(self, sid, text, adm_id):
                captured["text"] = text
                return {"time": {"created": 1}}

            def list_messages(self, sid):
                return [{"type": "assistant", "id": "m",
                         "time": {"created": 2, "completed": 3},
                         "content": [{"type": "text", "text": "ok"}]}]

            def session_info(self, sid):
                return {"time": {"idle": 999}}

        d.oc = CapOC()
        d.relay = mock.Mock()
        d.process_one(job)
        self.assertIn("python3 local/report_result.py", captured["text"])
        self.assertIn("--job-id jobXYZ", captured["text"])
        self.assertIn("--final-text", captured["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
