#!/usr/bin/env python3
import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import muse_vm_agent as m


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        if self._payload is None:
            return b""
        return json.dumps(self._payload).encode("utf-8")


class FakeOpener:
    """Fake urllib opener: records requests, routes by URL suffix."""

    def __init__(self, claim_job=None):
        self.claim_job = claim_job
        self.calls = []

    def __call__(self, req, timeout=None):
        body = {}
        if req.data:
            body = json.loads(req.data.decode("utf-8"))
        url = req.full_url
        self.calls.append({
            "method": req.get_method(),
            "url": url,
            "body": body,
            "headers": dict(req.headers),
            "auth": req.get_header("Authorization"),
            "timeout": timeout,
        })
        if url.endswith("/relay/pair"):
            payload = {"paired": True, "machine": "muse-vm",
                       "agent_id": m.AGENT_ID}
        elif url.endswith("/relay/daemon/heartbeat"):
            payload = {"ok": True, "agent_id": m.AGENT_ID}
        elif url.endswith("/relay/daemon/claim"):
            if self.claim_job is None:
                payload = {"job": None, "reason": "empty"}
            else:
                payload = {"job": self.claim_job}
        elif url.endswith("/release"):
            payload = {"ok": True}
        elif url.endswith("/result"):
            payload = {"ok": True}
        elif url.endswith("/relay/events"):
            payload = {"ok": True, "kind": "output"}
        else:
            payload = {"ok": True}
        return FakeResponse(payload)

    def find(self, suffix):
        return [c for c in self.calls if c["url"].endswith(suffix)]


class FakeRun:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        if self.results:
            out, err, code = self.results.pop(0)
        else:
            out, err, code = ("hello from opencode", "", 0)
        return subprocess.CompletedProcess(
            args=list(argv), returncode=code, stdout=out, stderr=err)


def make_job(**overrides):
    job = {
        "job_id": "20261214-120000-test01",
        "project_id": "agent-bus",
        "conversation_id": "conv_test",
        "type": "question",
        "title": "Review the notes",
        "instruction": "Review the notes\n\nEnvelope id=test; rules and evidence metadata follow.",
        "allow_write": False,
        "allow_network": False,
    }
    job.update(overrides)
    return job


def make_silent_proof_job(**overrides):
    title = m.SILENT_PROOF_TITLE
    job = make_job(
        job_id=m.SILENT_PROOF_JOB_ID,
        project_id="agent-bus",
        conversation_id="conv_silent_test_20261228",
        folder=".",
        type="task",
        title=title,
        instruction=(
            "[task] " + title
            + "\n\nEnvelope id=20261228-090432-silent-test-20261228-read-only-h-82ad "
            "to=muse:vm:cue-whatsapp via=mailbox port=worker-mailbox "
            "mode=current folder=.\n"
            "Done criteria: task done with evidence, or exact blocker named\n"
            "Evidence needed: structured result: status, files, tests, exact error, next\n"
            "Rules: free tier only, no internet ports, no secrets, no owner name in sends."
        ),
        assignee_id="muse:vm:cue-whatsapp",
        allow_write=False,
        allow_network=False,
        approval_required=False,
    )
    job.update(overrides)
    return job


class MuseVmAgentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_dir = os.path.join(self.tmp.name, "state")

    def make_agent(self, claim_job=None, opener=None):
        opener = opener if opener is not None else FakeOpener(claim_job)
        agent = m.MuseVmAgent(state_dir=self.state_dir,
                              relay_base="https://relay.test/relay",
                              opener=opener)
        return agent, opener

    # -- token ---------------------------------------------------------
    def test_token_generation_600_and_reuse(self):
        agent, _ = self.make_agent()
        token = agent.ensure_token()
        path = m.token_path(self.state_dir)
        mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(len(token), 64)
        self.assertTrue(all(c in "0123456789abcdef" for c in token))
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), token)
        # Second call reuses the same token, still 600.
        self.assertEqual(agent.ensure_token(), token)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_status_token_exists_bool_only(self):
        agent, _ = self.make_agent()
        before = agent.status()
        self.assertIs(before["token_exists"], False)
        token = agent.ensure_token()
        after = agent.status()
        self.assertIs(after["token_exists"], True)
        self.assertNotIn(token, json.dumps(after))
        self.assertEqual(after["agent_id"], "muse:vm:opencode")

    def test_default_state_dir_and_relay_base(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSE_VM_AGENT_STATE", None)
            os.environ.pop("RELAY_BASE", None)
            agent = m.MuseVmAgent(opener=FakeOpener())
            self.assertTrue(agent.state_dir.endswith(
                os.path.join(".local", "state", "muse-vm-agent")))
            self.assertEqual(agent.relay_base,
                             "https://136-118-85-54.sslip.io/relay")

    # -- pair ------------------------------------------------------------
    def test_pair_payload_agent_id(self):
        agent, opener = self.make_agent()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = agent.pair("ABCD-EFGH-IJKL")
        self.assertTrue(result["paired"])
        self.assertEqual(len(opener.calls), 1)
        call = opener.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertTrue(call["url"].endswith("/relay/pair"))
        self.assertEqual(call["body"]["code"], "ABCD-EFGH-IJKL")
        self.assertEqual(call["body"]["machine"], "muse-vm")
        self.assertEqual(call["body"]["agent_id"], "muse:vm:opencode")
        self.assertEqual(len(call["body"]["token"]), 64)
        self.assertIsNone(call["auth"])
        # Token is sent in the payload but never printed.
        self.assertNotIn(call["body"]["token"], out.getvalue())

    # -- heartbeat ---------------------------------------------------------
    def test_heartbeat_identity(self):
        agent, opener = self.make_agent()
        token = agent.ensure_token()
        agent.heartbeat()
        call = opener.find("/relay/daemon/heartbeat")[0]
        self.assertEqual(call["auth"], f"Bearer {token}")
        body = call["body"]
        self.assertEqual(body["machine"], "muse-vm")
        self.assertIs(body["opencode_running"], True)
        ident = body["identity"]
        self.assertEqual(ident["agent_id"], "muse:vm:opencode")
        self.assertEqual(ident["display_name"], "Muse VM OpenCode")
        self.assertEqual(ident["kind"], "agent")
        self.assertEqual(ident["symbol"], "MV")
        self.assertEqual(ident["color"], "#7c3aed")
        self.assertEqual(ident["harness"], "opencode")
        self.assertEqual(ident["device"], "muse-vm")
        self.assertEqual(ident["trust"], "trusted-agent")
        self.assertEqual(ident["capabilities"],
                         ["readonly-review", "free-model"])
        self.assertEqual(ident["presence"], "idle")
        agent.heartbeat(busy=True)
        busy_body = opener.find("/relay/daemon/heartbeat")[-1]["body"]
        self.assertEqual(busy_body["identity"]["presence"], "busy")
        self.assertIs(busy_body["busy"], True)

    def test_simple_opener_without_timeout_kwarg(self):
        seen = []

        def simple_opener(req):
            seen.append(req.full_url)
            return FakeResponse({"ok": True})

        agent = m.MuseVmAgent(state_dir=self.state_dir,
                              relay_base="https://relay.test/relay",
                              opener=simple_opener)
        result = agent.heartbeat()
        self.assertTrue(result["ok"])
        self.assertTrue(seen[0].endswith("/relay/daemon/heartbeat"))

    # -- claim / refusal ---------------------------------------------------
    def test_claim_empty_returns_none(self):
        agent, opener = self.make_agent(claim_job=None)
        fake_run = FakeRun()
        with mock.patch.object(m.subprocess, "run", fake_run):
            self.assertIsNone(agent.once())
        self.assertEqual(fake_run.calls, [])
        claim = opener.find("/relay/daemon/claim")[0]
        self.assertEqual(claim["body"], {"wait_seconds": 5})

    def test_write_job_refused(self):
        for overrides in (
            {"allow_write": True, "type": "task"},
            {"allow_write": False, "type": "code_change"},
            {"allow_write": False, "type": "build_test"},
        ):
            with self.subTest(**overrides):
                agent, opener = self.make_agent(make_job(**overrides))
                fake_run = FakeRun()
                with mock.patch.object(m.subprocess, "run", fake_run):
                    handled = agent.once()
                self.assertEqual(fake_run.calls, [])
                self.assertEqual(handled["status"], "released")
                self.assertIn("refused", handled["exact_error"])
                release = opener.find("/release")
                self.assertEqual(len(release), 1)
                self.assertIn("refused", release[0]["body"]["exact_error"])
                self.assertEqual(opener.find("/result"), [])
                self.assertEqual(opener.find("/relay/events"), [])

    # -- free models ---------------------------------------------------------
    def test_free_model_rotation_list_all_free(self):
        self.assertEqual(m.AGENT_ID, "muse:vm:opencode")
        self.assertEqual(
            m.FREE_MODELS,
            ["muse-ember-1.1-free", "flint-v1.1-free",
             "deepseek-v4.1-flash-free", "mimo-v2.6-flash-free",
             "hy4-flash-free"])
        for model in m.FREE_MODELS:
            self.assertTrue(model.endswith("-free"), model)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSE_VM_MODEL", None)
            rotation = m.rotation_models()
        self.assertTrue(all(x.endswith("-free") for x in rotation))
        self.assertEqual(rotation[0], "opencode/muse-ember-1.1-free")
        self.assertEqual(len(rotation), len(set(rotation)))

    def test_nonfree_env_model_never_used(self):
        agent, _ = self.make_agent()
        fake_run = FakeRun()
        with mock.patch.dict(os.environ,
                             {"MUSE_VM_MODEL": "opencode/some-paid-model"}):
            with mock.patch.object(m.subprocess, "run", fake_run):
                agent.run_opencode(make_job())
        used = fake_run.calls[0]["argv"]
        model = used[used.index("--model") + 1]
        self.assertTrue(model.endswith("-free"))
        self.assertEqual(model, "opencode/muse-ember-1.1-free")

    def test_rate_limit_rotates_to_next_free_model(self):
        agent, opener = self.make_agent(make_job())
        fake_run = FakeRun(results=[
            ("", "429 rate limit exceeded: too many requests", 1),
            ("rotated ok", "", 0),
        ])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSE_VM_MODEL", None)
            with mock.patch.object(m.subprocess, "run", fake_run):
                envelope = agent.once()
        self.assertEqual(len(fake_run.calls), 2)
        models = []
        for call in fake_run.calls:
            argv = call["argv"]
            self.assertTrue(argv[0].endswith("opencode"))
            self.assertEqual(argv[1], "run")
            self.assertEqual(argv[2], "--model")
            models.append(argv[3])
            self.assertEqual(argv[4], "--title")
            self.assertEqual(argv[5], "Review the notes")
            self.assertIs(call["kwargs"]["stdin"], subprocess.DEVNULL)
            self.assertEqual(call["kwargs"]["timeout"], 600)
        self.assertEqual(models, ["opencode/muse-ember-1.1-free",
                                  "opencode/flint-v1.1-free"])
        self.assertTrue(all(x.endswith("-free") for x in models))
        self.assertEqual(envelope["status"], "done")
        self.assertEqual(envelope["final_text"], "rotated ok")
        self.assertEqual(fake_run.calls[0]["argv"][-1], "Review the notes")

    def test_multiline_task_body_is_preserved_and_exact_footer_removed(self):
        title = "Review the notes"
        task_line = "Check the existing session summary."
        job = make_job(
            title=title,
            instruction=(title + "\n" + task_line
                         + "\n\nEnvelope id=f76; rules and evidence metadata follow."
                         + "\nInjected footer metadata is not task text."),
        )
        agent, opener = self.make_agent(job)
        fake_run = FakeRun()
        with mock.patch.object(m.subprocess, "run", fake_run):
            envelope = agent.once()
        self.assertEqual(fake_run.calls[0]["argv"][-1], title + "\n" + task_line)
        self.assertEqual(envelope["status"], "done")
        posted = opener.find("/result")[0]["body"]
        self.assertEqual(posted["status"], "done")
        self.assertIn("hello from opencode", posted["final_text"])

    def test_unrecognized_footer_lookalike_remains_task_text(self):
        title = "Review the notes"
        near_match = "Envelope id=f76; unsupported footer terms must be ignored."
        job = make_job(title=title, instruction=title + "\n\n" + near_match)
        agent, _opener = self.make_agent(job)
        fake_run = FakeRun()
        with mock.patch.object(m.subprocess, "run", fake_run):
            result = agent.run_opencode(job)
        self.assertEqual(result["status"], "done")
        self.assertEqual(fake_run.calls[0]["argv"][-1], title + "\n\n" + near_match)

    def test_live_worker_footer_strips_metadata_and_preserves_title_and_task_lines(self):
        title = "Review the notes"
        instruction = (
            "[question] " + title + "\nCheck the first task line.\n"
            "Preserve this second legitimate instruction.\n\n"
            "Envelope id=20261228-090432-silent-test-20261228-read-only-h-82ad "
            "to=muse:vm:cue-whatsapp via=mailbox port=worker-mailbox "
            "mode=current folder=.\n"
            "Done criteria: task done with evidence\n"
            "Evidence needed: structured result\n"
            "Rules: free tier only, no secrets."
        )
        parsed_title, task = m.parse_claimed_task(make_job(
            title=title, type="question", instruction=instruction))
        self.assertEqual(parsed_title, title)
        self.assertEqual(task, "[question] " + title
                         + "\nCheck the first task line.\n"
                         "Preserve this second legitimate instruction.")
        self.assertNotIn("Done criteria", task)
        self.assertNotIn("Rules:", task)

    def test_live_worker_footer_near_match_remains_task_text(self):
        title = "Review the notes"
        near_match = (
            "Envelope id=test to=muse:vm:cue-whatsapp via=mailbox "
            "port=worker-mailbox mode=legacy folder=."
        )
        job = make_job(title=title, instruction=title + "\n\n" + near_match
                       + "\nThis remains task text.")
        parsed_title, task = m.parse_claimed_task(job)
        self.assertEqual(parsed_title, title)
        self.assertEqual(task, title + "\n\n" + near_match
                         + "\nThis remains task text.")

    def test_standard_type_prefixed_title_header_is_matched(self):
        title = "Review the notes"
        job = make_job(title=title,
                       instruction="[question] " + title
                       + "\nCheck the existing session summary."
                       + "\n\nEnvelope id=test; rules and evidence metadata follow."
                       + "\nFooter metadata not sent to the harness.")
        agent, _opener = self.make_agent(job)
        fake_run = FakeRun()
        with mock.patch.object(m.subprocess, "run", fake_run):
            result = agent.run_opencode(job)
        self.assertEqual(result["status"], "done")
        self.assertEqual(fake_run.calls[0]["argv"][-1],
                         "[question] " + title + "\nCheck the existing session summary.")

    def test_silent_proof_requires_read_only_no_network_scope(self):
        job = make_silent_proof_job(allow_network=True)
        agent, opener = self.make_agent(job)
        fake_run = FakeRun()
        with mock.patch.object(m.subprocess, "run", fake_run):
            envelope = agent.once()
        self.assertEqual(fake_run.calls, [])
        self.assertEqual(envelope["status"], "input_required")
        self.assertIn("exact authorized f630 task", envelope["exact_error"])
        self.assertEqual(opener.find("/result")[0]["body"]["status"], "input_required")

    def test_exact_silent_proof_returns_hostname_and_utc_without_harness(self):
        agent, opener = self.make_agent(make_silent_proof_job())
        fake_run = FakeRun()
        with mock.patch.object(m.socket, "gethostname", return_value="proof-host"):
            with mock.patch.object(m.subprocess, "run", fake_run):
                envelope = agent.once()
        self.assertEqual(fake_run.calls, [])
        self.assertEqual(envelope["status"], "done")
        self.assertTrue(envelope["final_text"].startswith(
            "SILENT-TEST-PONG hostname=proof-host UTC="))
        self.assertTrue(envelope["final_text"].endswith("Z"))
        self.assertEqual(opener.find("/result")[0]["body"]["status"], "done")

    def test_silent_proof_rejects_changed_identity_task_or_scope(self):
        mutations = (
            {"job_id": "another-existing-job"},
            {"title": m.SILENT_PROOF_TITLE + " Extra instruction."},
            {"assignee_id": "muse:vm:opencode"},
            {"folder": "other"},
            {"allow_write": True},
            {"allow_network": True},
            {"approval_required": True},
            {"instruction": "[task] " + m.SILENT_PROOF_TITLE + "\nExtra instruction."},
        )
        for override in mutations:
            with self.subTest(override=override):
                job = make_silent_proof_job(**override)
                agent, _opener = self.make_agent(job)
                fake_run = FakeRun()
                with mock.patch.object(m.subprocess, "run", fake_run):
                    result = agent.run_opencode(job)
                self.assertEqual(result["status"], "input_required")
                self.assertEqual(fake_run.calls, [])

    def test_mismatched_title_first_line_blocks_execution(self):
        job = make_job(instruction="Review the notes\nEnvelope metadata",
                       title="Different title")
        agent, opener = self.make_agent(job)
        fake_run = FakeRun()
        with mock.patch.object(m.subprocess, "run", fake_run):
            envelope = agent.once()
        self.assertEqual(fake_run.calls, [])
        self.assertEqual(envelope["status"], "input_required")
        self.assertIn("does not match the first instruction line", envelope["exact_error"])
        self.assertEqual(opener.find("/result")[0]["body"]["status"], "input_required")

    # -- result + event --------------------------------------------------------
    def test_result_author_stamped_and_event_marker(self):
        title = "Review the notes"
        agent, opener = self.make_agent(make_job(
            instruction=(title + "\n\nEnvelope id=test; rules and evidence metadata follow."
                         + "\nMUSEVM-DAEMON-OK")))
        token = agent.ensure_token()
        fake_run = FakeRun(results=[("hello from opencode", "", 0)])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MUSE_VM_MODEL", None)
            with mock.patch.object(m.subprocess, "run", fake_run):
                envelope = agent.once()
        self.assertEqual(envelope["author_id"], "muse:vm:opencode")
        self.assertEqual(envelope["status"], "done")
        self.assertIsNone(envelope["exact_error"])
        self.assertEqual(envelope["files_changed"], [])
        self.assertEqual(envelope["tests_run"], [])
        self.assertIn("next_step", envelope)

        result_calls = opener.find("/result")
        self.assertEqual(len(result_calls), 1)
        self.assertEqual(result_calls[0]["auth"], f"Bearer {token}")
        sent = result_calls[0]["body"]
        self.assertEqual(sent["job_id"], "20261214-120000-test01")
        self.assertEqual(sent["author_id"], "muse:vm:opencode")
        self.assertEqual(sent["status"], "done")
        self.assertEqual(sent["final_text"], "hello from opencode")

        events = opener.find("/relay/events")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["auth"], f"Bearer {token}")
        self.assertEqual(events[0]["body"]["kind"], "output")
        self.assertEqual(events[0]["body"]["author_id"], "muse:vm:opencode")
        self.assertNotIn("MUSEVM-DAEMON-OK", events[0]["body"]["body"])
        self.assertIn("hello from opencode", events[0]["body"]["body"])
        self.assertLessEqual(len(events[0]["body"]["body"]), 8000)

        claim = opener.find("/relay/daemon/claim")[0]
        self.assertEqual(claim["auth"], f"Bearer {token}")

    def test_failed_result_envelope(self):
        agent, opener = self.make_agent(make_job())
        fake_run = FakeRun(results=[("", "boom went wrong", 3)])
        with mock.patch.object(m.subprocess, "run", fake_run):
            envelope = agent.once()
        self.assertEqual(envelope["status"], "failed")
        self.assertIn("boom", envelope["exact_error"])
        sent = opener.find("/result")[0]["body"]
        self.assertEqual(sent["author_id"], "muse:vm:opencode")
        self.assertEqual(sent["status"], "failed")

    def test_payload_caps(self):
        title = "Review the notes"
        job = make_job(instruction=(title + "\n" + ("x" * 5000)
                       + "\n\nEnvelope id=test; rules and evidence metadata follow."
                       + "\nMUSEVM-DAEMON-OK"))
        agent, opener = self.make_agent(job)
        fake_run = FakeRun(results=[("a" * 20000, "", 0)])
        with mock.patch.object(m.subprocess, "run", fake_run):
            envelope = agent.once()
        argv = fake_run.calls[0]["argv"]
        self.assertEqual(len(argv[-1]), 4000)
        self.assertTrue(argv[-1].startswith(title + "\n"))
        self.assertEqual(len(envelope["final_text"]), 12000)
        event_body = opener.find("/relay/events")[0]["body"]["body"]
        self.assertLessEqual(len(event_body), 8000)
        self.assertNotIn("MUSEVM-DAEMON-OK", event_body)

    # -- helpers ---------------------------------------------------------------
    def test_extract_marker_and_backoff(self):
        self.assertEqual(m.extract_marker("do it MUSEVM-DAEMON-OK"),
                         "MUSEVM-DAEMON-OK")
        self.assertEqual(m.extract_marker("Marker: FOO-BAR-1 done"),
                         "FOO-BAR-1")
        self.assertIsNone(m.extract_marker("plain words only"))
        self.assertEqual([m.backoff_seconds(n) for n in range(1, 8)],
                         [10, 20, 40, 80, 160, 300, 300])
        self.assertTrue(m.is_rate_limit_error("429 Too Many Requests"))
        self.assertFalse(m.is_rate_limit_error("syntax error"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
