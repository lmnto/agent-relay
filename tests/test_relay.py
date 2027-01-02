#!/usr/bin/env python3
import gc
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import relay as relay_mod
from http.server import ThreadingHTTPServer

TOKEN = "daemon-token-for-tests-0123456789abcdef"


class RelayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "relay.db")
        self.relay = relay_mod.Relay(self.db)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          relay_mod.make_handler(self.relay))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.server = None
        self.relay = None
        self.thread = None
        gc.collect()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body or {}).encode() if method == "POST" else None,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def pair_and_heartbeat(self):
        code, _ = self.relay.make_pairing_code(30)
        status, out = self.call("POST", "/relay/pair",
                                {"code": code, "token": TOKEN, "machine": "test-pc"})
        self.assertEqual(status, 200, out)
        status, out = self.call("POST", "/relay/daemon/heartbeat", {
            "machine": "test-pc", "opencode_running": True,
            "general_session_id": "ses_general", "general_folder": ".",
            "busy": False,
            "known_conversations": [{
                "conversation_id": "conv_known", "session_id": "ses_known",
                "folder": "doing-projects/agent-bus", "title": "Agent bus"}],
        }, token=TOKEN)
        self.assertEqual(status, 200, out)
        return code

    def test_health_no_auth(self):
        status, out = self.call("GET", "/relay/health")
        self.assertEqual(status, 200)
        self.assertTrue(out["ok"])

    def test_create_new_conversation_generates_id(self):
        job = self.relay.create_job({"title": "t", "instruction": "do it",
                                     "folder": "doing-projects/demo",
                                     "session_mode": "new"})
        self.assertTrue(job["conversation_id"].startswith("conv_"))
        self.assertEqual(job["state"], "pending")
        self.assertEqual(job["origin"], "muse")
        self.assertTrue(job["suggested_admission_id"].startswith("adm_"))

    def test_claim_admitted_result_done(self):
        self.pair_and_heartbeat()
        job = self.relay.create_job({
            "title": "t", "instruction": "do it", "folder": "doing-projects/agent-bus",
            "conversation_id": "conv_known", "session_mode": "reuse"})
        status, out = self.call("POST", "/relay/daemon/claim",
                                {"wait_seconds": 2}, token=TOKEN)
        self.assertEqual(status, 200)
        claimed = out["job"]
        self.assertEqual(claimed["job_id"], job["job_id"])
        self.assertEqual(claimed["state"], "claimed")
        self.assertTrue(claimed["routing"]["known_conversation"])
        self.assertEqual(claimed["routing"]["session_id"], "ses_known")
        adm = claimed["suggested_admission_id"]
        status, out = self.call("POST", f"/relay/jobs/{job['job_id']}/admitted",
                                {"admission_id": adm}, token=TOKEN)
        self.assertEqual(out["state"], "admitted")
        status, out = self.call("POST", f"/relay/jobs/{job['job_id']}/result", {
            "status": "done", "final_text": "finished", "session_id": "ses_known",
            "files_changed": [], "tests_run": [{"name": "x", "result": "pass"}],
        }, token=TOKEN)
        self.assertEqual(out["state"], "done")
        self.assertEqual(out["result"]["conversation_id"], "conv_known")
        self.assertEqual(out["result"]["folder"], "doing-projects/agent-bus")
        self.assertEqual(out["result"]["session_id"], "ses_known")

    def test_release_back_to_pending(self):
        self.pair_and_heartbeat()
        job = self.relay.create_job({"title": "t", "instruction": "x",
                                     "folder": ".", "session_mode": "current"})
        _, out = self.call("POST", "/relay/daemon/claim",
                           {"wait_seconds": 2}, token=TOKEN)
        self.assertEqual(out["job"]["job_id"], job["job_id"])
        status, out = self.call("POST", f"/relay/jobs/{job['job_id']}/release",
                                {"exact_error": "unknown conversation_id"},
                                token=TOKEN)
        self.assertEqual(out["state"], "pending")
        self.assertEqual(out["attempts"], 1)
        self.assertEqual(out["exact_error"], "unknown conversation_id")

    def test_expiry_goes_dead(self):
        job = self.relay.create_job({"title": "t", "instruction": "x",
                                     "folder": ".", "expiry_days": -1})
        self.assertEqual(self.relay.get_job(job["job_id"])["state"], "dead")

    def test_folder_traversal_rejected(self):
        for bad in ("../outside", "a/../../outside", "/etc/passwd",
                    r"C:\Windows", r"..\outside"):
            with self.assertRaises(ValueError, msg=bad):
                self.relay.create_job({"title": "t", "instruction": "x",
                                       "folder": bad})
        ok = self.relay.create_job({"title": "t", "instruction": "x",
                                    "folder": r"doing-projects\agent-bus"})
        self.assertEqual(ok["folder"], "doing-projects/agent-bus")

    def test_pairing_single_use_and_wrong_token(self):
        code = self.pair_and_heartbeat()
        status, out = self.call("POST", "/relay/pair",
                                {"code": code, "token": "another-token-0123456789abcdef00",
                                 "machine": "evil"})
        self.assertEqual(status, 403)
        status, out = self.call("POST", "/relay/daemon/heartbeat", {},
                                token="wrong-token-0123456789abcdef0000")
        self.assertEqual(status, 401)

    def test_long_poll_wakes_on_new_job(self):
        self.pair_and_heartbeat()
        result = {}

        def claim():
            t0 = time.time()
            status, out = self.call("POST", "/relay/daemon/claim",
                                    {"wait_seconds": 10}, token=TOKEN)
            result["elapsed"] = time.time() - t0
            result["out"] = out

        th = threading.Thread(target=claim)
        th.start()
        time.sleep(0.6)
        job = self.relay.create_job({"title": "wake", "instruction": "x",
                                     "folder": "."})
        th.join(timeout=12)
        self.assertEqual(result["out"]["job"]["job_id"], job["job_id"])
        self.assertLess(result["elapsed"], 5)

    def test_reuse_requires_conversation_id(self):
        with self.assertRaises(ValueError):
            self.relay.create_job({"title": "t", "instruction": "x",
                                   "folder": ".", "session_mode": "reuse"})

    def test_approval_gate_blocks_claim(self):
        self.pair_and_heartbeat()
        job = self.relay.create_job({"title": "t", "instruction": "x",
                                     "folder": ".", "approval_required": True})
        _, out = self.call("POST", "/relay/daemon/claim",
                           {"wait_seconds": 1}, token=TOKEN)
        self.assertIsNone(out["job"])
        self.relay.approve_job(job["job_id"])
        _, out = self.call("POST", "/relay/daemon/claim",
                           {"wait_seconds": 2}, token=TOKEN)
        self.assertEqual(out["job"]["job_id"], job["job_id"])

    def test_identity_seeds(self):
        ids = {i["agent_id"]: i for i in self.relay.list_identities()}
        for aid in ("human:manto", "muse:cloud",
                    "local:opencode:general", "vm:perihel"):
            self.assertIn(aid, ids)
        self.assertEqual(ids["human:manto"]["symbol"], "MT")
        self.assertEqual(ids["human:manto"]["trust"], "owner")
        self.assertEqual(ids["vm:perihel"]["presence"], "offline")
        self.assertIsNone(ids["vm:perihel"]["last_seen"])
        self.assertEqual(ids["muse:cloud"]["avatar"]["seed"], "muse:cloud")
        self.assertIn("relay", ids["vm:perihel"]["capabilities"])

    def test_active_presence_without_heartbeat_is_offline(self):
        epoch = 1_800_000_000.0
        with mock.patch.object(relay_mod, "now", return_value=epoch):
            self.relay.upsert_identity({
                "agent_id": "local:presence:missing",
                "display_name": "Missing heartbeat",
                "presence": "online",
            })
            ident = self.relay.get_identity("local:presence:missing")
        self.assertEqual(ident["presence"], "offline")
        self.assertIsNone(ident["last_seen"])

    def test_active_presence_requires_a_fresh_heartbeat(self):
        epoch = 1_800_000_000.0
        states = ("online", "busy", "idle")
        with mock.patch.object(relay_mod, "now", return_value=epoch):
            for state in states:
                self.relay.upsert_identity({
                    "agent_id": f"local:presence:{state}",
                    "display_name": state,
                    "presence": state,
                }, heartbeat_at=epoch)

        boundary_time = epoch + relay_mod.HEARTBEAT_FRESH_SECONDS
        with mock.patch.object(relay_mod, "now", return_value=boundary_time):
            at_boundary = {
                ident["agent_id"]: ident["presence"]
                for ident in self.relay.list_identities()
            }
        for state in states:
            self.assertEqual(at_boundary[f"local:presence:{state}"], state)

        stale_time = boundary_time + 0.001
        with mock.patch.object(relay_mod, "now", return_value=stale_time):
            after_boundary = {
                ident["agent_id"]: ident["presence"]
                for ident in self.relay.list_identities()
            }
        for state in states:
            self.assertEqual(after_boundary[f"local:presence:{state}"], "offline")

    def test_disabled_presence_survives_stale_heartbeat(self):
        epoch = 1_800_000_000.0
        with mock.patch.object(relay_mod, "now", return_value=epoch):
            self.relay.upsert_identity({
                "agent_id": "local:presence:disabled",
                "display_name": "Disabled agent",
                "presence": "busy",
            }, heartbeat_at=epoch - relay_mod.HEARTBEAT_FRESH_SECONDS - 1)
            self.relay.upsert_identity({
                "agent_id": "local:presence:disabled",
                "presence": "disabled",
            })
            ident = self.relay.get_identity("local:presence:disabled")
        self.assertEqual(ident["presence"], "disabled")

    def test_heartbeat_upserts_local_identities_and_presence(self):
        code, _ = self.relay.make_pairing_code(30)
        self.call("POST", "/relay/pair",
                  {"code": code, "token": TOKEN, "machine": "test-pc"})
        status, out = self.call("POST", "/relay/daemon/heartbeat", {
            "machine": "test-pc", "opencode_running": True, "busy": True,
            "general_session_id": "ses_general", "general_folder": ".",
            "known_conversations": [{
                "conversation_id": "conv_known", "session_id": "ses_known",
                "folder": "doing-projects/agent-bus", "title": "Agent bus"}],
            "identities": [
                {"agent_id": "local:subagent:abc", "display_name": "Helper",
                 "kind": "subagent", "symbol": "H", "color": "#059669",
                 "parent_id": "local:opencode:conv_known",
                 "harness": "opencode", "device": "test-pc",
                 "trust": "owner", "capabilities": ["code"],
                 "presence": "busy"},
                {"agent_id": "human:manto", "display_name": "Fake",
                 "kind": "human", "trust": "owner", "presence": "online"},
            ],
        }, token=TOKEN)
        self.assertEqual(status, 200, out)
        self.assertIn("local:subagent:abc", out["identities_upserted"])
        self.assertTrue(any("human:manto" in r
                            for r in out["identities_rejected"]))
        ids = {i["agent_id"]: i for i in self.relay.list_identities()}
        self.assertEqual(ids["local:opencode:general"]["presence"], "busy")
        self.assertIsNotNone(ids["local:opencode:general"]["last_seen"])
        self.assertEqual(ids["local:opencode:conv_known"]["kind"],
                         "conversation")
        self.assertEqual(ids["local:opencode:conv_known"]["parent_id"],
                         "local:opencode:general")
        # daemon-registered local capped below owner, human seed untouched
        self.assertEqual(ids["local:subagent:abc"]["trust"], "trusted-agent")
        self.assertEqual(ids["human:manto"]["display_name"], "Man To")
        # identities endpoint requires daemon auth
        status, _ = self.call("GET", "/relay/identities")
        self.assertEqual(status, 401)
        status, out = self.call("GET", "/relay/identities", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertTrue(any(i["agent_id"] == "muse:cloud"
                            for i in out["identities"]))

    def test_unknown_author_rejected(self):
        with self.assertRaises(ValueError):
            self.relay.create_job({"title": "t", "instruction": "x",
                                   "folder": ".",
                                   "author_id": "muse:impostor"})
        job = self.relay.create_job({"title": "t", "instruction": "x",
                                     "folder": ".", "session_mode": "current"})
        self.assertEqual(job["author_id"], "muse:cloud")
        self.assertEqual(job["author"]["display_name"], "Muse")
        with self.assertRaises(ValueError):
            self.relay.result(job["job_id"], {
                "status": "done", "final_text": "x",
                "author_id": "local:opencode:ghost"})
        out = self.relay.result(job["job_id"], {
            "status": "done", "final_text": "x", "session_id": "ses_1"})
        self.assertEqual(out["result"]["author_id"],
                         "local:opencode:general")
        self.assertEqual(out["result"]["conversation_id"],
                         job["conversation_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
