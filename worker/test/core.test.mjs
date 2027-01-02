import { test } from "node:test";
import assert from "node:assert/strict";
import { Mailbox, CAPS } from "../src/core.js";

let t = Date.parse("2026-12-15T09:00:00Z");
const box = () => new Mailbox(undefined, () => t);
const paired = (b, agent = "local:opencode:general") => {
  b.makePairingCode("codehash", agent);
  b.pair("codehash", "tokenhash", "Toto");
  b.heartbeat(agent, { machine: "Toto", general_session_id: "ses_1",
    known_conversations: [{ conversation_id: "conv_1", session_id: "ses_1", folder: ".", title: "general" }] });
  return agent;
};

test("pair once, auth, rotate", () => {
  const b = box(); paired(b);
  assert.equal(b.authDaemon("tokenhash"), "local:opencode:general");
  assert.throws(() => b.pair("codehash", "x", "Toto"), /invalid/);
  assert.throws(() => b.authDaemon("wrong"), /bad daemon/);
  b.rotateToken("local:opencode:general", "newhash");
  assert.throws(() => b.authDaemon("tokenhash"));
  assert.equal(b.authDaemon("newhash"), "local:opencode:general");
});

test("job lifecycle claim admit result, dedupe", () => {
  const b = box(); const a = paired(b);
  const j = b.createJob({ job_id: "j1", title: "t", instruction: "do", folder: ".", conversation_id: "conv_1" });
  assert.equal(b.createJob({ job_id: "j1", title: "t", instruction: "do", folder: "." }).job_id, "j1");
  const claimed = b.claim(a);
  assert.equal(claimed.job.job_id, "j1");
  assert.equal(claimed.job.routing.known_conversation, true);
  assert.equal(claimed.job.suggested_admission_id, "adm_j1");
  assert.equal(b.claim(a).job, null);
  b.admitted(a, "j1", "adm_j1");
  assert.equal(b.admitted(a, "j1", "adm_j1").idempotent, true);
  b.result(a, "j1", { status: "done", session_id: "ses_1", final_text: "ok" });
  assert.equal(b.getJob("j1").state, "done");
  assert.equal(b.result(a, "j1", { status: "done", final_text: "again" }).idempotent, true);
});

test("heartbeat stale blocks claim, heartbeat extends lease", () => {
  const b = box(); const a = paired(b);
  b.createJob({ job_id: "j1", instruction: "x", folder: "." });
  t += 100_000;
  assert.equal(b.claim(a).reason, "heartbeat_stale");
  b.heartbeat(a, {});
  assert.equal(b.claim(a).job.job_id, "j1");
  t += 100_000; b.heartbeat(a, {}); // extends lease
  t += 100_000; assert.equal(b.getJob("j1").state, "claimed");
  t += 200_000; // lease lapses, back to pending, attempts+1
  const j = b.getJob("j1"); assert.equal(j.state, "pending"); assert.equal(j.attempts, 1);
});

test("release to dead letter with alert event", () => {
  const b = box(); const a = paired(b);
  b.createJob({ job_id: "j1", instruction: "x", folder: ".", max_attempts: 2 });
  b.claim(a); b.release(a, "j1", "unknown conversation_id: conv_x");
  b.heartbeat(a, {}); b.claim(a); b.release(a, "j1", "unknown conversation_id: conv_x");
  assert.equal(b.getJob("j1").state, "dead");
  assert.equal(b.listEvents({ kind: "alert" }).count, 1);
});

test("approval gate and assignee routing", () => {
  const b = box(); const a = paired(b);
  b.createJob({ job_id: "gated", instruction: "x", folder: ".", approval_required: true });
  b.createJob({ job_id: "forvm", instruction: "x", folder: ".", assignee_id: "muse:vm:opencode" });
  assert.equal(b.claim(a).job, null);
  b.approve("gated");
  assert.equal(b.claim(a).job.job_id, "gated");
});

test("events: author stamping, ping rules, dedupe, cursor", () => {
  const b = box(); const a = paired(b);
  assert.throws(() => b.createEvent(a, { kind: "ping", body: "hi", author_id: "muse:cloud", mentions: ["muse:cloud"] }), /namespace/);
  assert.throws(() => b.createEvent(a, { kind: "ping", body: "hi" }), /mentions/);
  const e1 = b.createEvent(a, { kind: "ping", body: "hi", mentions: ["muse:cloud"], client_event_id: "c1" });
  const e2 = b.createEvent(a, { kind: "ping", body: "hi", mentions: ["muse:cloud"], client_event_id: "c1" });
  assert.equal(e1.seq, e2.seq);
  const page = b.listEvents({ since: 0 });
  assert.equal(page.next_since, e1.seq);
  assert.equal(b.listEvents({ since: page.next_since }).count, 0);
});

test("guards: folder, secret, caps, quota", () => {
  const b = box(); paired(b);
  assert.throws(() => b.createJob({ instruction: "x", folder: "../etc" }), /folder/);
  assert.throws(() => b.createJob({ instruction: "x", folder: "C:\\win" }), /relative/);
  assert.throws(() => b.createJob({ instruction: "token ghp_" + "a".repeat(30), folder: "." }), /secret/);
  assert.throws(() => b.createJob({ instruction: "x".repeat(CAPS.instructionChars + 1), folder: "." }), /too large/);
  b.s.usage[new Date(t).toISOString().slice(0, 10)] = { requests: CAPS.dailyRequests, bytes_out: 0 };
  assert.throws(() => b.tick(), /self cap/);
});

test("heartbeat identity namespace cap", () => {
  const b = box(); const a = paired(b);
  const r = b.heartbeat(a, { identities: [
    { agent_id: "human:manto", trust: "owner" },
    { agent_id: "local:opencode:sub1", trust: "owner" }] });
  assert.ok(r.identities_rejected.includes("human:manto"));
  assert.equal(b.s.identities["local:opencode:sub1"].trust, "trusted-agent");
});

test("import once, token hashes migrate, no re-pair", () => {
  const b = box();
  const r = b.importState({ jobs: [{ job_id: "old1", seq: 9, state: "done", project_id: "agent-bus" }],
    events: [{ seq: 10, event_id: "e1", project_id: "agent-bus", author_id: "muse:cloud", kind: "note", body: "x", mentions: [] }],
    daemon_token_hashes: { "local:opencode:general": "oldhash" } });
  assert.equal(r.jobs, 1);
  assert.equal(b.authDaemon("oldhash"), "local:opencode:general");
  assert.throws(() => b.importState({}), /not empty/);
});

test("admin pair by token hash, token never travels", () => {
  const b = box();
  const hash = "a".repeat(64);
  assert.equal(b.pairHash("local:opencode:general", hash, "Toto").paired, true);
  assert.equal(b.authDaemon(hash), "local:opencode:general");
  assert.throws(() => b.pairHash("human:manto", hash), /not allowed/);
  assert.throws(() => b.pairHash("local:opencode:general", "short"), /sha256/);
});

test("orchestrator reads inside, coder reads own and unassigned only", () => {
  const b = box();
  const coder = paired(b);
  b.pairHash("muse:vm:cue-whatsapp", "b".repeat(64), "cue", "orchestrator");
  b.heartbeat("muse:vm:cue-whatsapp", { machine: "cue" });
  b.createJob({ job_id: "mine", instruction: "x", folder: ".", assignee_id: coder });
  b.createJob({ job_id: "theirs", instruction: "y", folder: ".", assignee_id: "muse:vm:opencode" });
  b.createJob({ job_id: "pool", instruction: "z", folder: "." });
  assert.deepEqual(b.listJobs({}, coder).jobs.map(j => j.job_id).sort(), ["mine", "pool"]);
  assert.equal(b.listJobs({}, "muse:vm:cue-whatsapp").count, 3);
  assert.throws(() => b.getJob("theirs", coder), /outside viewer scope/);
  assert.equal(b.getJob("theirs", "muse:vm:cue-whatsapp").job_id, "theirs");
  assert.equal(b.status(coder).role, "coder");
  assert.deepEqual(Object.keys(b.status(coder).daemons), [coder]);
  assert.equal(b.status("muse:vm:cue-whatsapp").role, "orchestrator");
  assert.throws(() => b.pairHash("muse:vm:x", "c".repeat(64), "x", "admin"), /role/);
});

test("ping job type allowed for priority ping", () => {
  const b = box(); paired(b);
  assert.equal(b.createJob({ job_id: "p1", type: "ping", instruction: "ping", folder: "." }).type, "ping");
});

test("dispatch block persists, assign guard rejects claimed jobs", () => {
  const b = box(); const a = paired(b);
  const job = b.createJob({ job_id: "dispatch1", instruction: "x", folder: ".",
    assignee_id: a,
    dispatch: { harness: "opencode", model: "provider/model", agent: "build",
      fallback_chain: ["muse:vm:opencode"], claim_timeout_seconds: 20 } });
  assert.deepEqual(job.dispatch, { harness: "opencode", model: "provider/model", agent: "build",
    fallback_chain: ["muse:vm:opencode"], claim_timeout_seconds: 20 });
  assert.equal(b.assign("dispatch1", "muse:vm:opencode").ok, true);
  assert.equal(b.getJob("dispatch1").assignee_id, "muse:vm:opencode");
  b.assign("dispatch1", a);
  assert.equal(b.claim(a).job.job_id, "dispatch1");
  assert.throws(() => b.assign("dispatch1", "muse:vm:opencode"), /pending unclaimed/);
  assert.throws(() => b.createJob({ instruction: "x", folder: ".",
    dispatch: { fallback_chain: ["muse:vm:unknown"] } }), /fallback_chain/);
  assert.throws(() => b.createJob({ instruction: "x", folder: ".",
    dispatch: { claim_timeout_seconds: 0 } }), /claim_timeout_seconds/);
});
