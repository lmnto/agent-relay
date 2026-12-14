#!/usr/bin/env python3
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import relay as relay_mod
from http.server import ThreadingHTTPServer

TOKEN = "daemon-token-for-tests-0123456789abcdef"
MUSE_VM_TOKEN = "muse-vm-token-for-tests-0123456789abcd"
MUSE_VM_AGENT = "muse:vm:opencode"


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

    def pair_muse_vm(self):
        code, _ = self.relay.make_pairing_code(30)
        status, out = self.call("POST", "/relay/pair", {
            "code": code, "token": MUSE_VM_TOKEN, "machine": "muse-vm",
            "agent_id": MUSE_VM_AGENT})
        self.assertEqual(status, 200, out)
        self.assertEqual(out.get("agent_id"), MUSE_VM_AGENT)
        return out

    def heartbeat_muse_vm(self, extra=None):
        body = {
            "machine": "muse-vm", "opencode_running": True, "busy": False,
            "identity": {"display_name": "Muse VM OpenCode", "kind": "agent",
                         "symbol": "MV", "color": "#7c3aed",
                         "harness": "opencode", "trust": "owner",
                         "capabilities": ["code", "test"]},
        }
        if extra:
            body.update(extra)
        status, out = self.call("POST", "/relay/daemon/heartbeat", body,
                                token=MUSE_VM_TOKEN)
        self.assertEqual(status, 200, out)
        return out

    def test_health_no_auth(self):
        status, out = self.call("GET", "/relay/health")
        self.assertEqual(status, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(out["version"], 5)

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
        self.assertEqual(ids["vm:perihel"]["presence"], "online")
        self.assertEqual(ids["muse:cloud"]["avatar"]["seed"], "muse:cloud")
        self.assertIn("relay", ids["vm:perihel"]["capabilities"])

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

    # ---------- v3: projects, jobs list, events ----------
    def test_project_id_default_explicit_invalid(self):
        job = self.relay.create_job({"title": "t", "instruction": "x",
                                     "folder": "."})
        self.assertEqual(job["project_id"], "agent-bus")
        job2 = self.relay.create_job({"title": "t", "instruction": "x",
                                      "folder": ".",
                                      "project_id": "climbing-app"})
        self.assertEqual(job2["project_id"], "climbing-app")
        for bad in ("Bad Project", "../x", "-lead", "a" * 65):
            with self.assertRaises(ValueError, msg=bad):
                self.relay.create_job({"title": "t", "instruction": "x",
                                       "folder": ".", "project_id": bad})

    def test_v2_db_migrates_jobs_preserved(self):
        path = os.path.join(self.tmp.name, "v2.db")
        c = sqlite3.connect(path)
        c.executescript("""
            CREATE TABLE jobs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT UNIQUE NOT NULL, conversation_id TEXT NOT NULL,
                folder TEXT NOT NULL, create_folder INTEGER NOT NULL DEFAULT 0,
                session_mode TEXT NOT NULL, type TEXT NOT NULL,
                title TEXT NOT NULL, instruction TEXT NOT NULL,
                allow_write INTEGER NOT NULL DEFAULT 0,
                allow_network INTEGER NOT NULL DEFAULT 0,
                approval_required INTEGER NOT NULL DEFAULT 0,
                approval_status TEXT NOT NULL DEFAULT 'not_required',
                limits_json TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'muse',
                state TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                lease_expires_at REAL, admission_id TEXT, result_json TEXT,
                exact_error TEXT, created_at REAL NOT NULL,
                expires_at REAL NOT NULL, updated_at REAL NOT NULL,
                author_id TEXT NOT NULL DEFAULT 'muse:cloud');
            CREATE TABLE daemon (
                id INTEGER PRIMARY KEY CHECK (id = 1), token_hash TEXT,
                machine TEXT, opencode_running INTEGER NOT NULL DEFAULT 0,
                general_session_id TEXT, general_folder TEXT,
                busy INTEGER NOT NULL DEFAULT 0, last_heartbeat REAL,
                paired_at REAL);
            INSERT INTO daemon (id, token_hash, machine, paired_at)
            VALUES (1, 'hash-kept', 'Toto', 1700000000);
        """)
        t = time.time()
        c.execute(
            """INSERT INTO jobs (job_id, conversation_id, folder, session_mode,
               type, title, instruction, limits_json, state, created_at,
               expires_at, updated_at)
               VALUES ('old-job','conv_old','.','current','task','old','keep me',
                       '{}','done',?,?,?)""", (t, t + 86400, t))
        c.commit()
        c.close()
        migrated = relay_mod.Relay(path)
        job = migrated.get_job("old-job")
        self.assertEqual(job["project_id"], "agent-bus")
        self.assertEqual(job["instruction"], "keep me")
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["status"], "done")
        status = migrated.daemon_status()
        self.assertTrue(status["paired"])
        self.assertEqual(status["machine"], "Toto")
        self.assertEqual(migrated.list_events()["events"], [])
        self.assertEqual(migrated.list_projects()[0]["project_id"],
                         "agent-bus")

    def test_get_jobs_and_projects_daemon_auth(self):
        self.pair_and_heartbeat()
        a = self.relay.create_job({
            "title": "a", "instruction": "prompt a", "folder": ".",
            "conversation_id": "conv_known", "session_mode": "reuse"})
        b = self.relay.create_job({
            "title": "b", "instruction": "prompt b", "folder": ".",
            "project_id": "other-proj", "session_mode": "current"})
        self.relay.result(a["job_id"], {
            "status": "done", "final_text": "out a", "session_id": "ses_known",
            "author_id": "local:opencode:conv_known",
            "next_step": "review"})
        for path in ("/relay/jobs", "/relay/projects", "/relay/events"):
            status, _ = self.call("GET", path)
            self.assertEqual(status, 401, path)
            status, _ = self.call("GET", path, token="wrong-token-0123456789abcdef00")
            self.assertEqual(status, 401, path)
        status, out = self.call("GET", "/relay/jobs?limit=10", token=TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["jobs"][0]["job_id"], b["job_id"])  # recent first
        ja = [j for j in out["jobs"] if j["job_id"] == a["job_id"]][0]
        self.assertEqual(ja["project_id"], "agent-bus")
        self.assertEqual(ja["conversation_id"], "conv_known")
        self.assertEqual(ja["state"], "done")
        self.assertEqual(ja["status"], "done")
        self.assertEqual(ja["instruction"], "prompt a")
        self.assertEqual(ja["author_id"], "muse:cloud")
        self.assertEqual(ja["result"]["final_text"], "out a")
        self.assertEqual(ja["result"]["author_id"],
                         "local:opencode:conv_known")
        self.assertEqual(ja["result"]["author"]["kind"], "conversation")
        self.assertEqual(ja["result"]["project_id"], "agent-bus")
        self.assertEqual(ja["result"]["next_step"], "review")
        # filters: project, conversation, status alias
        _, out = self.call("GET", "/relay/jobs?project_id=other-proj",
                           token=TOKEN)
        self.assertEqual([j["job_id"] for j in out["jobs"]], [b["job_id"]])
        _, out = self.call(
            "GET", "/relay/jobs?conversation_id=conv_known&status=done",
            token=TOKEN)
        self.assertEqual([j["job_id"] for j in out["jobs"]], [a["job_id"]])
        status, _ = self.call("GET", "/relay/jobs?status=nope", token=TOKEN)
        self.assertEqual(status, 400)
        # projects derived counts
        self.relay.create_event(
            {"kind": "broadcast", "body": "hello project"},
            author_prefixes=("muse:",), default_author="muse:cloud")
        status, out = self.call("GET", "/relay/projects", token=TOKEN)
        self.assertEqual(status, 200)
        projs = {p["project_id"]: p for p in out["projects"]}
        self.assertEqual(projs["agent-bus"]["job_count"], 1)
        self.assertEqual(projs["agent-bus"]["done"], 1)
        self.assertEqual(projs["agent-bus"]["event_count"], 1)
        self.assertEqual(projs["agent-bus"]["conversations"], ["conv_known"])
        self.assertEqual(projs["agent-bus"]["conversation_count"], 1)
        self.assertEqual(projs["other-proj"]["job_count"], 1)
        self.assertEqual(projs["other-proj"]["pending"], 1)
        self.assertEqual(projs["other-proj"]["states"], {"pending": 1})
        self.assertIsNotNone(projs["agent-bus"]["last_activity_at"])

    def test_events_post_daemon_local_author_only(self):
        self.pair_and_heartbeat()
        status, _ = self.call("POST", "/relay/events",
                              {"kind": "broadcast", "body": "x"})
        self.assertEqual(status, 401)
        # daemon may not speak as muse or human
        for author in ("muse:cloud", "human:manto", "vm:perihel"):
            status, out = self.call("POST", "/relay/events", {
                "kind": "broadcast", "body": "spoof", "author_id": author},
                token=TOKEN)
            self.assertEqual(status, 403, (author, out))
        # unknown local author rejected
        status, _ = self.call("POST", "/relay/events", {
            "kind": "status", "body": "x",
            "author_id": "local:opencode:ghost"}, token=TOKEN)
        self.assertEqual(status, 400)
        # local ping with mention
        status, ev = self.call("POST", "/relay/events", {
            "kind": "ping", "body": "your turn",
            "author_id": "local:opencode:conv_known",
            "conversation_id": "conv_known",
            "mentions": ["muse:cloud"]}, token=TOKEN)
        self.assertEqual(status, 201, ev)
        self.assertEqual(ev["project_id"], "agent-bus")
        self.assertEqual(ev["mentions"], ["muse:cloud"])
        self.assertEqual(ev["author"]["agent_id"], "local:opencode:conv_known")
        self.assertEqual(ev["visibility"], "project")
        self.assertTrue(ev["event_id"].startswith("evt_"))
        # ping without mentions, bad kind, bad visibility, unknown mention
        for spec in ({"kind": "ping", "body": "x"},
                     {"kind": "shout", "body": "x"},
                     {"kind": "status", "body": "x", "visibility": "secret"},
                     {"kind": "ping", "body": "x",
                      "mentions": ["muse:ghost"]}):
            status, _ = self.call("POST", "/relay/events", spec, token=TOKEN)
            self.assertEqual(status, 400, spec)

    def test_events_since_seq_incremental(self):
        self.pair_and_heartbeat()
        e1 = self.relay.create_event(
            {"kind": "broadcast", "body": "one"},
            author_prefixes=("muse:",), default_author="muse:cloud")
        e2 = self.relay.create_event(
            {"kind": "status", "body": "two", "project_id": "other-proj"},
            author_prefixes=("muse:",), default_author="muse:cloud")
        status, out = self.call("GET", "/relay/events", token=TOKEN)
        self.assertEqual([e["seq"] for e in out["events"]],
                         [e1["seq"], e2["seq"]])
        self.assertEqual(out["next_since"], e2["seq"])
        status, out = self.call(
            "GET", f"/relay/events?since={e1['seq']}", token=TOKEN)
        self.assertEqual([e["body"] for e in out["events"]], ["two"])
        status, out = self.call(
            "GET", f"/relay/events?since={e2['seq']}", token=TOKEN)
        self.assertEqual(out["events"], [])
        self.assertEqual(out["next_since"], e2["seq"])
        _, out = self.call("GET", "/relay/events?project_id=other-proj",
                           token=TOKEN)
        self.assertEqual([e["body"] for e in out["events"]], ["two"])
        # job-linked event inherits project and conversation
        job = self.relay.create_job({
            "title": "t", "instruction": "x", "folder": ".",
            "project_id": "other-proj", "conversation_id": "conv_known",
            "session_mode": "reuse"})
        ev = self.relay.create_event(
            {"kind": "next_step", "body": "do next", "job_id": job["job_id"]},
            author_prefixes=("muse:",), default_author="muse:cloud")
        self.assertEqual(ev["project_id"], "other-proj")
        self.assertEqual(ev["conversation_id"], "conv_known")
        with self.assertRaises(ValueError):
            self.relay.create_event(
                {"kind": "note", "body": "x", "job_id": "missing"},
                author_prefixes=("muse:",), default_author="muse:cloud")

    def test_relayctl_create_project_and_event(self):
        relay_py = os.path.join(os.path.dirname(__file__), "..", "relay.py")

        def ctl(*args):
            r = subprocess.run(
                [sys.executable, relay_py, "--db", self.db, *args],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

        job = ctl("create", "--title", "cli", "--instruction", "via cli",
                  "--folder", ".", "--project-id", "cli-proj")
        self.assertEqual(job["project_id"], "cli-proj")
        ev = ctl("event", "create", "--kind", "ping", "--body", "ping local",
                 "--project-id", "cli-proj",
                 "--mentions", "local:opencode:general")
        self.assertEqual(ev["author_id"], "muse:cloud")
        self.assertEqual(ev["kind"], "ping")
        self.assertEqual(ev["mentions"], ["local:opencode:general"])
        ev2 = ctl("event", "create", "--kind", "broadcast",
                  "--body", "all hands")
        self.assertEqual(ev2["project_id"], "agent-bus")
        out = ctl("event", "list", "--since", str(ev["seq"]))
        self.assertEqual([e["body"] for e in out["events"]], ["all hands"])
        self.assertEqual(out["next_since"], ev2["seq"])
        projs = {p["project_id"]: p for p in ctl("projects")}
        self.assertEqual(projs["cli-proj"]["job_count"], 1)
        self.assertEqual(projs["cli-proj"]["event_count"], 1)
        # relayctl may not speak as local or human
        r = subprocess.run(
            [sys.executable, relay_py, "--db", self.db, "event", "create",
             "--kind", "broadcast", "--body", "spoof",
             "--author-id", "human:manto"],
            capture_output=True, text=True, timeout=30)
        self.assertNotEqual(r.returncode, 0)

    # ---------- v4 ----------
    def test_v4_status_and_capabilities_auth(self):
        status, _ = self.call("GET", "/relay/status")
        self.assertEqual(status, 401)
        self.pair_and_heartbeat()
        status, out = self.call("GET", "/relay/status", token=TOKEN)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["version"], 5)
        self.assertTrue(out["daemon"]["paired"])
        self.assertTrue(out["daemon"]["fresh"])
        self.assertIn("egress", out)
        self.assertEqual(out["caps"]["max_body"], 128 * 1024)
        status, out = self.call("GET", "/relay/capabilities", token=TOKEN)
        self.assertEqual(status, 200)
        cards = {c["agent_id"]: c for c in out["capabilities"]}
        self.assertIn("code", cards["local:opencode:general"]["capabilities"])
        self.assertTrue(cards["muse:cloud"]["accepts_assignment"])

    def test_v4_assignment_subtask_and_bid(self):
        self.pair_and_heartbeat()
        parent = self.relay.create_job({"title": "parent", "instruction": "x",
                                        "folder": "."})
        child = self.relay.create_job({
            "title": "child", "instruction": "y", "folder": ".",
            "parent_job_id": parent["job_id"],
            "assignee_id": "local:opencode:general"})
        self.assertEqual(child["parent_job_id"], parent["job_id"])
        self.assertEqual(child["assignee_id"], "local:opencode:general")
        with self.assertRaises(ValueError):
            self.relay.create_job({"title": "z", "instruction": "y",
                                   "folder": ".", "parent_job_id": "nope"})
        evs = self.relay.list_events(kind="assignment")["events"]
        self.assertEqual(evs[-1]["mentions"], ["local:opencode:general"])
        # job assigned to muse is not claimable by daemon, local one is next
        held = self.relay.create_job({
            "title": "held", "instruction": "m", "folder": ".",
            "assignee_id": "muse:cloud"})
        status, ev = self.call("POST", f"/relay/jobs/{held['job_id']}/bid",
                               {"body": "I can take this"}, token=TOKEN)
        self.assertEqual(status, 201, ev)
        self.assertEqual(ev["kind"], "bid")
        # claim order: parent first (oldest eligible)
        _, out = self.call("POST", "/relay/daemon/claim",
                           {"wait_seconds": 1}, token=TOKEN)
        self.assertEqual(out["job"]["job_id"], parent["job_id"])
        self.relay.result(parent["job_id"], {"status": "done",
                                             "final_text": "ok"})
        _, out = self.call("POST", "/relay/daemon/claim",
                           {"wait_seconds": 1}, token=TOKEN)
        self.assertEqual(out["job"]["job_id"], child["job_id"])
        self.assertEqual(self.relay.get_job(held["job_id"])["state"], "pending")
        kids = self.relay.list_jobs(parent_job_id=parent["job_id"])
        self.assertEqual([j["job_id"] for j in kids], [child["job_id"]])

    def test_v4_dead_letter_alert_and_reject(self):
        job = self.relay.create_job({"title": "doomed", "instruction": "x",
                                     "folder": ".", "expiry_days": -1})
        self.assertEqual(self.relay.get_job(job["job_id"])["state"], "dead")
        alerts = self.relay.list_events(kind="alert")["events"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["author_id"], "vm:perihel")
        self.assertEqual(alerts[0]["mentions"], ["muse:cloud"])
        self.relay.get_job(job["job_id"])  # sweep again, no duplicate
        self.assertEqual(len(self.relay.list_events(kind="alert")["events"]), 1)
        gated = self.relay.create_job({"title": "g", "instruction": "x",
                                       "folder": ".",
                                       "approval_required": True})
        self.assertEqual(self.relay.status()["jobs"]["approval_waiting"], 1)
        out = self.relay.reject_job(gated["job_id"])
        self.assertEqual(out["state"], "cancelled")
        self.assertEqual(out["approval_status"], "rejected")

    def test_v4_secret_scan(self):
        fake = "ghp_" + "A" * 36
        for fn in (
                lambda: self.relay.create_job(
                    {"title": "t", "instruction": "use " + fake, "folder": "."}),
                lambda: self.relay.create_event(
                    {"kind": "note", "body": "token " + fake},
                    author_prefixes=("muse:",), default_author="muse:cloud")):
            with self.assertRaises(ValueError) as cm:
                fn()
            self.assertNotIn(fake, str(cm.exception))
        job = self.relay.create_job({"title": "t", "instruction": "x",
                                     "folder": "."})
        with self.assertRaises(ValueError):
            self.relay.result(job["job_id"],
                              {"status": "done", "final_text": fake})
        # ordinary prose mentioning passwords passes
        ok = self.relay.create_event(
            {"kind": "note", "body": "password policy discussion"},
            author_prefixes=("muse:",), default_author="muse:cloud")
        self.assertEqual(ok["kind"], "note")

    def test_v4_egress_fail_closed(self):
        self.pair_and_heartbeat()
        base = self.relay.egress_status()["bytes_out_estimate"]
        self.relay.egress_budget_bytes = base + 1000
        self.relay.record_egress(750)
        self.assertEqual(self.relay.egress_status()["level"], "warn")
        status, _ = self.call("GET", "/relay/jobs", token=TOKEN)
        self.assertEqual(status, 200)
        self.relay.record_egress(200)
        self.assertEqual(self.relay.egress_status()["level"], "blocked")
        status, out = self.call("GET", "/relay/jobs", token=TOKEN)
        self.assertEqual(status, 429, out)
        # status, heartbeat and claim still work when blocked
        status, _ = self.call("GET", "/relay/status", token=TOKEN)
        self.assertEqual(status, 200)
        status, _ = self.call("POST", "/relay/daemon/heartbeat",
                              {"machine": "test-pc",
                               "opencode_running": True}, token=TOKEN)
        self.assertEqual(status, 200)
        status, out = self.call("POST", "/relay/daemon/claim",
                                {"wait_seconds": 0}, token=TOKEN)
        self.assertEqual(status, 200)

    def test_v4_backup_restore_maintenance(self):
        self.relay.create_job({"title": "keep", "instruction": "x",
                               "folder": "."})
        bk = os.path.join(self.tmp.name, "bk.db")
        out = self.relay.backup_db(bk)
        self.assertEqual(out["integrity"], "ok")
        self.assertEqual(out["jobs"], 1)
        dest = os.path.join(self.tmp.name, "restored.db")
        out = self.relay.restore_test(bk, dest)
        self.assertEqual(out["jobs"], 1)
        self.assertEqual(out["version"], 5)
        with self.assertRaises(ValueError):
            self.relay.restore_test(bk, self.db)
        out = self.relay.maintenance()
        self.assertEqual(out["integrity"], "ok")
        self.assertEqual(out["wal_bytes_after"], 0)

    def test_v4_token_rotation(self):
        self.pair_and_heartbeat()
        new = "rotated-token-for-tests-0123456789abcdef"
        status, out = self.call("POST", "/relay/daemon/rotate-token",
                                {"new_token": new})
        self.assertEqual(status, 401)
        status, out = self.call("POST", "/relay/daemon/rotate-token",
                                {"new_token": new}, token=TOKEN)
        self.assertEqual(status, 200, out)
        status, _ = self.call("GET", "/relay/status", token=TOKEN)
        self.assertEqual(status, 401)
        status, _ = self.call("GET", "/relay/status", token=new)
        self.assertEqual(status, 200)

    def test_v4_gzip_and_etag(self):
        self.pair_and_heartbeat()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/relay/identities",
            headers={"Authorization": f"Bearer {TOKEN}",
                     "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=10) as r:
            etag = r.headers.get("ETag")
            self.assertIsNotNone(etag)
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                import gzip as gz
                body = gz.decompress(body)
            self.assertIn(b"identities", body)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/relay/identities",
            headers={"Authorization": f"Bearer {TOKEN}",
                     "If-None-Match": etag})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(r.status, 304)
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 304)


    def test_v4_rate_limit_per_path(self):
        codes = [self.call("GET", "/relay/health")[0] for _ in range(305)]
        self.assertIn(429, codes)
        self.assertEqual(codes[0], 200)
        # a different path is not starved by the flooded one
        status, _ = self.call("GET", "/relay/status")
        self.assertEqual(status, 401)

    # ---------- v5: multi-daemon tokens ----------
    def test_v5_second_daemon_pairing_does_not_break_local_token(self):
        self.pair_and_heartbeat()
        self.pair_muse_vm()
        # both tokens resolve to their own daemon agent
        self.assertEqual(self.relay.check_daemon_token(TOKEN),
                         "local:opencode:general")
        self.assertEqual(self.relay.check_daemon_token(MUSE_VM_TOKEN),
                         MUSE_VM_AGENT)
        self.assertIsNone(
            self.relay.check_daemon_token("wrong-token-0123456789abcdef00"))
        # legacy daemon row still describes the local daemon
        status = self.relay.daemon_status()
        self.assertEqual(status["machine"], "test-pc")
        daemons = {d["agent_id"]: d for d in status["daemons"]}
        self.assertIn("local:opencode:general", daemons)
        self.assertIn(MUSE_VM_AGENT, daemons)
        self.assertEqual(daemons[MUSE_VM_AGENT]["machine"], "muse-vm")
        # local token still authenticates over HTTP
        code, _ = self.relay.make_pairing_code(30)
        status, out = self.call("POST", "/relay/daemon/heartbeat", {
            "machine": "test-pc", "opencode_running": True, "busy": False,
            "general_session_id": "ses_general", "general_folder": ".",
            "known_conversations": []}, token=TOKEN)
        self.assertEqual(status, 200, out)
        status, out = self.call("GET", "/relay/status", token=TOKEN)
        self.assertEqual(status, 200)
        # forbidden pairing identities are rejected, code unconsumed check
        # is not required here: every attempt gets a fresh code
        for bad in ("human:manto", "muse:cloud", "muse:other", "bogus:x"):
            code, _ = self.relay.make_pairing_code(30)
            status, out = self.call("POST", "/relay/pair", {
                "code": code, "token": "another-token-0123456789abcdef00",
                "machine": "evil", "agent_id": bad})
            self.assertEqual(status, 400, (bad, out))

    def test_v5_muse_vm_heartbeat_registers_and_rejects_out_of_namespace(self):
        self.pair_and_heartbeat()
        # local daemon busy, so a stray local upsert from muse would show
        status, out = self.call("POST", "/relay/daemon/heartbeat", {
            "machine": "test-pc", "opencode_running": True, "busy": True,
            "general_session_id": "ses_general", "general_folder": ".",
            "known_conversations": [{
                "conversation_id": "conv_known", "session_id": "ses_known",
                "folder": "doing-projects/agent-bus", "title": "Agent bus"}]},
            token=TOKEN)
        self.assertEqual(status, 200, out)
        self.pair_muse_vm()
        out = self.heartbeat_muse_vm({
            "known_conversations": [{
                "conversation_id": "conv_vm", "session_id": "ses_vm",
                "folder": ".", "title": "VM conv"}],
            "identities": [
                {"agent_id": "muse:vm:subagent:abc", "display_name": "Helper",
                 "kind": "subagent", "trust": "owner", "presence": "idle",
                 "capabilities": ["code"]},
                {"agent_id": "human:manto", "display_name": "Fake",
                 "kind": "human", "trust": "owner", "presence": "online"},
                {"agent_id": "local:opencode:general",
                 "display_name": "Fake local", "kind": "agent",
                 "trust": "owner", "presence": "online"},
                {"agent_id": "muse:cloud", "display_name": "Fake Muse",
                 "kind": "agent", "trust": "owner", "presence": "online"},
            ]})
        self.assertEqual(out["daemon_agent"], MUSE_VM_AGENT)
        self.assertIn(MUSE_VM_AGENT, out["identities_upserted"])
        self.assertIn("muse:vm:subagent:abc", out["identities_upserted"])
        for aid in ("human:manto", "local:opencode:general", "muse:cloud"):
            self.assertTrue(any(aid in r for r in out["identities_rejected"]),
                            (aid, out["identities_rejected"]))
        ids = {i["agent_id"]: i for i in self.relay.list_identities()}
        self.assertEqual(ids[MUSE_VM_AGENT]["display_name"], "Muse VM OpenCode")
        self.assertEqual(ids[MUSE_VM_AGENT]["presence"], "idle")
        self.assertIsNotNone(ids[MUSE_VM_AGENT]["last_seen"])
        self.assertEqual(ids[MUSE_VM_AGENT]["trust"], "trusted-agent")
        self.assertEqual(ids["muse:vm:subagent:abc"]["trust"], "trusted-agent")
        self.assertEqual(ids["human:manto"]["display_name"], "Man To")
        # local identity, legacy daemon row and local routing untouched
        self.assertEqual(ids["local:opencode:general"]["presence"], "busy")
        status = self.relay.daemon_status()
        self.assertEqual(status["machine"], "test-pc")
        conv_ids = [c["conversation_id"] for c in status["known_conversations"]]
        self.assertNotIn("conv_vm", conv_ids)
        self.assertNotIn("local:opencode:conv_vm", ids)
        # daemon_tokens heartbeat recorded for the muse daemon only
        with sqlite3.connect(self.db) as c:
            row = c.execute(
                "SELECT machine, last_heartbeat FROM daemon_tokens "
                "WHERE agent_id=?", (MUSE_VM_AGENT,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNotNone(row[1])

    def test_v5_muse_vm_claims_only_its_assigned_job(self):
        self.pair_and_heartbeat()
        self.pair_muse_vm()
        self.heartbeat_muse_vm()
        unassigned = self.relay.create_job(
            {"title": "unassigned", "instruction": "x", "folder": "."})
        local_job = self.relay.create_job({
            "title": "local job", "instruction": "x", "folder": ".",
            "assignee_id": "local:opencode:general"})
        muse_job = self.relay.create_job({
            "title": "muse job", "instruction": "x", "folder": ".",
            "assignee_id": MUSE_VM_AGENT})
        status, out = self.call("POST", "/relay/daemon/claim",
                                {"wait_seconds": 2}, token=MUSE_VM_TOKEN)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["job"]["job_id"], muse_job["job_id"])
        status, out = self.call("POST", "/relay/daemon/claim",
                                {"wait_seconds": 1}, token=MUSE_VM_TOKEN)
        self.assertIsNone(out["job"])
        self.assertEqual(self.relay.get_job(unassigned["job_id"])["state"],
                         "pending")
        self.assertEqual(self.relay.get_job(local_job["job_id"])["state"],
                         "pending")
        # local daemon then claims the oldest unassigned job
        status, out = self.call("POST", "/relay/daemon/claim",
                                {"wait_seconds": 2}, token=TOKEN)
        self.assertEqual(out["job"]["job_id"], unassigned["job_id"])

    def test_v5_local_still_claims_unassigned_not_muse_assigned(self):
        self.pair_and_heartbeat()
        self.pair_muse_vm()
        self.heartbeat_muse_vm()
        muse_job = self.relay.create_job({
            "title": "muse only", "instruction": "x", "folder": ".",
            "assignee_id": MUSE_VM_AGENT})
        unassigned = self.relay.create_job(
            {"title": "anyone", "instruction": "x", "folder": "."})
        status, out = self.call("POST", "/relay/daemon/claim",
                                {"wait_seconds": 2}, token=TOKEN)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["job"]["job_id"], unassigned["job_id"])
        self.assertEqual(self.relay.get_job(muse_job["job_id"])["state"],
                         "pending")

    def test_v5_muse_vm_result_and_event_namespace(self):
        self.pair_and_heartbeat()
        self.pair_muse_vm()
        self.heartbeat_muse_vm()
        job = self.relay.create_job({
            "title": "muse job", "instruction": "x", "folder": ".",
            "assignee_id": MUSE_VM_AGENT})
        _, out = self.call("POST", "/relay/daemon/claim",
                           {"wait_seconds": 2}, token=MUSE_VM_TOKEN)
        self.assertEqual(out["job"]["job_id"], job["job_id"])
        # result as a local identity is a namespace spoof from this daemon
        status, out = self.call(
            "POST", f"/relay/jobs/{job['job_id']}/result", {
                "status": "done", "final_text": "spoof",
                "author_id": "local:opencode:general"}, token=MUSE_VM_TOKEN)
        self.assertEqual(status, 403, out)
        self.assertEqual(self.relay.get_job(job["job_id"])["state"], "claimed")
        # events as local/human/cloud identities are likewise rejected
        for author in ("local:opencode:general", "human:manto", "muse:cloud"):
            status, out = self.call("POST", "/relay/events", {
                "kind": "broadcast", "body": "spoof", "author_id": author},
                token=MUSE_VM_TOKEN)
            self.assertEqual(status, 403, (author, out))
        status, ev = self.call("POST", "/relay/events", {
            "kind": "broadcast", "body": "hello from vm"}, token=MUSE_VM_TOKEN)
        self.assertEqual(status, 201, ev)
        self.assertEqual(ev["author_id"], MUSE_VM_AGENT)
        # result with no author defaults to the daemon itself
        status, out = self.call(
            "POST", f"/relay/jobs/{job['job_id']}/result", {
                "status": "done", "final_text": "done on vm",
                "session_id": "ses_vm"}, token=MUSE_VM_TOKEN)
        self.assertEqual(status, 200, out)
        self.assertEqual(out["state"], "done")
        self.assertEqual(out["result"]["author_id"], MUSE_VM_AGENT)

    def test_v5_legacy_token_seeded_into_daemon_tokens(self):
        path = os.path.join(self.tmp.name, "legacy.db")
        c = sqlite3.connect(path)
        c.executescript("""
            CREATE TABLE daemon (
                id INTEGER PRIMARY KEY CHECK (id = 1), token_hash TEXT,
                machine TEXT, opencode_running INTEGER NOT NULL DEFAULT 0,
                general_session_id TEXT, general_folder TEXT,
                busy INTEGER NOT NULL DEFAULT 0, last_heartbeat REAL,
                paired_at REAL);
        """)
        c.execute(
            "INSERT INTO daemon (id, token_hash, machine, paired_at) "
            "VALUES (1, ?, 'old-pc', 1700000000)", (relay_mod.sha(TOKEN),))
        c.commit()
        c.close()
        migrated = relay_mod.Relay(path)
        self.assertEqual(migrated.check_daemon_token(TOKEN),
                         "local:opencode:general")
        with sqlite3.connect(path) as c:
            row = c.execute(
                "SELECT token_hash, machine FROM daemon_tokens "
                "WHERE agent_id='local:opencode:general'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], relay_mod.sha(TOKEN))
        self.assertEqual(row[1], "old-pc")

if __name__ == "__main__":
    unittest.main(verbosity=2)
