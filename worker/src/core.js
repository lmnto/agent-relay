// Agent relay mailbox core. Pure state machine, no Cloudflare APIs, unit tested.
// Durable Object wrapper persists `state` after every mutation. Single DO =
// single writer, so claim/lease/dedupe need no distributed lock.

export const CAPS = {
  bodyBytes: 128 * 1024,
  instructionChars: 32 * 1024,
  eventChars: 8 * 1024,
  finalTextChars: 16 * 1024,
  dailyRequests: 80000, // self cap below 100k Workers Free, fail closed
  leaseSeconds: 120,
  heartbeatFreshSeconds: 90,
  pendingExpiryDays: 7,
  maxAttempts: 5,
};

const JOB_TYPES = new Set(["ping","task","summarise_file","code_change","build_test","local_check","question"]);
const EVENT_KINDS = new Set(["ping","broadcast","message","prompt","output","tool","status","next_step","approval","error","presence","note","assignment","bid","alert"]);
const SECRET_PATTERNS = [
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/,
  /\bgh[pousr]_[A-Za-z0-9]{20,}\b/,
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/,
  /\bAKIA[0-9A-Z]{16}\b/,
  /\bsk-[A-Za-z0-9_-]{20,}\b/,
  /\bBearer\s+[A-Za-z0-9._-]{24,}/i,
];

export class RelayError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}
const err = (s, m) => { throw new RelayError(s, m); };

export function emptyState() {
  return {
    version: 5,
    seq: 0,
    jobs: {},            // job_id -> job
    events: [],          // ordered, seq cursor
    identities: {},      // agent_id -> identity
    daemonTokens: {},    // agent_id -> {hash, machine, paired_at}
    pairingCodes: {},    // code_hash -> {agent_id, expires_at, used}
    heartbeats: {},      // agent_id -> {at, machine, busy, general_session_id, known_conversations}
    usage: {},           // YYYY-MM-DD -> {requests, bytes_out}
    importedAt: null,
  };
}

export const SEED_IDENTITIES = [
  { agent_id: "human:manto", display_name: "Man To", kind: "human", symbol: "MT", trust: "owner" },
  { agent_id: "muse:cloud", display_name: "Muse", kind: "agent", symbol: "M", trust: "trusted-agent" },
  { agent_id: "local:opencode:general", display_name: "OpenCode general", kind: "agent", symbol: "OC", trust: "trusted-agent" },
  { agent_id: "muse:vm:opencode", display_name: "Muse VM OpenCode", kind: "agent", symbol: "MV", trust: "trusted-agent" },
  { agent_id: "vm:perihel", display_name: "Perihel", kind: "service", symbol: "PH", trust: "service" },
];

export function seed(state) {
  for (const id of SEED_IDENTITIES) state.identities[id.agent_id] ??= { ...id, presence: "offline", last_seen: null };
  return state;
}

function scanSecrets(text, field) {
  if (typeof text !== "string") return;
  for (const p of SECRET_PATTERNS) if (p.test(text)) err(400, `secret-like content rejected in ${field}`);
}
function validateFolder(folder) {
  if (typeof folder !== "string" || !folder) err(400, "folder required");
  if (/^[a-zA-Z]:/.test(folder) || folder.startsWith("/") || folder.startsWith("\\")) err(400, "folder must be relative");
  if (folder.split(/[\\/]/).includes("..")) err(400, "folder must not contain ..");
}
function validateProject(pid) {
  if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(pid)) err(400, "bad project_id");
}
export const admissionIdFor = (jobId) => `adm_${jobId}`;
const iso = (ms) => new Date(ms).toISOString();

export class Mailbox {
  constructor(state, now = () => Date.now()) {
    this.s = seed(state ?? emptyState());
    this.now = now;
  }

  // ---- quota / cost guard ----
  tick(bytesOut = 0) {
    const day = iso(this.now()).slice(0, 10);
    const u = (this.s.usage[day] ??= { requests: 0, bytes_out: 0 });
    u.requests += 1; u.bytes_out += bytesOut;
    // prune old days, keep 7
    for (const d of Object.keys(this.s.usage)) if (d < iso(this.now() - 7 * 864e5).slice(0, 10)) delete this.s.usage[d];
    if (u.requests > CAPS.dailyRequests) err(429, "daily self cap reached, fail closed, resets 00:00 UTC");
    return u;
  }

  // ---- pairing / auth ----
  // codeHash/tokenHash are SHA-256 hex computed by wrapper (crypto.subtle).
  makePairingCode(codeHash, agentId = "local:opencode:general", ttlMin = 30) {
    this.s.pairingCodes[codeHash] = { agent_id: agentId, expires_at: this.now() + ttlMin * 60e3, used: false };
    return { agent_id: agentId, expires_at: iso(this.now() + ttlMin * 60e3) };
  }
  pair(codeHash, tokenHash, machine) {
    const rec = this.s.pairingCodes[codeHash];
    if (!rec || rec.used || rec.expires_at < this.now()) err(401, "pairing code invalid or expired");
    rec.used = true;
    this.s.daemonTokens[rec.agent_id] = { hash: tokenHash, machine: machine ?? null, paired_at: iso(this.now()) };
    return { ok: true, agent_id: rec.agent_id };
  }
  pairHash(agentId, tokenHash, machine, role = "coder") {
    // Admin registers the SHA-256 hash of a token the daemon already
    // holds locally. The token itself never travels, and the hash
    // cannot be used as a bearer token because auth hashes it again.
    // Role is set by admin only: coder reads own and unassigned jobs,
    // orchestrator reads inside the mailbox and assigns work.
    if (!/^(local|muse:vm):[a-z0-9:_-]+$/.test(agentId || ""))
      err(400, "agent_id not allowed");
    if (!/^[0-9a-f]{64}$/.test(tokenHash || ""))
      err(400, "token_hash must be sha256 hex");
    if (!["coder", "orchestrator"].includes(role))
      err(400, "role must be coder or orchestrator");
    this.s.daemonTokens[agentId] = { hash: tokenHash, machine: machine ?? null, role, paired_at: iso(this.now()) };
    return { ok: true, agent_id: agentId, paired: true, role };
  }
  authDaemon(tokenHash) {
    for (const [agentId, rec] of Object.entries(this.s.daemonTokens))
      if (rec.hash === tokenHash) return agentId;
    err(401, "bad daemon token");
  }
  daemonRole(agentId) {
    if (agentId === "muse:cloud") return "orchestrator";
    return this.s.daemonTokens[agentId]?.role ?? "coder";
  }
  canReadJob(viewer, job) {
    if (!viewer || this.daemonRole(viewer) === "orchestrator") return true;
    return !job.assignee_id || job.assignee_id === viewer || job.claimed_by === viewer;
  }
  rotateToken(agentId, newTokenHash) {
    if (!this.s.daemonTokens[agentId]) err(401, "not paired");
    this.s.daemonTokens[agentId].hash = newTokenHash;
    return { ok: true };
  }

  // ---- heartbeat ----
  heartbeat(agentId, spec = {}) {
    const at = this.now();
    const known = Array.isArray(spec.known_conversations) ? spec.known_conversations.slice(0, 100) : [];
    this.s.heartbeats[agentId] = {
      at, machine: spec.machine ?? null, busy: !!spec.busy,
      opencode_running: !!spec.opencode_running,
      general_session_id: spec.general_session_id ?? null,
      general_folder: spec.general_folder ?? ".",
      known_conversations: known,
    };
    const upserted = [], rejected = [];
    const register = (id) => {
      // Daemon channel may only register identities in its own namespace.
      const prefix = agentId.split(":").slice(0, 2).join(":"); // local:opencode / muse:vm
      if (!id.agent_id?.startsWith(prefix + ":") && id.agent_id !== agentId) { rejected.push(id.agent_id); return; }
      if (/^(human|muse:cloud)/.test(id.agent_id) && agentId !== id.agent_id) { rejected.push(id.agent_id); return; }
      const trust = id.trust === "owner" ? "trusted-agent" : (id.trust ?? "trusted-agent");
      this.s.identities[id.agent_id] = { ...this.s.identities[id.agent_id], ...id, trust, presence: spec.busy ? "busy" : "online", last_seen: iso(at) };
      upserted.push(id.agent_id);
    };
    register({ agent_id: agentId, display_name: this.s.identities[agentId]?.display_name ?? agentId, kind: "agent", symbol: this.s.identities[agentId]?.symbol ?? "A" });
    for (const k of known) if (k.conversation_id)
      register({ agent_id: `${agentId.split(":").slice(0,2).join(":")}:${k.conversation_id}`, display_name: k.title ?? k.conversation_id, kind: "conversation", symbol: "C", parent_id: agentId });
    for (const id of (spec.identities ?? []).slice(0, 50)) register(id);
    // Heartbeat extends leases for this agent's active jobs.
    let extended = 0;
    for (const job of Object.values(this.s.jobs))
      if (job.claimed_by === agentId && ["claimed","admitted","working"].includes(job.state)) {
        job.lease_expires_at = iso(at + CAPS.leaseSeconds * 1000); extended++;
      }
    return { ok: true, identities_upserted: upserted, identities_rejected: rejected, leases_extended: extended };
  }
  heartbeatFresh(agentId) {
    const hb = this.s.heartbeats[agentId];
    return !!hb && this.now() - hb.at < CAPS.heartbeatFreshSeconds * 1000;
  }

  // ---- jobs ----
  createJob(spec = {}, authorId = "muse:cloud") {
    if (!this.s.identities[authorId]) err(400, `unknown author_id: ${authorId}`);
    if (!JOB_TYPES.has(spec.type ?? "task")) err(400, "bad job type");
    validateFolder(spec.folder ?? ".");
    const projectId = spec.project_id ?? "agent-bus"; validateProject(projectId);
    const instruction = String(spec.instruction ?? "");
    if (!instruction) err(400, "instruction required");
    if (instruction.length > CAPS.instructionChars) err(413, "instruction too large, send artifact link");
    scanSecrets(instruction, "instruction"); scanSecrets(spec.title ?? "", "title");
    if (spec.parent_job_id && !this.s.jobs[spec.parent_job_id]) err(400, "unknown parent_job_id");
    if (spec.assignee_id && !this.s.identities[spec.assignee_id]) err(400, "unknown assignee_id");
    const dispatch = this.#validateDispatch(spec.dispatch);
    const jobId = spec.job_id ?? `job_${(++this.s.seq).toString(36)}_${this.now().toString(36)}`;
    if (this.s.jobs[jobId]) return this.s.jobs[jobId]; // idempotent create by client job_id
    const job = {
      seq: ++this.s.seq, job_id: jobId, project_id: projectId,
      conversation_id: spec.conversation_id ?? null, folder: spec.folder ?? ".",
      create_folder: !!spec.create_folder,
      session_mode: ["new","reuse","current"].includes(spec.session_mode) ? spec.session_mode : "current",
      type: spec.type ?? "task", title: String(spec.title ?? "").slice(0, 200), instruction,
      allow_write: !!spec.allow_write, allow_network: !!spec.allow_network,
      approval_required: !!spec.approval_required,
      approval_status: spec.approval_required ? "pending" : "not_required",
      assignee_id: spec.assignee_id ?? null, parent_job_id: spec.parent_job_id ?? null,
      dispatch,
      limits: spec.limits ?? { correspondence_rounds: 8, tool_calls: 20, wall_clock_minutes: 15, lease_seconds: CAPS.leaseSeconds },
      origin: "muse", author_id: authorId, state: "pending", status: "pending",
      attempts: 0, max_attempts: spec.max_attempts ?? CAPS.maxAttempts,
      claimed_by: null, lease_expires_at: null, admission_id: null,
      suggested_admission_id: admissionIdFor(jobId),
      exact_error: null, result: null,
      created_at: iso(this.now()), expires_at: iso(this.now() + CAPS.pendingExpiryDays * 864e5),
    };
    this.s.jobs[jobId] = job;
    return job;
  }

  #validateDispatch(dispatch) {
    if (dispatch === undefined || dispatch === null) return null;
    if (typeof dispatch !== "object" || Array.isArray(dispatch)) err(400, "dispatch must be an object");
    const out = {};
    for (const field of ["harness", "model", "agent"]) {
      const value = dispatch[field];
      if (value === undefined || value === null) { out[field] = null; continue; }
      if (typeof value !== "string" || !value.trim() || value.length > 200) err(400, `dispatch.${field} must be a bounded string`);
      scanSecrets(value, `dispatch.${field}`);
      out[field] = value;
    }
    const chain = dispatch.fallback_chain ?? [];
    if (!Array.isArray(chain) || chain.length > 10) err(400, "dispatch.fallback_chain must be an array of at most 10 assignee ids");
    for (const assigneeId of chain) {
      if (typeof assigneeId !== "string" || !this.s.identities[assigneeId]) err(400, "unknown dispatch.fallback_chain assignee_id");
    }
    out.fallback_chain = [...chain];
    const timeout = dispatch.claim_timeout_seconds ?? null;
    if (timeout !== null && (!Number.isInteger(timeout) || timeout < 1 || timeout > 3600))
      err(400, "dispatch.claim_timeout_seconds must be an integer from 1 to 3600");
    out.claim_timeout_seconds = timeout;
    return out;
  }

  sweep() {
    const at = this.now(); let changed = 0;
    for (const job of Object.values(this.s.jobs)) {
      if (job.state === "pending" && Date.parse(job.expires_at) < at) { this.#dead(job, "pending expired"); changed++; }
      else if (["claimed","admitted","working"].includes(job.state) && job.lease_expires_at && Date.parse(job.lease_expires_at) < at) {
        job.attempts += 1; job.exact_error = "lease expired";
        if (job.attempts >= job.max_attempts) this.#dead(job, "lease expired, max attempts");
        else { job.state = job.status = "pending"; job.claimed_by = null; job.lease_expires_at = null; }
        changed++;
      }
    }
    return changed;
  }
  #dead(job, reason) {
    if (job.state === "dead") return;
    job.state = job.status = "dead"; job.exact_error = reason; job.claimed_by = null;
    this.#event({ kind: "alert", author_id: "vm:perihel", project_id: job.project_id,
      conversation_id: job.conversation_id, job_id: job.job_id,
      body: `dead letter ${job.job_id} ${job.title}: ${reason}`, mentions: ["muse:cloud"] }, true);
  }

  claim(agentId) {
    this.sweep();
    if (!this.heartbeatFresh(agentId)) return { job: null, reason: "heartbeat_stale" };
    const pending = Object.values(this.s.jobs)
      .filter(j => j.state === "pending")
      .filter(j => !j.approval_required || j.approval_status === "approved")
      .filter(j => !j.assignee_id || j.assignee_id === agentId)
      .sort((a, b) => a.seq - b.seq);
    const job = pending[0];
    if (!job) return { job: null, reason: "empty" };
    job.state = job.status = "claimed"; job.claimed_by = agentId;
    job.lease_expires_at = iso(this.now() + CAPS.leaseSeconds * 1000);
    const hb = this.s.heartbeats[agentId];
    const known = hb?.known_conversations?.find(k => k.conversation_id === job.conversation_id);
    return { job: { ...job, routing: known
      ? { known_conversation: true, session_id: known.session_id, registered_folder: known.folder, registered_title: known.title }
      : { known_conversation: false, session_id: null } } };
  }

  #job(jobId) { const j = this.s.jobs[jobId]; if (!j) err(404, "unknown job"); return j; }

  admitted(agentId, jobId, admissionId) {
    const job = this.#job(jobId);
    if (job.admission_id && job.admission_id === admissionId) return { ok: true, idempotent: true };
    if (job.claimed_by !== agentId) err(409, "job not claimed by this agent");
    job.admission_id = admissionId ?? admissionIdFor(jobId);
    job.state = job.status = "admitted";
    job.lease_expires_at = iso(this.now() + CAPS.leaseSeconds * 1000);
    return { ok: true, admission_id: job.admission_id };
  }

  release(agentId, jobId, exactError) {
    const job = this.#job(jobId);
    if (["done","dead","cancelled"].includes(job.state)) return { ok: true, state: job.state };
    job.attempts += 1; job.exact_error = String(exactError ?? "released").slice(0, 1000);
    job.claimed_by = null; job.lease_expires_at = null; job.admission_id = null;
    if (job.attempts >= job.max_attempts) this.#dead(job, job.exact_error);
    else job.state = job.status = "pending";
    return { ok: true, state: job.state, attempts: job.attempts };
  }

  result(agentId, jobId, spec = {}) {
    const job = this.#job(jobId);
    if (job.state === "done" && job.result) return { ok: true, idempotent: true, state: "done" };
    const status = spec.status ?? "done";
    if (!["done","input_required","failed"].includes(status)) err(400, "bad result status");
    const finalText = String(spec.final_text ?? "");
    if (finalText.length > CAPS.finalTextChars) err(413, "final_text too large, send artifact link");
    scanSecrets(finalText, "final_text"); scanSecrets(spec.exact_error ?? "", "exact_error");
    const authorId = spec.author_id ?? agentId;
    if (!this.s.identities[authorId]) err(400, `unknown author_id: ${authorId}`);
    if (status === "failed") return this.release(agentId, jobId, spec.exact_error ?? "failed");
    job.result = {
      status, project_id: job.project_id, conversation_id: job.conversation_id, folder: job.folder,
      session_id: spec.session_id ?? null, admission_id: spec.admission_id ?? job.admission_id,
      final_text: finalText, files_changed: (spec.files_changed ?? []).slice(0, 100),
      tests_run: (spec.tests_run ?? []).slice(0, 50), exact_error: spec.exact_error ?? null,
      artifact_links: (spec.artifact_links ?? []).slice(0, 20), next_step: spec.next_step ?? null,
      author_id: authorId, reported_at: iso(this.now()),
    };
    job.state = job.status = status === "done" ? "done" : "input_required";
    job.claimed_by = null; job.lease_expires_at = null;
    return { ok: true, state: job.state };
  }

  approve(jobId) { const j = this.#job(jobId); j.approval_status = "approved";
    this.#event({ kind: "approval", author_id: "muse:cloud", project_id: j.project_id, job_id: jobId, body: `approved ${jobId}`, mentions: j.assignee_id ? [j.assignee_id] : [] }, true);
    return { ok: true }; }
  cancel(jobId, reason = "cancelled") { const j = this.#job(jobId);
    if (!["done","dead"].includes(j.state)) { j.state = j.status = "cancelled"; j.exact_error = reason; } return { ok: true, state: j.state }; }
  assign(jobId, assigneeId, authorId = "muse:cloud") { const j = this.#job(jobId);
    if (!this.s.identities[assigneeId]) err(400, "unknown assignee_id");
    if (j.state !== "pending" || j.claimed_by) err(409, "assign requires pending unclaimed job");
    j.assignee_id = assigneeId;
    this.#event({ kind: "assignment", author_id: authorId, project_id: j.project_id, job_id: jobId, body: `assigned ${jobId} to ${assigneeId}`, mentions: [assigneeId] }, true);
    return { ok: true }; }

  listJobs({ limit = 50, project_id, conversation_id, state, parent_job_id } = {}, viewer = null) {
    this.sweep();
    let jobs = Object.values(this.s.jobs).filter(j => this.canReadJob(viewer, j)).sort((a, b) => b.seq - a.seq);
    if (project_id) jobs = jobs.filter(j => j.project_id === project_id);
    if (conversation_id) jobs = jobs.filter(j => j.conversation_id === conversation_id);
    if (state) jobs = jobs.filter(j => j.state === state);
    if (parent_job_id) jobs = jobs.filter(j => j.parent_job_id === parent_job_id);
    jobs = jobs.slice(0, Math.min(Math.max(limit, 1), 200));
    return { jobs, count: jobs.length };
  }
  getJob(jobId, viewer = null) {
    this.sweep(); const job = this.#job(jobId);
    if (!this.canReadJob(viewer, job)) err(403, "job outside viewer scope");
    return job;
  }

  // ---- events ----
  #event(spec, internal = false) {
    const body = String(spec.body ?? "");
    if (body.length > CAPS.eventChars) err(413, "event body too large");
    scanSecrets(body, "event body");
    if (spec.client_event_id) { // dedupe retried posts
      const dup = this.s.events.find(e => e.client_event_id === spec.client_event_id && e.author_id === spec.author_id);
      if (dup) return dup;
    }
    const ev = {
      seq: ++this.s.seq, event_id: `ev_${this.s.seq.toString(36)}_${this.now().toString(36)}`,
      client_event_id: spec.client_event_id ?? null,
      project_id: spec.project_id ?? "agent-bus", conversation_id: spec.conversation_id ?? null,
      job_id: spec.job_id ?? null, author_id: spec.author_id, kind: spec.kind ?? "note",
      body, visibility: spec.visibility ?? "project", mentions: spec.mentions ?? [],
      created_at: iso(this.now()),
    };
    this.s.events.push(ev);
    if (this.s.events.length > 20000) this.s.events = this.s.events.slice(-20000);
    return ev;
  }
  createEvent(agentId, spec = {}) {
    const kind = spec.kind ?? "note";
    if (!EVENT_KINDS.has(kind)) err(400, "bad event kind");
    const authorId = spec.author_id ?? agentId;
    // Channel-stamped authorship: daemon only its namespace, admin only muse/vm.
    const ns = agentId.split(":").slice(0, 2).join(":");
    if (agentId !== "muse:cloud" && !authorId.startsWith(ns)) err(403, "author outside channel namespace");
    if (agentId === "muse:cloud" && !/^(muse|vm):/.test(authorId)) err(403, "admin author must be muse:* or vm:*");
    if (!this.s.identities[authorId]) err(400, `unknown author_id: ${authorId}`);
    if (kind === "ping") {
      if (!spec.body) err(400, "ping needs body");
      if (!spec.mentions?.length) err(400, "ping needs mentions");
      for (const m of spec.mentions) if (!this.s.identities[m]) err(400, `unknown mention: ${m}`);
    }
    let { project_id, conversation_id } = spec;
    if (spec.job_id) { const j = this.#job(spec.job_id);
      if (project_id && project_id !== j.project_id) err(400, "project mismatch with job");
      if (conversation_id && conversation_id !== j.conversation_id) err(400, "conversation mismatch with job");
      project_id = j.project_id; conversation_id = j.conversation_id; }
    validateProject(project_id ?? "agent-bus");
    return this.#event({ ...spec, kind, author_id: authorId, project_id: project_id ?? "agent-bus", conversation_id: conversation_id ?? null });
  }
  listEvents({ since = 0, limit = 100, project_id, conversation_id, kind, _all = false } = {}, viewer = null) {
    let evs = this.s.events.filter(e => e.seq > since);
    if (viewer && this.daemonRole(viewer) !== "orchestrator")
      evs = evs.filter(e => e.author_id === viewer || e.mentions?.includes(viewer) ||
        (e.job_id && this.s.jobs[e.job_id] && this.canReadJob(viewer, this.s.jobs[e.job_id])));
    if (project_id) evs = evs.filter(e => e.project_id === project_id);
    if (conversation_id) evs = evs.filter(e => e.conversation_id === conversation_id);
    if (kind) evs = evs.filter(e => e.kind === kind);
    if (!_all) evs = evs.slice(0, Math.min(Math.max(limit, 1), 500));
    return { events: evs, count: evs.length, next_since: evs.length ? evs[evs.length - 1].seq : since };
  }

  listIdentities(viewer = null) {
    const all = Object.values(this.s.identities);
    if (viewer && this.daemonRole(viewer) !== "orchestrator")
      return { identities: all.filter(i => i.agent_id === viewer) };
    return { identities: all };
  }
  listProjects(viewer = null) {
    const map = new Map();
    const blank = (pid) => ({ project_id: pid, job_count: 0, event_count: 0, conversations: new Set(), states: {}, pending: 0, active: 0, done: 0, last_activity_at: null });
    map.set("agent-bus", blank("agent-bus"));
    for (const j of Object.values(this.s.jobs).filter(j => this.canReadJob(viewer, j))) {
      const p = map.get(j.project_id) ?? blank(j.project_id); map.set(j.project_id, p);
      p.job_count++; p.states[j.state] = (p.states[j.state] ?? 0) + 1;
      if (j.conversation_id) p.conversations.add(j.conversation_id);
      if (j.state === "pending") p.pending++;
      if (["claimed","admitted","working"].includes(j.state)) p.active++;
      if (j.state === "done") p.done++;
      p.last_activity_at = j.created_at;
    }
    const visibleEvents = this.listEvents({ since: 0, _all: true }, viewer).events;
    for (const e of visibleEvents) { const p = map.get(e.project_id) ?? blank(e.project_id); map.set(e.project_id, p); p.event_count++; }
    const projects = [...map.values()].map(p => ({ ...p, conversations: [...p.conversations], conversation_count: p.conversations.size }));
    return { projects, count: projects.length };
  }

  status(viewer = null) {
    this.sweep();
    const counts = {};
    const visibleJobs = Object.values(this.s.jobs).filter(j => this.canReadJob(viewer, j));
    for (const j of visibleJobs) counts[j.state] = (counts[j.state] ?? 0) + 1;
    const day = iso(this.now()).slice(0, 10);
    const daemonIds = viewer && this.daemonRole(viewer) !== "orchestrator"
      ? [viewer].filter(a => this.s.daemonTokens[a]) : Object.keys(this.s.daemonTokens);
    return {
      version: 5, transport: "cloudflare-worker-do",
      viewer: viewer ?? "muse:cloud", role: this.daemonRole(viewer ?? "muse:cloud"),
      daemons: Object.fromEntries(daemonIds.map(a => [a, {
        paired: true, fresh: this.heartbeatFresh(a), busy: !!this.s.heartbeats[a]?.busy, role: this.daemonRole(a),
        known_conversations: this.s.heartbeats[a]?.known_conversations?.length ?? 0 }])),
      jobs: counts, events: this.listEvents({ since: 0, _all: true }, viewer).count, next_seq: this.s.seq,
      identities: this.listIdentities(viewer).identities.length,
      usage_today: this.s.usage[day] ?? { requests: 0, bytes_out: 0 },
      daily_self_cap: CAPS.dailyRequests, imported_at: this.s.importedAt,
    };
  }

  // One-time migration import from relay.db export. Token hashes only.
  importState(payload) {
    if (this.s.importedAt || Object.keys(this.s.jobs).length) err(409, "mailbox not empty, import refused");
    for (const id of payload.identities ?? []) this.s.identities[id.agent_id] = id;
    for (const j of payload.jobs ?? []) { this.s.jobs[j.job_id] = j; this.s.seq = Math.max(this.s.seq, j.seq ?? 0); }
    for (const e of payload.events ?? []) { this.s.events.push(e); this.s.seq = Math.max(this.s.seq, e.seq ?? 0); }
    this.s.events.sort((a, b) => a.seq - b.seq);
    for (const [agent, hash] of Object.entries(payload.daemon_token_hashes ?? {}))
      this.s.daemonTokens[agent] = { hash, machine: null, paired_at: iso(this.now()) };
    this.s.importedAt = iso(this.now());
    return { ok: true, jobs: Object.keys(this.s.jobs).length, events: this.s.events.length,
             daemon_tokens: Object.keys(this.s.daemonTokens).length };
  }
}
