import json, os, sys, tempfile, time, unittest, unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm


class FakeRelay:
    def __init__(self):
        self.calls = []
        self.jobs_by_state = {}
        self.events = []

    def list_jobs(self, state=None, limit=50):
        return list(self.jobs_by_state.get(state, []))

    def list_events(self, since=None, limit=100):
        return list(self.events[-limit:]) if limit else list(self.events)

    def ack_admitted(self, j, a): self.calls.append(("admitted", j, a))
    def post_result(self, j, env): self.calls.append(("result", j, env))
    def release(self, j, e): self.calls.append(("release", j, str(e)))
    def heartbeat(self, payload=None): self.calls.append(("heartbeat", payload))
    def claim_next(self, w=25): return None


class FakeOpenCode:
    def __init__(self, fail_admit=False):
        self.sessions = {}
        self.admits = []
        self.admit_kwargs = []
        self.fail_admit = fail_admit
        self.n = 0

    def create_session(self, title, folder):
        self.n += 1
        sid = f"ses_fake{self.n}"
        self.sessions[sid] = {"folder": folder, "title": title, "msgs": []}
        return sid

    def admit_synthetic(self, sid, text, adm_id, **kwargs):
        if self.fail_admit:
            raise dm.JobError("admission boom")
        self.admits.append((sid, text, adm_id))
        self.admit_kwargs.append(kwargs)
        now_ms = int(time.time() * 1000)
        # Simulate the session agent finishing with a plain final text.
        self.sessions[sid]["msgs"].append({
            "type": "assistant", "id": "msg_asst1",
            "time": {"created": now_ms + 10, "completed": now_ms + 20},
            "content": [{"type": "text", "text": "did the thing"}]})
        return {"id": adm_id, "time": {"created": now_ms}}

    def list_messages(self, sid):
        return self.sessions.get(sid, {}).get("msgs", [])


def with_session_models(oc, models):
    """Attach session_info: models maps sid -> {providerID, modelID} or None."""
    def info(sid):
        out = {"time": {"idle": int(time.time() * 1000) + 60000}}
        m = models.get(sid)
        if m:
            out["model"] = {"providerID": m["providerID"], "id": m["modelID"]}
        return out
    oc.session_info = info
    return oc


def make_daemon(tmp, oc=None, current=None):
    cfg = {"root": tmp, "state_dir": os.path.join(tmp, ".state"),
           "result_poll_seconds": 0.05, "result_settle_seconds": 0.1}
    if current:
        cfg["current_session_id"] = current
    os.makedirs(cfg["state_dir"], exist_ok=True)
    return dm.Daemon(cfg, FakeRelay(), oc or FakeOpenCode())


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_relative_subfolder(self):
        os.makedirs(os.path.join(self.tmp, "sub"))
        self.assertEqual(dm.resolve_folder(self.tmp, "sub"),
                         str(dm.Path(self.tmp).resolve() / "sub"))

    def test_absolute_rejected(self):
        for bad in [r"C:\Windows", "/etc", r"\\server\share"]:
            with self.assertRaises(dm.JobError):
                dm.resolve_folder(self.tmp, bad)

    def test_traversal_rejected(self):
        with self.assertRaises(dm.JobError):
            dm.resolve_folder(self.tmp, "../outside")
        with self.assertRaises(dm.JobError):
            dm.resolve_folder(self.tmp, "a/../../b")

    def test_create_folder_only_when_asked(self):
        with self.assertRaises(dm.JobError):
            dm.resolve_folder(self.tmp, "newdir")
        p = dm.resolve_folder(self.tmp, "newdir", create=True)
        self.assertTrue(os.path.isdir(p))


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "proj"))

    def test_new_mode_creates_session_and_admits_queue(self):
        d = make_daemon(self.tmp)
        env = d.process_one({"job_id": "j1", "conversation_id": "c1",
                             "session_mode": "new", "folder": "proj",
                             "instruction": "do x", "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        sid, text, adm = d.oc.admits[0]
        self.assertEqual(d.oc.sessions[sid]["folder"],
                         str(dm.Path(self.tmp).resolve() / "proj"))
        self.assertEqual(adm, dm.deterministic_admission_id("j1", "c1", sid))
        kinds = [c[0] for c in d.relay.calls if c[0] != "heartbeat"]
        self.assertEqual(kinds, ["admitted", "result"])  # ack-last; claim happened in claim_next
        self.assertEqual(env["author_id"], "local:opencode:c1")
        self.assertEqual(env["session_id"], sid)

    def test_deterministic_id_stable(self):
        a = dm.deterministic_admission_id("j", "c", "ses_x")
        self.assertEqual(a, dm.deterministic_admission_id("j", "c", "ses_x"))
        self.assertTrue(a.startswith("msg_"))

    def test_reuse_folder_mismatch_releases(self):
        d = make_daemon(self.tmp)
        d.process_one({"job_id": "j1", "conversation_id": "c1", "session_mode": "new",
                       "folder": "proj", "timeout_s": 5})
        d.relay.calls.clear()
        os.makedirs(os.path.join(self.tmp, "other"))
        r = d.process_one({"job_id": "j2", "conversation_id": "c1", "session_mode": "reuse",
                           "folder": "other", "timeout_s": 5})
        self.assertEqual(r["status"], "released")
        self.assertIn("release", [c[0] for c in d.relay.calls])

    def test_current_mode_uses_registered_session(self):
        oc = FakeOpenCode()
        sid = oc.create_session("cur", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "j3", "session_mode": "current",
                             "folder": "proj", "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        self.assertEqual(d.oc.admits[0][0], sid)

    def test_admission_failure_releases(self):
        d = make_daemon(self.tmp, oc=FakeOpenCode(fail_admit=True))
        r = d.process_one({"job_id": "j4", "conversation_id": "c4",
                           "session_mode": "new", "folder": "proj"})
        self.assertEqual(r["status"], "released")
        self.assertIn("admission boom", r["exact_error"])

    def test_reuse_unknown_identifier_releases_exact_error(self):
        d = make_daemon(self.tmp)
        r = d.process_one({"job_id": "j9", "conversation_id": "nope",
                           "session_mode": "reuse", "folder": "proj"})
        self.assertEqual(r["status"], "released")
        self.assertIn("unknown conversation_id: nope", r["exact_error"])

    def test_new_without_identifier_mints_and_registers(self):
        d = make_daemon(self.tmp)
        env = d.process_one({"job_id": "j10", "session_mode": "new",
                             "folder": "proj", "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        cid = env["conversation_id"]
        self.assertTrue(cid)
        entry = d.conversations.get(cid)
        self.assertEqual(entry["folder_rel"], "proj")
        self.assertEqual(entry["title"], f"relay:{cid}")

    def test_heartbeat_payload_registers_general(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        oc.session_active = lambda: {sid: {"type": "running"}}
        d = make_daemon(self.tmp, oc=oc, current=sid)
        d.conversations.put("c1", "ses_x", "proj")
        p = d.heartbeat_payload()
        self.assertEqual(p["general_session_id"], sid)
        self.assertTrue(p["busy"])
        self.assertTrue(p["opencode_running"])
        self.assertEqual([k["conversation_id"] for k in p["known_conversations"]], ["c1"])
        self.assertEqual(p["known_conversations"][0]["folder"], "proj")

    def test_routing_notice_to_general_only(self):
        oc = FakeOpenCode()
        general = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=general)
        env = d.process_one({"job_id": "j11", "conversation_id": "c11",
                             "session_mode": "new", "folder": "proj", "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        notices = [a for a in oc.admits if a[0] == general]
        self.assertEqual(len(notices), 1)
        self.assertIn("[routing]", notices[0][1])
        self.assertIn("conversation_id=c11", notices[0][1])

    def test_heartbeat_identities_local_only_with_subagent(self):
        cfg_oc = FakeOpenCode()
        sid = cfg_oc.create_session("general", self.tmp)
        cfg_oc.session_active = lambda: {sid: {"type": "running"}}
        d = make_daemon(self.tmp, oc=cfg_oc, current=sid)
        d.cfg["subagents"] = [{"id": "b1", "display_name": "build one",
                               "parent_id": "local:opencode:general"}]
        p = d.heartbeat_payload()
        ids = p["identities"]
        self.assertTrue(all(i["agent_id"].startswith("local:") for i in ids))
        self.assertTrue(all(i["trust"] == "trusted-agent" for i in ids))
        general = [i for i in ids if i["agent_id"] == "local:opencode:general"][0]
        self.assertEqual(general["presence"], "busy")
        subs = [i for i in ids if i["kind"] == "subagent"]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["parent_id"], "local:opencode:general")
        self.assertEqual(subs[0]["color"], general["color"])  # family colour

    def test_current_mode_author_is_mapped_cid_after_persist(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "j12", "conversation_id": "conv_relay_minted",
                             "session_mode": "current", "folder": "proj", "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        self.assertEqual(env["conversation_id"], "conv_relay_minted")  # echoed for routing
        # current-mode mapping is now persisted+heartbeat-registered, so the
        # conversation authors its own result (previously: general fallback)
        self.assertEqual(env["author_id"], "local:opencode:conv_relay_minted")

    def test_current_mode_persists_mapping_for_later_reuse(self):
        # Root-cause regression: smoke job was current-mode; its cid was
        # never persisted, so reuse released unknown_conversation_id.
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "smoke", "conversation_id": "conv_smoke",
                             "session_mode": "current", "folder": ".", "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        entry = d.conversations.get("conv_smoke")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["session_id"], sid)
        # later reuse of same cid routes to general session, no release
        d.relay.calls.clear()
        env2 = d.process_one({"job_id": "reuse1", "conversation_id": "conv_smoke",
                              "session_mode": "reuse", "folder": ".", "timeout_s": 5})
        self.assertEqual(env2["status"], "done")
        self.assertEqual(env2["author_id"], "local:opencode:conv_smoke")

    def test_reuse_adopts_routing_hint_for_general_session(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "rh1", "conversation_id": "conv_hint",
                             "session_mode": "reuse", "folder": ".", "timeout_s": 5,
                             "routing": {"known_conversation": True, "session_id": sid,
                                         "registered_folder": ".",
                                         "registered_title": "General"}})
        self.assertEqual(env["status"], "done")
        self.assertEqual(d.conversations.get("conv_hint")["session_id"], sid)

    def test_reuse_hint_for_unknown_session_still_releases(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        r = d.process_one({"job_id": "rh2", "conversation_id": "conv_nope",
                           "session_mode": "reuse", "folder": ".",
                           "routing": {"session_id": "ses_someone_else"}})
        self.assertEqual(r["status"], "released")
        self.assertIn("unknown conversation_id: conv_nope", r["exact_error"])

    def test_release_backoff_sequence(self):
        delays = [dm.release_backoff_delay(n) for n in range(1, 8)]
        self.assertEqual(delays, [10, 20, 40, 80, 160, 300, 300])

    def test_long_turn_interim_text_is_not_final(self):
        # Regression: intermediate assistant messages have time.completed of
        # their own. Result must wait for turn end + settle, take LAST text.
        import time as _t
        class LongTurn(FakeOpenCode):
            def __init__(self):
                super().__init__()
                self.polls = 0
                self.sid = None
            def admit_synthetic(self, sid, text, adm_id, **kwargs):
                self.sid = sid
                self.admits.append((sid, text, adm_id))
                self.admit_kwargs.append(kwargs)
                return {"id": adm_id, "time": {"created": 1000}}
            def session_active(self):
                # Round-4 gap: session absent from active map between steps
                # even though the turn is still running tools.
                return {}
            def session_info(self, sid):
                # idle timestamp stays at the PREVIOUS turn until this turn ends
                return {"time": {"idle": 500 if self.polls < 3 else 5000}}
            def list_messages(self, sid):
                self.polls += 1
                interim = {"type": "assistant", "id": "m1",
                           "time": {"created": 2000, "completed": 2100},
                           "content": [{"type": "text", "text": "INTERIM status"}]}
                if self.polls < 3:
                    return [interim]
                final = {"type": "assistant", "id": "m2",
                         "time": {"created": 3000, "completed": 3100},
                         "content": [{"type": "text", "text": "FINAL verdict"}]}
                return [interim, final]
        oc = LongTurn()
        d = make_daemon(self.tmp, oc=oc, current="ses_general")
        d.cfg["result_poll_seconds"] = 0.05
        d.cfg["result_settle_seconds"] = 0.15
        env = d.process_one({"job_id": "long1", "conversation_id": "clong",
                             "session_mode": "new", "folder": "proj", "timeout_s": 10})
        self.assertEqual(env["status"], "done")
        self.assertEqual(env["final_text"], "FINAL verdict")
        self.assertGreaterEqual(oc.polls, 3)

    def test_resume_orphaned_admitted_captures_final(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        adm = "msg_orphanadmission123456"
        oc.sessions[sid]["msgs"] = [
            {"id": adm, "type": "synthetic", "time": {"created": 1000}},
            {"type": "assistant", "id": "m1", "time": {"created": 2000, "completed": 2100},
             "content": [{"type": "text", "text": "INTERIM"}]},
            {"type": "assistant", "id": "m2", "time": {"created": 3000, "completed": 3100},
             "content": [{"type": "text", "text": "FINAL after restart"}]},
        ]
        oc.session_active = lambda: {}
        oc.session_info = lambda s: {"time": {"idle": 5000}}
        d = make_daemon(self.tmp, oc=oc, current=sid)
        d.relay.jobs_by_state = {"admitted": [
            {"job_id": "orphan1", "conversation_id": "conv_x", "session_mode": "current",
             "folder": ".", "admission_id": adm, "timeout_s": 10}], "claimed": []}
        resumed = d.resume_orphans()
        self.assertEqual(resumed, [("orphan1", "result-posted")])
        results = [c for c in d.relay.calls if c[0] == "result"]
        self.assertEqual(results[0][2]["final_text"], "FINAL after restart")

    def test_resume_claimed_releases_and_missing_admission_releases(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        oc.session_info = lambda s: {"time": {"idle": 5000}}
        d = make_daemon(self.tmp, oc=oc, current=sid)
        d.relay.jobs_by_state = {
            "admitted": [{"job_id": "orphan2", "conversation_id": "conv_y",
                          "session_mode": "current", "folder": ".",
                          "admission_id": "msg_notinsession000000000"}],
            "claimed": [{"job_id": "orphan3", "conversation_id": "conv_z",
                         "session_mode": "current", "folder": "."}]}
        resumed = d.resume_orphans()
        self.assertIn(("orphan2", "released-notfound"), resumed)
        self.assertIn(("orphan3", "released-claimed"), resumed)
        releases = [c[2] for c in d.relay.calls if c[0] == "release"]
        self.assertTrue(any("not found" in r for r in releases))
        self.assertTrue(any("orphaned claimed" in r for r in releases))

    def test_timeout_releases_with_exact_error(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        oc.list_messages = lambda s: []
        oc.session_active = lambda: {}
        oc.session_info = lambda s: {"time": {"idle": 9999999999}}
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "slow1", "session_mode": "current",
                             "folder": ".", "timeout_s": 1})
        self.assertEqual(env["status"], "released")
        kinds = [c[0] for c in d.relay.calls]
        self.assertIn("release", kinds)
        self.assertNotIn("result", kinds)

    def test_explicit_output_event_wins_over_interim_session_text(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        # Script a long, still-running turn with interim text present; an
        # explicit event must win immediately regardless of session state.
        oc.sessions[sid]["msgs"] = [
            {"type": "assistant", "id": "m1",
             "time": {"created": 2000, "completed": 2100},
             "content": [{"type": "text", "text": "INTERIM status"}]}]
        oc.session_active = lambda: {sid: {"type": "running"}}
        oc.session_info = lambda s: {"time": {"idle": 500}}
        env_body = {"final_text": "EXPLICIT RESULT", "files_changed": ["a.py"],
                    "tests_run": [{"name": "t", "result": "pass"}],
                    "next_step": "merge it"}
        d.relay.events = [{"seq": 1, "job_id": "exp1", "kind": "output",
                           "author_id": "local:opencode:general",
                           "body": json.dumps(env_body)}]
        env = d.process_one({"job_id": "exp1", "conversation_id": "conv_exp",
                             "session_mode": "current", "folder": ".", "timeout_s": 5})
        self.assertEqual(env["final_text"], "EXPLICIT RESULT")
        self.assertEqual(env["files_changed"], ["a.py"])
        self.assertEqual(env["next_step"], "merge it")
        # current-mode persists the mapping, so the mapped conversation
        # authors the result; never a body-asserted identity.
        self.assertEqual(env["author_id"], "local:opencode:conv_exp")
        self.assertEqual(env["status"], "done")

    def test_output_event_for_other_job_is_ignored(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        d.relay.events = [{"seq": 1, "job_id": "some-other-job", "kind": "output",
                           "body": json.dumps({"final_text": "WRONG JOB"})}]
        env = d.process_one({"job_id": "mine", "conversation_id": "conv_m",
                             "session_mode": "current", "folder": ".", "timeout_s": 5})
        self.assertNotEqual(env["final_text"], "WRONG JOB")

    def test_inference_disabled_after_bounded_window(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        oc.session_active = lambda: {}
        oc.session_info = lambda s: {"time": {"idle": 9999999999}}
        oc.list_messages = lambda s: [
            {"type": "assistant", "id": "m", "time": {"created": 2000, "completed": 2100},
             "content": [{"type": "text", "text": "LATE INTERIM"}]}]
        d.cfg["result_inference_seconds"] = 0.02
        env = d.wait_for_result(
            {"job_id": "bnd", "conversation_id": "conv_b", "folder": ".",
             "timeout_s": 1},
            sid, "msg_x", 1000, conversation_id="conv_b")
        self.assertEqual(env["status"], "failed")
        self.assertIn("explicit result event", env["exact_error"])
        self.assertEqual(env["final_text"], "")

    def test_run_survives_claim_network_errors(self):
        # A reset long poll killed the daemon in production; run() retries.
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        calls = {"n": 0}

        def flaky(w=25):
            calls["n"] += 1
            if calls["n"] < 3:
                raise ConnectionResetError("connection forcibly closed")
            return {"job_id": "survive1", "conversation_id": "conv_s",
                    "session_mode": "current", "folder": ".", "timeout_s": 5}

        d.relay.claim_next = flaky
        with unittest.mock.patch("daemon.time.sleep", lambda *a: None):
            done = d.run(max_jobs=1)
        self.assertEqual(done, 1)
        self.assertGreaterEqual(calls["n"], 3)

    def test_write_job_blocked_by_foreign_claim(self):
        import claims as clm
        oc = FakeOpenCode()
        d = make_daemon(self.tmp, oc=oc)
        ok, _ = clm.ClaimStore(os.path.join(self.tmp, ".state")).acquire(
            "proj", "human@telegram")
        self.assertTrue(ok)
        env = d.process_one({"job_id": "claimed1", "session_mode": "new",
                             "conversation_id": "ccl", "folder": "proj",
                             "type": "code_change", "allow_write": True})
        self.assertEqual(env["status"], "released")
        self.assertIn("claim conflict", env["exact_error"])
        kinds = [c[0] for c in d.relay.calls]
        self.assertIn("release", kinds)
        self.assertEqual(oc.admits, [])  # never admitted under a foreign claim

    def test_pairing_body_matches_protocol(self):
        reg = dm.pairing_registration("sekret-token-32chars-minimum-xx", "123456", "mypc")
        self.assertEqual(reg, {"code": "123456",
                               "token": "sekret-token-32chars-minimum-xx",
                               "machine": "mypc"})

    def test_unsupported_type_and_write_gate_release(self):
        d = make_daemon(self.tmp)
        r = d.process_one({"job_id": "jx", "type": "shell_anything", "folder": "proj"})
        self.assertEqual(r["status"], "released")
        r = d.process_one({"job_id": "jy", "type": "code_change", "allow_write": False,
                           "folder": "proj"})
        self.assertEqual(r["status"], "released")
        self.assertIn("allow_write=false", r["exact_error"])


class DispatchModelRouteTests(unittest.TestCase):
    DISPATCH = {"model": "opencode/deepseek-v4.1-flash-free"}
    REQUESTED = {"providerID": "opencode", "modelID": "deepseek-v4.1-flash-free"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "proj"))

    def test_dispatch_model_present_matching_session_stays(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        with_session_models(oc, {sid: self.REQUESTED})
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "dm1", "conversation_id": "conv_dm1",
                             "session_mode": "current", "folder": "proj",
                             "dispatch": self.DISPATCH, "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        self.assertEqual(env["session_id"], sid)
        self.assertEqual(d.oc.admits[0][0], sid)
        self.assertEqual(oc.admit_kwargs[-1]["model"], self.REQUESTED)
        self.assertEqual(env["author_id"], "local:opencode:conv_dm1")

    def test_dispatch_model_present_model_less_session_uses_dispatch(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        with_session_models(oc, {sid: None})  # model-less session
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "dm2", "conversation_id": "conv_dm2",
                             "session_mode": "current", "folder": "proj",
                             "dispatch": self.DISPATCH, "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        self.assertEqual(env["session_id"], sid)
        self.assertEqual(len(oc.sessions), 1)  # no fresh session needed
        self.assertEqual(oc.admit_kwargs[-1]["model"], self.REQUESTED)

    def test_dispatch_model_mismatched_session_rotates_fresh(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        other = {"providerID": "opencode", "modelID": "other-free"}
        with_session_models(oc, {sid: other})
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "dm3", "conversation_id": "conv_dm3",
                             "session_mode": "current", "folder": "proj",
                             "dispatch": self.DISPATCH, "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        fresh = env["session_id"]
        self.assertNotEqual(fresh, sid)
        self.assertEqual(len(oc.sessions), 2)
        self.assertEqual(d.oc.admits[0][0], fresh)
        self.assertEqual(oc.admit_kwargs[0]["model"], self.REQUESTED)
        self.assertEqual(env["conversation_id"], "conv_dm3")
        self.assertEqual(env["author_id"], "local:opencode:conv_dm3")
        self.assertEqual(d.conversations.get("conv_dm3")["session_id"], fresh)
        # old pinned session was never touched
        self.assertEqual(oc.sessions[sid]["msgs"], [])
        # later reuse of the same conversation routes to the fresh session
        env2 = d.process_one({"job_id": "dm3b", "conversation_id": "conv_dm3",
                              "session_mode": "reuse", "folder": "proj",
                              "timeout_s": 5})
        self.assertEqual(env2["status"], "done")
        self.assertEqual(env2["session_id"], fresh)
        self.assertEqual(env2["author_id"], "local:opencode:conv_dm3")

    def test_dispatch_model_region_blocked_session_rotates_fresh(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        blocked = {"providerID": "opencode", "modelID": "muse-ember-1.1-free"}
        with_session_models(oc, {sid: blocked})
        d = make_daemon(self.tmp, oc=oc, current=sid)
        env = d.process_one({"job_id": "dm4", "conversation_id": "conv_dm4",
                             "session_mode": "current", "folder": "proj",
                             "dispatch": self.DISPATCH, "timeout_s": 5})
        self.assertEqual(env["status"], "done")
        self.assertNotEqual(env["session_id"], sid)
        self.assertEqual(oc.admit_kwargs[0]["model"], self.REQUESTED)
        self.assertEqual(d.conversations.get("conv_dm4")["session_id"], env["session_id"])

    def test_malformed_dispatch_model_ignored_keeps_session(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        blocked = {"providerID": "opencode", "modelID": "muse-ember-1.1-free"}
        with_session_models(oc, {sid: blocked})
        d = make_daemon(self.tmp, oc=oc, current=sid)
        for bad in ("not-a-provider-model", "opencode/", "/deepseek", "  /  "):
            oc.admits.clear(); oc.admit_kwargs.clear()
            env = d.process_one({"job_id": "dm5", "conversation_id": "conv_dm5",
                                 "session_mode": "current", "folder": "proj",
                                 "dispatch": {"model": bad}, "timeout_s": 5})
            self.assertEqual(env["status"], "done")
            self.assertEqual(env["session_id"], sid)
            self.assertEqual(oc.admits[0][0], sid)
            self.assertNotIn("model", oc.admit_kwargs[0])
        self.assertEqual(len(oc.sessions), 1)

    def test_no_dispatch_model_keeps_existing_session(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        blocked = {"providerID": "opencode", "modelID": "muse-ember-1.1-free"}
        with_session_models(oc, {sid: blocked})
        d = make_daemon(self.tmp, oc=oc, current=sid)
        for job in ({"job_id": "dm6", "conversation_id": "conv_dm6",
                     "session_mode": "current", "folder": "proj", "timeout_s": 5},
                    {"job_id": "dm6b", "conversation_id": "conv_dm6",
                     "session_mode": "current", "folder": "proj", "timeout_s": 5,
                     "dispatch": {}}):
            oc.admits.clear(); oc.admit_kwargs.clear()
            env = d.process_one(job)
            self.assertEqual(env["status"], "done")
            self.assertEqual(env["session_id"], sid)
            self.assertEqual(oc.admits[0][0], sid)
            self.assertNotIn("model", oc.admit_kwargs[0])
        self.assertEqual(len(oc.sessions), 1)


class ClaimLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "proj"))

    def test_cancelled_job_stops_wait_without_posting_result(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        oc.list_messages = lambda s: []
        oc.session_active = lambda: {}
        oc.session_info = lambda s: {"time": {"idle": 500}}
        d = make_daemon(self.tmp, oc=oc, current=sid)
        d.cfg["job_state_poll_seconds"] = 0.0
        d.cfg["result_poll_seconds"] = 0.01
        d.relay.get_job = lambda jid: {"state": "cancelled",
                                       "exact_error": "owner cancelled"}
        env = d.process_one({"job_id": "cx1", "conversation_id": "conv_cx",
                             "session_mode": "current", "folder": "proj",
                             "timeout_s": 60})
        self.assertEqual(env["status"], "cancelled")
        self.assertIn("owner cancelled", env["exact_error"])
        self.assertNotIn("result", [c[0] for c in d.relay.calls])

    def test_run_heartbeats_immediately_on_stale_claim_reason(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        seq = iter([
            {"job": None, "reason": "heartbeat_stale"},
            {"job": {"job_id": "stale1", "conversation_id": "conv_st",
                     "session_mode": "current", "folder": "proj", "timeout_s": 5},
             "reason": None},
        ])
        d.relay.claim_next_info = lambda w=25: next(seq)
        with unittest.mock.patch("daemon.time.sleep", lambda *a: None):
            done = d.run(max_jobs=1)
        self.assertEqual(done, 1)
        self.assertGreaterEqual(len([c for c in d.relay.calls if c[0] == "heartbeat"]), 3)

    def test_empty_claim_paces_instead_of_hot_loop(self):
        oc = FakeOpenCode()
        sid = oc.create_session("general", self.tmp)
        d = make_daemon(self.tmp, oc=oc, current=sid)
        d.cfg["claim_idle_seconds"] = 1.0
        seq = iter([
            {"job": None, "reason": "empty"},
            {"job": None, "reason": "empty"},
            {"job": {"job_id": "pace1", "conversation_id": "conv_pc",
                     "session_mode": "current", "folder": "proj", "timeout_s": 5},
             "reason": None},
        ])
        d.relay.claim_next_info = lambda w=25: next(seq)
        sleeps = []
        with unittest.mock.patch("daemon.time.sleep", lambda s: sleeps.append(s)):
            done = d.run(max_jobs=1)
        self.assertEqual(done, 1)
        self.assertGreaterEqual(len([x for x in sleeps if x > 0.5]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
