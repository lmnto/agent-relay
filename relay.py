#!/usr/bin/env python3
"""Agent relay: durable job queue between Muse (cloud) and the local OpenCode agent.

Python stdlib only. SQLite storage. Binds loopback by default, sits behind Caddy.
Muse side uses relayctl over SSH on the VM, so no Muse token leaves the VM.
Local daemon authenticates with a token it generates itself; relay stores only
the SHA-256 hash, registered through a one-time pairing code.

Routing: conversation_id is the identifier. General chat on the local side is
the intake/dispatcher view. The daemon keeps a routing table
identifier -> OpenCode session_id, folder, title, last used, and registers it
in heartbeat. Known identifier routes to that exact chat. Unknown identifier
with session_mode=new opens a new chat in folder and registers it.
session_mode=current goes to the general/current chat. session_mode=reuse with
an unknown identifier releases the job with an exact error. Never guess a chat.
"""
import argparse
import collections
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VERSION = 5
DEFAULT_PROJECT_ID = "agent-bus"
PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
EVENT_KINDS = {"ping", "broadcast", "message", "prompt", "output", "tool",
               "status", "next_step", "approval", "error", "presence", "note",
               "bid", "assignment", "alert"}
EVENT_VISIBILITIES = {"project", "conversation", "private", "public"}
MAX_EVENT_BODY = 8 * 1024
LEASE_SECONDS = 120
HEARTBEAT_FRESH_SECONDS = 90
EXPIRY_DAYS = 7
MAX_ATTEMPTS = 5
MAX_BODY = 128 * 1024
MAX_INSTRUCTION = 32 * 1024
MAX_FINAL_TEXT = 16 * 1024
# GCP Always Free egress is 1 GB/month. Budget below it, fail closed at 90%
# for bulk GET reads and at 95% for nonessential POST traffic.
EGRESS_BUDGET_BYTES = int(os.environ.get("RELAY_EGRESS_BUDGET_BYTES", 800_000_000))
EGRESS_FREE_LIMIT_BYTES = 1_000_000_000
EGRESS_ALERT_THRESHOLDS = (10, 20, 30, 40, 50, 60, 70, 80, 90, 95, 100)
EGRESS_BASIS_BUDGET = "800MB"
EGRESS_BASIS_FREE = "1GB"
# At >= this percent of the 800MB budget, nonessential POSTs (events/bids)
# are blocked; alert/approval/status events and daemon
# heartbeat/claim/result stay essential and allowed.
EGRESS_POST_BLOCK_PCT = 95
EGRESS_EXEMPT_EVENT_KINDS = {"alert", "approval", "status"}
JOB_TYPES = {"task", "summarise_file", "code_change", "build_test", "local_check", "question"}
SESSION_MODES = {"new", "reuse", "current"}
STATES = {"pending", "claimed", "admitted", "working", "done", "input_required", "dead", "cancelled"}
TERMINAL_STATES = {"done", "dead", "cancelled"}
LOCAL_ROOT = r"C:\Users\totot\Documents\antigravity_projects"
IDENTITY_KINDS = {"human", "human-device", "agent", "subagent", "conversation",
                  "web-agent", "machine-agent", "service"}
TRUST_LEVELS = {"owner", "trusted-agent", "peer", "untrusted-output", "service"}
PRESENCE_STATES = {"online", "busy", "idle", "offline"}
ACTIVE_PRESENCE_STATES = {"online", "busy", "idle"}
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9:_-]{0,127}$")
SEED_IDENTITIES = [
    {"agent_id": "human:manto", "display_name": "Man To", "kind": "human",
     "symbol": "MT", "avatar_seed": "human:manto", "color": "#2563eb",
     "parent_id": None, "harness": "browser", "device": "windows-a",
     "trust": "owner", "capabilities": ["approve", "type", "route"]},
    {"agent_id": "muse:cloud", "display_name": "Muse", "kind": "agent",
     "symbol": "M", "avatar_seed": "muse:cloud", "color": "#7c3aed",
     "parent_id": None, "harness": "muse", "device": "cloud",
     "trust": "trusted-agent",
     "capabilities": ["research", "plan", "route", "report"]},
    {"agent_id": "local:opencode:general", "display_name": "OpenCode general",
     "kind": "agent", "symbol": "OC", "avatar_seed": "local:opencode:general",
     "color": "#059669", "parent_id": None, "harness": "opencode",
     "device": "windows-a", "trust": "trusted-agent",
     "capabilities": ["code", "build", "test", "local-files"]},
    {"agent_id": "vm:perihel", "display_name": "Perihel", "kind": "service",
     "symbol": "PH", "avatar_seed": "vm:perihel", "color": "#d97706",
     "parent_id": None, "harness": "relay", "device": "perihel-sync",
     "trust": "service", "capabilities": ["relay", "digest", "queue"]},
]


def now():
    return time.time()


def iso(ts):
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def effective_presence(presence, heartbeat_at, current_time=None):
    """Expose active presence only while backed by a fresh heartbeat."""
    if presence not in ACTIVE_PRESENCE_STATES or heartbeat_at is None:
        return "offline"
    try:
        current = now() if current_time is None else float(current_time)
        age = current - float(heartbeat_at)
    except (TypeError, ValueError, OverflowError):
        return "offline"
    if not 0 <= age <= HEARTBEAT_FRESH_SECONDS:
        return "offline"
    return presence


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def deterministic_admission_id(job_id):
    return "adm_" + sha("agent-relay:" + job_id)[:24]


def daemon_namespace_prefix(agent_id):
    """Namespace a daemon may speak/register as, or None if unknown."""
    aid = str(agent_id or "")
    if aid.startswith("muse:vm:"):
        return "muse:vm:"
    if aid.startswith("local:"):
        return "local:"
    if aid.startswith("vm:"):
        return "vm:"
    return None


def daemon_author_prefixes(agent_id):
    prefix = daemon_namespace_prefix(agent_id)
    return (prefix,) if prefix else (str(agent_id or ""),)


SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("github token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("api key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{24,}")),
    ("credential assignment", re.compile(r"(?i)\b(?:password|passwd|api[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*[^\s]{8,}")),
    ("slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
]


def scan_secrets(text, field="body"):
    """Reject obvious secrets in relay payloads. Never echo the match."""
    if not text:
        return
    if not isinstance(text, str):
        text = json.dumps(text)
    for name, pat in SECRET_PATTERNS:
        if pat.search(text):
            raise ValueError(
                f"secret scan rejected {field}: looks like a {name}; "
                "send an artifact link, never a secret through the relay")


def validate_project_id(project_id):
    if project_id is None or (isinstance(project_id, str)
                              and not project_id.strip()):
        return DEFAULT_PROJECT_ID
    pid = str(project_id).strip()
    if not PROJECT_ID_RE.fullmatch(pid):
        raise ValueError(
            "project_id must match ^[a-z0-9][a-z0-9_-]{0,63}$: " + pid)
    return pid


def clamp_limit(value, default=50, maximum=500):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer")
    return max(1, min(n, maximum))


def validate_folder(folder):
    """Folder is a relative path under LOCAL_ROOT. Reject absolute and traversal."""
    if folder is None:
        folder = "."
    if not isinstance(folder, str) or not folder.strip():
        raise ValueError("folder must be a non-empty relative path")
    f = folder.strip().replace("\\", "/")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in f) or ":" in f:
        raise ValueError("folder contains illegal characters")
    if f.startswith("/") or f.startswith("~"):
        raise ValueError("folder must be relative, absolute paths rejected")
    raw_parts = f.split("/")
    parts = [p for p in raw_parts if p not in ("", ".")]
    if len(parts) > 16:
        raise ValueError("folder depth exceeds 16")
    for p in raw_parts:
        if p in ("", "."):
            continue
        if len(p) > 128:
            raise ValueError("folder segment exceeds 128 chars")
        if p == "..":
            raise ValueError("folder traversal (..) rejected")
        if p[-1] in (" ", "."):
            raise ValueError("folder segment trailing dot/space rejected")
    return "/".join(parts) if parts else "."


class Relay:
    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.egress_budget_bytes = EGRESS_BUDGET_BYTES
        self._egress_lock = threading.Lock()
        self._egress_buf = 0
        self._egress_reqs = 0
        self.started_at = now()
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_size_limit=8388608")
        conn.execute("PRAGMA wal_autocheckpoint=256")
        conn.execute("PRAGMA cache_size=-2000")
        return conn

    def _init_db(self):
        with self.lock, self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT UNIQUE NOT NULL,
                    conversation_id TEXT NOT NULL,
                    folder TEXT NOT NULL,
                    create_folder INTEGER NOT NULL DEFAULT 0,
                    session_mode TEXT NOT NULL,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    instruction TEXT NOT NULL,
                    allow_write INTEGER NOT NULL DEFAULT 0,
                    allow_network INTEGER NOT NULL DEFAULT 0,
                    approval_required INTEGER NOT NULL DEFAULT 0,
                    approval_status TEXT NOT NULL DEFAULT 'not_required',
                    limits_json TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT 'muse',
                    state TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    lease_expires_at REAL,
                    admission_id TEXT,
                    result_json TEXT,
                    exact_error TEXT,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daemon (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    token_hash TEXT,
                    machine TEXT,
                    opencode_running INTEGER NOT NULL DEFAULT 0,
                    general_session_id TEXT,
                    general_folder TEXT,
                    busy INTEGER NOT NULL DEFAULT 0,
                    last_heartbeat REAL,
                    paired_at REAL
                );
                CREATE TABLE IF NOT EXISTS daemon_tokens (
                    agent_id TEXT PRIMARY KEY,
                    token_hash TEXT,
                    machine TEXT,
                    paired_at REAL,
                    last_heartbeat REAL
                );
                CREATE TABLE IF NOT EXISTS daemon_conversations (
                    conversation_id TEXT PRIMARY KEY,
                    session_id TEXT,
                    folder TEXT,
                    title TEXT,
                    last_used REAL
                );
                CREATE TABLE IF NOT EXISTS pairing (
                    code_hash TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS identities (
                    agent_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    avatar_seed TEXT NOT NULL,
                    color TEXT NOT NULL,
                    parent_id TEXT,
                    harness TEXT,
                    device TEXT,
                    trust TEXT NOT NULL DEFAULT 'peer',
                    capabilities_json TEXT NOT NULL DEFAULT '[]',
                    presence TEXT NOT NULL DEFAULT 'offline',
                    last_seen REAL,
                    heartbeat_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    project_id TEXT NOT NULL DEFAULT 'agent-bus',
                    conversation_id TEXT,
                    job_id TEXT,
                    author_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    body TEXT NOT NULL DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'project',
                    mentions TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_project_seq
                    ON events (project_id, seq);
                CREATE INDEX IF NOT EXISTS idx_events_conversation_seq
                    ON events (conversation_id, seq);
                CREATE TABLE IF NOT EXISTS egress_month (
                    month TEXT PRIMARY KEY,
                    bytes_out INTEGER NOT NULL DEFAULT 0,
                    requests INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS egress_alerts (
                    month TEXT NOT NULL,
                    basis TEXT NOT NULL,
                    threshold INTEGER NOT NULL,
                    bytes INTEGER NOT NULL,
                    fired_at REAL NOT NULL,
                    PRIMARY KEY (month, basis, threshold)
                );
                INSERT OR IGNORE INTO daemon (id) VALUES (1);
                """
            )
            # Backward compatible migrations: v1 -> author_id, v2 -> project_id.
            # Existing rows keep every field; project_id defaults to agent-bus.
            cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
            if "author_id" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN author_id TEXT NOT NULL DEFAULT 'muse:cloud'")
            if "project_id" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN project_id TEXT NOT NULL DEFAULT 'agent-bus'")
            if "assignee_id" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN assignee_id TEXT")
            if "parent_job_id" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN parent_job_id TEXT")
            identity_cols = {r["name"] for r in c.execute(
                "PRAGMA table_info(identities)")}
            if "heartbeat_at" not in identity_cols:
                # A stored status label is not evidence of a daemon heartbeat.
                c.execute("ALTER TABLE identities ADD COLUMN heartbeat_at REAL")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_parent_seq "
                      "ON jobs (parent_job_id, seq)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_project_seq "
                      "ON jobs (project_id, seq)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_conversation_seq "
                      "ON jobs (conversation_id, seq)")
            # v5: seed the local daemon into daemon_tokens from the legacy
            # single-token row, without disturbing the legacy row itself.
            legacy = c.execute(
                "SELECT token_hash, machine, paired_at, last_heartbeat "
                "FROM daemon WHERE id=1").fetchone()
            has_local = c.execute(
                "SELECT 1 FROM daemon_tokens "
                "WHERE agent_id='local:opencode:general'").fetchone()
            if legacy and legacy["token_hash"] and not has_local:
                c.execute(
                    """INSERT INTO daemon_tokens
                       (agent_id, token_hash, machine, paired_at, last_heartbeat)
                       VALUES ('local:opencode:general',?,?,?,?)""",
                    (legacy["token_hash"], legacy["machine"],
                     legacy["paired_at"], legacy["last_heartbeat"]))
            t = now()
            for seed in SEED_IDENTITIES:
                c.execute(
                    """INSERT OR IGNORE INTO identities
                       (agent_id, display_name, kind, symbol, avatar_seed, color,
                        parent_id, harness, device, trust, capabilities_json,
                        presence, last_seen, heartbeat_at, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (seed["agent_id"], seed["display_name"], seed["kind"],
                     seed["symbol"], seed["avatar_seed"], seed["color"],
                     seed["parent_id"], seed["harness"], seed["device"],
                     seed["trust"], json.dumps(seed["capabilities"]),
                     "offline", None, None, t, t))

    # ---------- identities ----------
    def _row_to_identity(self, row):
        ident = dict(row)
        ident["capabilities"] = json.loads(ident.pop("capabilities_json") or "[]")
        ident["avatar"] = {"type": "initials", "seed": ident["avatar_seed"],
                           "color": ident["color"], "symbol": ident["symbol"]}
        heartbeat_at = ident.pop("heartbeat_at", None)
        ident["presence"] = effective_presence(ident["presence"], heartbeat_at)
        ident["last_seen"] = iso(heartbeat_at)
        ident.pop("created_at", None)
        ident.pop("updated_at", None)
        return ident

    def get_identity(self, agent_id):
        with self._conn() as c:
            row = c.execute("SELECT * FROM identities WHERE agent_id=?",
                            (agent_id,)).fetchone()
        return self._row_to_identity(row) if row else None

    def list_identities(self):
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM identities ORDER BY agent_id").fetchall()
        return [self._row_to_identity(r) for r in rows]

    def require_identity(self, agent_id):
        ident = self.get_identity(agent_id) if agent_id else None
        if not ident:
            raise ValueError(f"unknown author_id: {agent_id}")
        return ident

    def upsert_identity(self, spec, conn=None, heartbeat_at=None):
        agent_id = str(spec.get("agent_id") or "").strip()
        if not AGENT_ID_RE.fullmatch(agent_id):
            raise ValueError(f"invalid agent_id: {agent_id}")
        kind = spec.get("kind") or "agent"
        if kind not in IDENTITY_KINDS:
            raise ValueError(f"kind not in allowlist: {kind}")
        trust = spec.get("trust") or "peer"
        if trust not in TRUST_LEVELS:
            raise ValueError(f"trust not in allowlist: {trust}")
        presence = spec.get("presence") or "offline"
        if presence not in PRESENCE_STATES:
            raise ValueError(f"presence not in allowlist: {presence}")
        caps = spec.get("capabilities") or []
        if not isinstance(caps, list) or not all(isinstance(x, str) for x in caps):
            raise ValueError("capabilities must be a list of strings")
        display = str(spec.get("display_name") or agent_id)[:80]
        symbol = str(spec.get("symbol") or display[:2].upper())[:4]
        t = now()
        # A status label alone does not establish presence. Only an
        # authenticated heartbeat may refresh the heartbeat timestamp.
        last_seen = heartbeat_at if heartbeat_at is not None else spec.get("last_seen_epoch")
        sql = """INSERT INTO identities
                 (agent_id, display_name, kind, symbol, avatar_seed, color,
                  parent_id, harness, device, trust, capabilities_json,
                  presence, last_seen, heartbeat_at, created_at, updated_at)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(agent_id) DO UPDATE SET
                 display_name=excluded.display_name, kind=excluded.kind,
                 symbol=excluded.symbol, avatar_seed=excluded.avatar_seed,
                 color=excluded.color, parent_id=excluded.parent_id,
                 harness=excluded.harness, device=excluded.device,
                 trust=excluded.trust,
                 capabilities_json=excluded.capabilities_json,
                 presence=excluded.presence,
                 last_seen=COALESCE(excluded.last_seen, identities.last_seen),
                 heartbeat_at=COALESCE(excluded.heartbeat_at, identities.heartbeat_at),
                 updated_at=excluded.updated_at"""
        params = (agent_id, display, kind, symbol,
                  str(spec.get("avatar_seed") or agent_id),
                  str(spec.get("color") or "#64748b"),
                  spec.get("parent_id"), spec.get("harness"), spec.get("device"),
                  trust, json.dumps(caps), presence, last_seen, heartbeat_at, t, t)
        if conn is not None:
            conn.execute(sql, params)
        else:
            with self.lock, self._conn() as c:
                c.execute(sql, params)
        return self.get_identity(agent_id) if conn is None else agent_id

    # ---------- jobs ----------
    def create_job(self, spec, origin="muse"):
        title = (spec.get("title") or "").strip()
        instruction = (spec.get("instruction") or "").strip()
        if not title:
            raise ValueError("title required")
        if not instruction:
            raise ValueError("instruction required")
        if len(title) > 200:
            raise ValueError("title too large")
        if len(instruction) > MAX_INSTRUCTION:
            raise ValueError("instruction too large, use an artifact link")
        scan_secrets(title, "title")
        scan_secrets(instruction, "instruction")
        jtype = spec.get("type") or "task"
        if jtype not in JOB_TYPES:
            raise ValueError(f"type not in allowlist: {jtype}")
        session_mode = spec.get("session_mode") or "new"
        if session_mode not in SESSION_MODES:
            raise ValueError(f"session_mode must be one of {sorted(SESSION_MODES)}")
        conversation_id = spec.get("conversation_id")
        if conversation_id is not None:
            conversation_id = str(conversation_id).strip() or None
        if session_mode == "reuse" and not conversation_id:
            raise ValueError("session_mode=reuse requires conversation_id")
        if not conversation_id:
            conversation_id = "conv_" + secrets.token_hex(8)
        folder = validate_folder(spec.get("folder"))
        project_id = validate_project_id(spec.get("project_id"))
        author_id = spec.get("author_id") or "muse:cloud"
        self.require_identity(author_id)
        assignee_id = spec.get("assignee_id") or None
        if assignee_id:
            self.require_identity(assignee_id)
        parent_job_id = spec.get("parent_job_id") or None
        if parent_job_id and not self.get_job(parent_job_id):
            raise ValueError(f"unknown parent_job_id: {parent_job_id}")
        approval_required = bool(spec.get("approval_required"))
        limits = {
            "correspondence_rounds": 8,
            "tool_calls": 20,
            "wall_clock_minutes": 15,
            "lease_seconds": LEASE_SECONDS,
        }
        limits.update(spec.get("limits") or {})
        t = now()
        job_id = time.strftime("%Y%m%d-%H%M%S", time.gmtime(t)) + "-muse-" + secrets.token_hex(4)
        expiry_days = float(spec.get("expiry_days") or EXPIRY_DAYS)
        with self.lock, self._conn() as c:
            c.execute(
                """INSERT INTO jobs (job_id, project_id, conversation_id, folder, create_folder,
                   session_mode, type, title, instruction, allow_write, allow_network,
                   approval_required, approval_status, limits_json, origin, author_id, state,
                   max_attempts, created_at, expires_at, updated_at,
                   assignee_id, parent_job_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?,?,?,?)""",
                (
                    job_id, project_id, conversation_id, folder, int(bool(spec.get("create_folder"))),
                    session_mode, jtype, title, instruction,
                    int(bool(spec.get("allow_write"))), int(bool(spec.get("allow_network"))),
                    int(approval_required),
                    "pending" if approval_required else "not_required",
                    json.dumps(limits), origin, author_id,
                    int(spec.get("max_attempts") or MAX_ATTEMPTS),
                    t, t + expiry_days * 86400, t, assignee_id, parent_job_id,
                ),
            )
        job = self.get_job(job_id)
        if assignee_id:
            self.create_event(
                {"kind": "assignment", "job_id": job_id,
                 "body": f"assigned to {assignee_id}: {title}",
                 "mentions": [assignee_id]},
                author_prefixes=("vm:",), default_author="vm:perihel")
        return job

    def _row_to_job(self, row):
        job = dict(row)
        job["create_folder"] = bool(job["create_folder"])
        job["allow_write"] = bool(job["allow_write"])
        job["allow_network"] = bool(job["allow_network"])
        job["approval_required"] = bool(job["approval_required"])
        job["limits"] = json.loads(job.pop("limits_json"))
        raw_result = job.pop("result_json")
        job["result"] = json.loads(raw_result) if raw_result else None
        job.setdefault("author_id", "muse:cloud")
        job.setdefault("assignee_id", None)
        job.setdefault("parent_job_id", None)
        job["project_id"] = job.get("project_id") or DEFAULT_PROJECT_ID
        # status is a read alias of state for UI clients; state stays canonical.
        job["status"] = job["state"]
        job["author"] = self.get_identity(job["author_id"])
        job["local_root"] = LOCAL_ROOT
        job["suggested_admission_id"] = deterministic_admission_id(job["job_id"])
        for k in ("created_at", "expires_at", "updated_at", "lease_expires_at"):
            job[k] = iso(job[k])
        return job

    def get_job(self, job_id):
        self.sweep()
        with self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def list_jobs(self, state=None, limit=50, project_id=None,
                  conversation_id=None, assignee_id=None, parent_job_id=None):
        """Recent jobs first. Each job carries project_id, conversation_id,
        state plus status alias, instruction, author/author_id, and result
        (with its own author/author_id) when reported."""
        self.sweep()
        if state and state not in STATES:
            raise ValueError(f"state must be one of {sorted(STATES)}")
        where, params = [], []
        if state:
            where.append("state=?")
            params.append(state)
        if project_id:
            where.append("project_id=?")
            params.append(validate_project_id(project_id))
        if conversation_id:
            where.append("conversation_id=?")
            params.append(str(conversation_id))
        if assignee_id:
            where.append("assignee_id=?")
            params.append(str(assignee_id))
        if parent_job_id:
            where.append("parent_job_id=?")
            params.append(str(parent_job_id))
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(clamp_limit(limit, default=50, maximum=100))
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        return [self._row_to_job(r) for r in rows]

    def list_projects(self):
        """Projects are derived, no projects table: union of project_id over
        jobs and events, always including the default agent-bus project."""
        self.sweep()
        with self._conn() as c:
            job_rows = c.execute(
                """SELECT project_id, state, conversation_id, job_id, title,
                          created_at, updated_at FROM jobs ORDER BY seq""").fetchall()
            event_rows = c.execute(
                """SELECT project_id, COUNT(*) n, MAX(created_at) last_at
                   FROM events GROUP BY project_id""").fetchall()
        projects = {}

        def blank(pid):
            return {"project_id": pid, "job_count": 0, "event_count": 0,
                    "conversation_count": 0, "conversations": [],
                    "states": {}, "pending": 0, "active": 0, "done": 0,
                    "latest_job_id": None, "latest_job_title": None,
                    "last_activity_at": None, "_last_epoch": None}

        projects[DEFAULT_PROJECT_ID] = blank(DEFAULT_PROJECT_ID)
        for r in job_rows:
            pid = r["project_id"] or DEFAULT_PROJECT_ID
            p = projects.setdefault(pid, blank(pid))
            p["job_count"] += 1
            p["states"][r["state"]] = p["states"].get(r["state"], 0) + 1
            if r["conversation_id"] not in p["conversations"]:
                p["conversations"].append(r["conversation_id"])
            p["latest_job_id"] = r["job_id"]
            p["latest_job_title"] = r["title"]
            last = max(r["created_at"] or 0, r["updated_at"] or 0)
            if p["_last_epoch"] is None or last > p["_last_epoch"]:
                p["_last_epoch"] = last
        for r in event_rows:
            pid = r["project_id"] or DEFAULT_PROJECT_ID
            p = projects.setdefault(pid, blank(pid))
            p["event_count"] = r["n"]
            if r["last_at"] and (p["_last_epoch"] is None
                                 or r["last_at"] > p["_last_epoch"]):
                p["_last_epoch"] = r["last_at"]
        out = []
        for pid in sorted(projects):
            p = projects[pid]
            p["conversation_count"] = len(p["conversations"])
            p["pending"] = p["states"].get("pending", 0)
            p["active"] = sum(p["states"].get(s, 0) for s in
                              ("claimed", "admitted", "working"))
            p["done"] = p["states"].get("done", 0)
            p["last_activity_at"] = iso(p.pop("_last_epoch"))
            out.append(p)
        return out

    # ---------- events: ping, broadcast, status timeline ----------
    def _row_to_event(self, row):
        ev = dict(row)
        try:
            ev["mentions"] = json.loads(ev.get("mentions") or "[]")
        except (ValueError, TypeError):
            ev["mentions"] = []
        ev["author"] = self.get_identity(ev["author_id"])
        ev["created_at"] = iso(ev["created_at"])
        return ev

    def create_event(self, spec, author_prefixes=None,
                     default_author="muse:cloud"):
        """author_prefixes restricts who the calling channel may speak as:
        daemon channel passes ('local:',), relayctl passes ('muse:', 'vm:').
        Author is stamped by channel rules, never free-asserted."""
        kind = str(spec.get("kind") or "").strip()
        if kind not in EVENT_KINDS:
            raise ValueError(f"kind must be one of {sorted(EVENT_KINDS)}")
        body = spec.get("body") or ""
        if not isinstance(body, str):
            raise ValueError("body must be a string")
        scan_secrets(body, "event body")
        if len(body) > MAX_EVENT_BODY:
            raise ValueError("body too large, keep relay payloads small "
                             "and use an artifact link")
        if kind in ("ping", "broadcast", "message") and not body.strip():
            raise ValueError(f"body required for kind {kind}")
        visibility = spec.get("visibility") or "project"
        if visibility not in EVENT_VISIBILITIES:
            raise ValueError(
                f"visibility must be one of {sorted(EVENT_VISIBILITIES)}")
        author_id = spec.get("author_id") or default_author
        if author_prefixes and not str(author_id).startswith(author_prefixes):
            raise PermissionError(
                f"this channel may only author as {author_prefixes}, "
                f"not {author_id}")
        self.require_identity(author_id)
        mentions = spec.get("mentions") or []
        if isinstance(mentions, str):
            mentions = [m.strip() for m in mentions.split(",") if m.strip()]
        if not isinstance(mentions, list) or \
                not all(isinstance(m, str) for m in mentions):
            raise ValueError("mentions must be a list of agent_id strings")
        mentions = list(dict.fromkeys(mentions))
        for m in mentions:
            self.require_identity(m)
        if kind == "ping" and not mentions:
            raise ValueError("ping requires at least one mention")
        project_id = validate_project_id(spec.get("project_id")) \
            if spec.get("project_id") else None
        conversation_id = spec.get("conversation_id") or None
        job_id = spec.get("job_id") or None
        if job_id:
            job = self.get_job(job_id)
            if not job:
                raise ValueError(f"unknown job_id: {job_id}")
            if project_id and project_id != job["project_id"]:
                raise ValueError("project_id does not match job project_id")
            if conversation_id and conversation_id != job["conversation_id"]:
                raise ValueError(
                    "conversation_id does not match job conversation_id")
            project_id = job["project_id"]
            conversation_id = job["conversation_id"]
        project_id = project_id or DEFAULT_PROJECT_ID
        event_id = "evt_" + secrets.token_hex(8)
        t = now()
        with self.lock, self._conn() as c:
            cur = c.execute(
                """INSERT INTO events (event_id, project_id, conversation_id,
                   job_id, author_id, kind, body, visibility, mentions,
                   created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (event_id, project_id, conversation_id, job_id, author_id,
                 kind, body, visibility, json.dumps(mentions), t))
            seq = cur.lastrowid
            row = c.execute("SELECT * FROM events WHERE seq=?",
                            (seq,)).fetchone()
        return self._row_to_event(row)

    def list_events(self, since=0, limit=100, project_id=None,
                    conversation_id=None, kind=None):
        """Events after seq `since` (exclusive), oldest first, so a client
        polls incrementally and stores next_since. Small payloads only."""
        try:
            since = int(since or 0)
        except (TypeError, ValueError):
            raise ValueError("since must be an integer seq")
        if since < 0:
            raise ValueError("since must be >= 0")
        if kind and kind not in EVENT_KINDS:
            raise ValueError(f"kind must be one of {sorted(EVENT_KINDS)}")
        where, params = ["seq>?"], [since]
        if project_id:
            where.append("project_id=?")
            params.append(validate_project_id(project_id))
        if conversation_id:
            where.append("conversation_id=?")
            params.append(str(conversation_id))
        if kind:
            where.append("kind=?")
            params.append(kind)
        sql = ("SELECT * FROM events WHERE " + " AND ".join(where)
               + " ORDER BY seq ASC LIMIT ?")
        params.append(clamp_limit(limit, default=50, maximum=200))
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        events = [self._row_to_event(r) for r in rows]
        return {"events": events, "count": len(events),
                "next_since": events[-1]["seq"] if events else since}

    def sweep(self):
        """Expiry and lease recovery. Pending past expiry -> dead.
        Claimed/admitted/working with expired lease -> pending, attempts+1,
        or dead at max attempts."""
        t = now()
        with self.lock, self._conn() as c:
            expired = c.execute(
                """SELECT job_id, project_id, conversation_id, title FROM jobs
                   WHERE state='pending' AND expires_at<?""", (t,)).fetchall()
            c.execute(
                """UPDATE jobs SET state='dead', exact_error='expired before claim',
                   updated_at=? WHERE state='pending' AND expires_at<?""", (t, t))
            for r in expired:
                self._dead_letter(c, r, "expired before claim")
            rows = c.execute(
                """SELECT job_id, project_id, conversation_id, title,
                          attempts, max_attempts FROM jobs
                   WHERE state IN ('claimed','admitted','working')
                   AND lease_expires_at IS NOT NULL AND lease_expires_at<?""",
                (t,)).fetchall()
            for r in rows:
                attempts = r["attempts"] + 1
                state = "dead" if attempts >= r["max_attempts"] else "pending"
                c.execute(
                    """UPDATE jobs SET state=?, attempts=?, lease_expires_at=NULL,
                       exact_error='lease expired, reclaimed', updated_at=?
                       WHERE job_id=?""", (state, attempts, t, r["job_id"]))
                if state == "dead":
                    self._dead_letter(c, r, "lease expired, max attempts")

    def _dead_letter(self, c, row, reason):
        """Alert event on transition to dead. Deduped per job."""
        job_id = row["job_id"]
        exists = c.execute(
            "SELECT 1 FROM events WHERE job_id=? AND kind='alert'", (job_id,)).fetchone()
        if exists:
            return
        c.execute(
            """INSERT INTO events (event_id, project_id, conversation_id,
               job_id, author_id, kind, body, visibility, mentions, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("evt_" + secrets.token_hex(8),
             row["project_id"] or DEFAULT_PROJECT_ID, row["conversation_id"],
             job_id, "vm:perihel", "alert",
             f"dead letter: job {job_id} ({row['title']}) is dead: {reason}",
             "project", json.dumps(["muse:cloud"]), now()))

    def assign_job(self, job_id, assignee_id):
        self.require_identity(assignee_id)
        job = self.get_job(job_id)
        if not job:
            return None
        with self.lock, self._conn() as c:
            c.execute("UPDATE jobs SET assignee_id=?, updated_at=? WHERE job_id=?",
                      (assignee_id, now(), job_id))
        self.create_event(
            {"kind": "assignment", "job_id": job_id,
             "body": f"assigned to {assignee_id}: {job['title']}",
             "mentions": [assignee_id]},
            author_prefixes=("vm:",), default_author="vm:perihel")
        return self.get_job(job_id)

    def bid(self, job_id, author_id, body, author_prefixes=None):
        job = self.get_job(job_id)
        if not job:
            return None
        return self.create_event(
            {"kind": "bid", "job_id": job_id,
             "body": body or f"bid from {author_id} for {job['title']}",
             "author_id": author_id, "mentions": [job["author_id"]]},
            author_prefixes=author_prefixes,
            default_author=author_id)

    def capability_cards(self):
        cards = []
        for ident in self.list_identities():
            cards.append({
                "agent_id": ident["agent_id"],
                "display_name": ident["display_name"],
                "kind": ident["kind"], "trust": ident["trust"],
                "presence": ident["presence"], "last_seen": ident["last_seen"],
                "parent_id": ident["parent_id"],
                "capabilities": ident["capabilities"],
                "accepts_assignment": ident["trust"] != "untrusted-output",
                "avatar": ident["avatar"]})
        return cards

    # ---------- egress quota estimate, fail closed ----------
    def _egress_month(self):
        return time.strftime("%Y-%m", time.gmtime(now()))

    def record_egress(self, nbytes):
        with self._egress_lock:
            self._egress_buf += int(nbytes)
            self._egress_reqs += 1
            should_flush = self._egress_buf >= 32768
        if should_flush:
            self._flush_egress()

    def _egress_bases(self):
        """(basis label, denominator bytes) for every alert basis: the
        800MB safety budget (configured budget, 800,000,000 by default)
        and the 1GB Always Free limit."""
        return ((EGRESS_BASIS_BUDGET, max(1, int(self.egress_budget_bytes))),
                (EGRESS_BASIS_FREE, EGRESS_FREE_LIMIT_BYTES))

    def _fire_egress_alerts(self, c, month, used):
        """Fire one alert event per crossed threshold per basis per month.

        Caller must hold self.lock and pass its connection, so the
        egress_alerts row and the relay event land in one transaction.
        INSERT OR IGNORE on the (month, basis, threshold) primary key is
        what makes a simulated/recrossed threshold never refire.
        No Telegram send here: the event body notes notify=deferred and
        the mirror picks the alert up later, post-exam/approval only.
        """
        fired = []
        t = now()
        used = int(used)
        for basis, denom in self._egress_bases():
            for thr in EGRESS_ALERT_THRESHOLDS:
                if used * 100 < thr * denom:
                    continue
                cur = c.execute(
                    """INSERT OR IGNORE INTO egress_alerts
                       (month, basis, threshold, bytes, fired_at)
                       VALUES (?,?,?,?,?)""",
                    (month, basis, thr, used, t))
                if cur.rowcount == 0:
                    continue
                level = "critical" if thr >= 95 else "warn"
                body = (
                    f"egress alert: basis={basis} threshold={thr}% "
                    f"level={level} bytes_used={used} basis_bytes={denom} "
                    f"month={month} notify=deferred no Telegram send in "
                    "relay; mirror picks up alert later post-exam/approval only")
                c.execute(
                    """INSERT INTO events (event_id, project_id,
                       conversation_id, job_id, author_id, kind, body,
                       visibility, mentions, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    ("evt_" + secrets.token_hex(8), DEFAULT_PROJECT_ID,
                     None, None, "vm:perihel", "alert", body, "project",
                     json.dumps(["muse:cloud"]), t))
                fired.append({"month": month, "basis": basis,
                              "threshold": thr, "bytes": used,
                              "fired_at": iso(t), "level": level})
        return fired

    def _check_egress_alerts(self, used=None):
        """Idempotently fire any due alerts for the current month."""
        month = self._egress_month()
        if used is None:
            with self._conn() as c:
                row = c.execute(
                    "SELECT bytes_out FROM egress_month WHERE month=?",
                    (month,)).fetchone()
            used = row["bytes_out"] if row else 0
        with self.lock, self._conn() as c:
            return self._fire_egress_alerts(c, month, used)

    def _flush_egress(self):
        with self._egress_lock:
            if not self._egress_buf and not self._egress_reqs:
                return None
            buf, reqs = self._egress_buf, self._egress_reqs
            self._egress_buf = 0
            self._egress_reqs = 0
        month = self._egress_month()
        with self.lock, self._conn() as c:
            c.execute(
                """INSERT INTO egress_month (month, bytes_out, requests)
                   VALUES (?,?,?) ON CONFLICT(month) DO UPDATE SET
                   bytes_out=bytes_out+excluded.bytes_out,
                   requests=requests+excluded.requests""",
                (month, buf, reqs))
            row = c.execute(
                "SELECT bytes_out FROM egress_month WHERE month=?",
                (month,)).fetchone()
            used = row["bytes_out"] if row else 0
            self._fire_egress_alerts(c, month, used)
        return used

    def egress_status(self):
        self._flush_egress()
        month = self._egress_month()
        with self._conn() as c:
            row = c.execute("SELECT * FROM egress_month WHERE month=?",
                            (month,)).fetchone()
        used = row["bytes_out"] if row else 0
        reqs = row["requests"] if row else 0
        # Check on status too, so bytes landed by any path (direct DB
        # write, restored backup) still fire once. PK dedupes refires.
        self._check_egress_alerts(used)
        with self._conn() as c:
            fired_rows = c.execute(
                """SELECT month, basis, threshold, bytes, fired_at
                   FROM egress_alerts WHERE month=?
                   ORDER BY CASE basis WHEN '800MB' THEN 0
                                       WHEN '1GB' THEN 1 ELSE 2 END,
                            threshold ASC""", (month,)).fetchall()
        thresholds_fired = [
            {"month": r["month"], "basis": r["basis"],
             "threshold": r["threshold"], "bytes": r["bytes"],
             "fired_at": iso(r["fired_at"])} for r in fired_rows]
        fired_by_basis = {EGRESS_BASIS_BUDGET: [], EGRESS_BASIS_FREE: []}
        for entry in thresholds_fired:
            fired_by_basis.setdefault(entry["basis"], []).append(
                entry["threshold"])
        next_thresholds = {}
        for basis in (EGRESS_BASIS_BUDGET, EGRESS_BASIS_FREE):
            done = set(fired_by_basis.get(basis, []))
            next_thresholds[basis] = next(
                (thr for thr in EGRESS_ALERT_THRESHOLDS if thr not in done),
                None)
        budget = max(1, int(self.egress_budget_bytes))
        pct = round(100.0 * used / budget, 2)
        level = "blocked" if pct >= 90 else ("warn" if pct >= 70 else "ok")
        return {"month": month, "bytes_out_estimate": used,
                "requests": reqs, "budget_bytes": budget, "pct": pct,
                "pct_of_1gb": round(100.0 * used / EGRESS_FREE_LIMIT_BYTES, 2),
                "free_limit_bytes": EGRESS_FREE_LIMIT_BYTES,
                "level": level,
                "thresholds": list(EGRESS_ALERT_THRESHOLDS),
                "thresholds_fired": thresholds_fired,
                "thresholds_fired_by_basis": fired_by_basis,
                "next_threshold": next_thresholds[EGRESS_BASIS_BUDGET],
                "next_thresholds": next_thresholds,
                "note": "payload bytes only, estimate; budget set below the "
                        "1 GB Always Free egress allowance; alert events "
                        "fire once per threshold (10..90,95,100) per basis "
                        "per month, notify=deferred (no Telegram in relay)"}

    def status(self):
        """One page health dashboard. Daemon auth over HTTP, local via relayctl."""
        self.sweep()
        t = now()
        with self._conn() as c:
            states = {r["state"]: r["n"] for r in c.execute(
                "SELECT state, COUNT(*) n FROM jobs GROUP BY state")}
            oldest = c.execute(
                """SELECT MIN(created_at) m FROM jobs
                   WHERE state='pending'""").fetchone()["m"]
            approval_waiting = c.execute(
                """SELECT COUNT(*) n FROM jobs WHERE state='pending'
                   AND approval_required=1
                   AND approval_status='pending'""").fetchone()["n"]
            ev = c.execute(
                "SELECT COUNT(*) n, COALESCE(MAX(seq),0) mx FROM events").fetchone()
            dead_alerts = c.execute(
                "SELECT COUNT(*) n FROM events WHERE kind='alert'").fetchone()["n"]
        daemon = self.daemon_status()
        sizes = {}
        for suffix in ("", "-wal", "-shm"):
            try:
                sizes["db" + (suffix or "") + "_bytes"] = os.path.getsize(
                    self.db_path + suffix)
            except OSError:
                sizes["db" + (suffix or "") + "_bytes"] = 0
        return {
            "ok": True, "service": "agent-relay", "version": VERSION,
            "server_time": iso(t),
            "daemon": {"paired": daemon["paired"], "machine": daemon["machine"],
                       "fresh": self.heartbeat_fresh(),
                       "last_heartbeat": daemon["last_heartbeat"],
                       "busy": bool(daemon["busy"]),
                       "opencode_running": bool(daemon["opencode_running"]),
                       "known_conversations": len(daemon["known_conversations"]),
                       "daemons": daemon.get("daemons", [])},
            "jobs": {"by_state": states, "pending": states.get("pending", 0),
                     "dead": states.get("dead", 0),
                     "approval_waiting": approval_waiting,
                     "oldest_pending_age_seconds":
                         int(t - oldest) if oldest else None},
            "events": {"count": ev["n"], "next_seq": ev["mx"] + 1,
                       "dead_letter_alerts": dead_alerts},
            "identities": len(self.list_identities()),
            "egress": self.egress_status(),
            "storage": sizes,
            "caps": {"max_body": MAX_BODY, "max_instruction": MAX_INSTRUCTION,
                     "max_event_body": MAX_EVENT_BODY,
                     "max_final_text": MAX_FINAL_TEXT},
        }

    def backup_db(self, out_path):
        if os.path.abspath(out_path) == os.path.abspath(self.db_path):
            raise ValueError("backup path must differ from live db")
        src = sqlite3.connect(self.db_path)
        try:
            dst = sqlite3.connect(out_path)
            try:
                src.backup(dst)
                integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
                jobs = dst.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                events = dst.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            finally:
                dst.close()
        finally:
            src.close()
        os.chmod(out_path, 0o600)
        return {"backup": out_path, "bytes": os.path.getsize(out_path),
                "integrity": integrity, "jobs": jobs, "events": events}

    def restore_test(self, src_path, dest_path, overwrite=False):
        """Restore src into a temp dest and verify. Never touches live db."""
        if os.path.realpath(dest_path) == os.path.realpath(self.db_path):
            raise ValueError("restore-test dest must not be the live db")
        if not os.path.exists(src_path):
            raise ValueError(f"backup not found: {src_path}")
        if os.path.exists(dest_path) and not overwrite:
            raise ValueError("restore-test dest exists, pass overwrite=True to replace")
        if overwrite:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(dest_path + suffix)
                except OSError:
                    pass
        try:
            src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
            try:
                src_jobs = src.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                src_events = src.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                dst = sqlite3.connect(dest_path)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            # Open restored copy directly; no Relay(dest) (its status sweep
            # would mutate the restored copy).
            restored = sqlite3.connect(dest_path)
            try:
                integrity = restored.execute(
                    "PRAGMA integrity_check").fetchone()[0]
                jobs = restored.execute(
                    "SELECT COUNT(*) FROM jobs").fetchone()[0]
                events = restored.execute(
                    "SELECT COUNT(*) FROM events").fetchone()[0]
                row = restored.execute(
                    "SELECT paired_at FROM daemon WHERE id=1").fetchone()
                daemon_paired = bool(row and row[0])
            finally:
                restored.close()
        except sqlite3.DatabaseError as e:
            raise ValueError(f"restore-test failed: {e}") from e
        if integrity != "ok":
            raise ValueError(f"restore-test integrity_check failed: {integrity}")
        if jobs != src_jobs or events != src_events:
            raise ValueError(
                "restore-test count mismatch: "
                f"source jobs={src_jobs} events={src_events} "
                f"restored jobs={jobs} events={events}")
        return {"restored_to": dest_path, "integrity": integrity,
                "jobs": jobs, "events": events,
                "daemon_paired": daemon_paired,
                "version": VERSION}

    def maintenance(self):
        before = {suf: (os.path.getsize(self.db_path + suf)
                        if os.path.exists(self.db_path + suf) else 0)
                  for suf in ("", "-wal")}
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.isolation_level = None
        try:
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            conn.execute("PRAGMA optimize")
            conn.execute("VACUUM")
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        after = {suf: (os.path.getsize(self.db_path + suf)
                       if os.path.exists(self.db_path + suf) else 0)
                 for suf in ("", "-wal")}
        return {"checkpoint": list(checkpoint), "integrity": integrity,
                "db_bytes_before": before[""], "db_bytes_after": after[""],
                "wal_bytes_before": before["-wal"],
                "wal_bytes_after": after["-wal"]}

    def rotate_token(self, new_token, daemon_agent=None, agent_id=None):
        """Daemon-authenticated rotation: old token stops working at once.

        Only the calling daemon's token rotates; a local rotation also
        updates the legacy row so check_daemon_token stays consistent.
        """
        if not new_token or len(new_token) < 32:
            raise ValueError("new token of at least 32 chars required")
        agent = str(daemon_agent or agent_id or "local:opencode:general")
        digest = sha(new_token)
        with self.lock, self._conn() as c:
            token_row = c.execute(
                "SELECT token_hash FROM daemon_tokens WHERE agent_id=?",
                (agent,)).fetchone()
            legacy = c.execute(
                "SELECT token_hash FROM daemon WHERE id=1").fetchone()
            is_local = agent.startswith("local:")
            if token_row and token_row["token_hash"]:
                c.execute(
                    "UPDATE daemon_tokens SET token_hash=? WHERE agent_id=?",
                    (digest, agent))
                if is_local:
                    c.execute("UPDATE daemon SET token_hash=? WHERE id=1",
                              (digest,))
            elif is_local and legacy and legacy["token_hash"]:
                c.execute("UPDATE daemon SET token_hash=? WHERE id=1",
                          (digest,))
                c.execute(
                    """INSERT INTO daemon_tokens
                       (agent_id, token_hash, machine, paired_at, last_heartbeat)
                       VALUES (?,?,NULL,NULL,NULL)
                       ON CONFLICT(agent_id) DO UPDATE SET
                       token_hash=excluded.token_hash""",
                    (agent, digest))
            else:
                raise PermissionError("daemon not paired")
        return {"rotated": True, "agent_id": agent}

    def approve_job(self, job_id):
        with self.lock, self._conn() as c:
            row = c.execute(
                "SELECT state, approval_status FROM jobs WHERE job_id=?",
                (job_id,)).fetchone()
            if row is None:
                return None
            if row["approval_status"] != "pending" or row["state"] != "pending":
                raise ValueError(
                    "cannot approve job with state "
                    f"{row['state']} and approval_status {row['approval_status']}")
            c.execute(
                "UPDATE jobs SET approval_status='approved', updated_at=? WHERE job_id=?",
                (now(), job_id))
        job = self.get_job(job_id)
        if job and job["approval_required"]:
            self.create_event(
                {"kind": "approval", "job_id": job_id,
                 "body": f"approved: {job['title']}",
                 "mentions": [job["assignee_id"] or "local:opencode:general"]},
                author_prefixes=("vm:",), default_author="vm:perihel")
        return job

    def reject_job(self, job_id, reason="approval rejected"):
        scan_secrets(reason or "", "reason")
        with self.lock, self._conn() as c:
            cur = c.execute(
                """UPDATE jobs SET approval_status='rejected',
                   state='cancelled', exact_error=?, updated_at=?
                   WHERE job_id=? AND state='pending'""",
                (reason, now(), job_id))
            if cur.rowcount == 0:
                return None
        job = self.get_job(job_id)
        if job:
            self.create_event(
                {"kind": "approval", "job_id": job_id,
                 "body": f"rejected: {job['title']}: {reason or 'approval rejected'}",
                 "mentions": [job["assignee_id"] or "local:opencode:general"]},
                author_prefixes=("vm:",), default_author="vm:perihel")
        return job

    def cancel_job(self, job_id, reason="cancelled by muse"):
        scan_secrets(reason or "", "reason")
        with self.lock, self._conn() as c:
            cur = c.execute(
                """UPDATE jobs SET state='cancelled', exact_error=?, updated_at=?
                   WHERE job_id=? AND state NOT IN ('done','dead','cancelled')""",
                (reason, now(), job_id))
            if cur.rowcount == 0:
                return None
        return self.get_job(job_id)

    # ---------- pairing and daemon auth ----------
    def make_pairing_code(self, ttl_minutes=30):
        code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
        t = now()
        with self.lock, self._conn() as c:
            c.execute("DELETE FROM pairing WHERE used=1 OR expires_at<?", (t,))
            c.execute(
                "INSERT INTO pairing (code_hash, expires_at, used, created_at) VALUES (?,?,0,?)",
                (sha(code), t + ttl_minutes * 60, t))
        return code, t + ttl_minutes * 60

    def pair(self, code, token, machine, agent_id="local:opencode:general"):
        if not code or not token or len(token) < 32:
            raise ValueError("code and a daemon token of at least 32 chars required")
        agent_id = str(agent_id or "local:opencode:general").strip()
        if not AGENT_ID_RE.fullmatch(agent_id) \
                or agent_id == "muse:cloud" \
                or agent_id.startswith("human:") \
                or not (agent_id.startswith("local:")
                        or agent_id.startswith("muse:vm:")
                        or agent_id.startswith("vm:")):
            raise ValueError(
                "agent_id must start with local:, muse:vm:, or vm: "
                "and must not be human:* or muse:cloud")
        t = now()
        digest = sha(token)
        with self.lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM pairing WHERE code_hash=?", (sha(code.strip().upper()),)).fetchone()
            if not row or row["used"] or row["expires_at"] < t:
                raise PermissionError("pairing code invalid, used, or expired")
            c.execute("UPDATE pairing SET used=1 WHERE code_hash=?", (row["code_hash"],))
            c.execute(
                """INSERT INTO daemon_tokens
                   (agent_id, token_hash, machine, paired_at, last_heartbeat)
                   VALUES (?,?,?,?,NULL)
                   ON CONFLICT(agent_id) DO UPDATE SET
                   token_hash=excluded.token_hash, machine=excluded.machine,
                   paired_at=excluded.paired_at""",
                (agent_id, digest, machine, t))
            if agent_id.startswith("local:"):
                c.execute(
                    """UPDATE daemon SET token_hash=?, machine=?, paired_at=? WHERE id=1""",
                    (digest, machine, t))
        return {"paired": True, "machine": machine, "agent_id": agent_id}

    def check_daemon_token(self, token):
        """Return the daemon agent_id for a valid token, else None.

        Truthiness-compatible with the old boolean check. daemon_tokens
        rows win; the legacy single-token row maps to the local daemon.
        """
        if not token:
            return None
        digest = sha(token)
        with self._conn() as c:
            rows = c.execute(
                "SELECT agent_id, token_hash FROM daemon_tokens "
                "WHERE token_hash IS NOT NULL").fetchall()
            for row in rows:
                if hmac.compare_digest(row["token_hash"], digest):
                    return row["agent_id"]
            row = c.execute("SELECT token_hash FROM daemon WHERE id=1").fetchone()
        if row and row["token_hash"] \
                and hmac.compare_digest(row["token_hash"], digest):
            return "local:opencode:general"
        return None

    def heartbeat(self, spec, daemon_agent="local:opencode:general"):
        daemon_agent = str(daemon_agent or "local:opencode:general")
        prefix = daemon_namespace_prefix(daemon_agent)
        is_local = daemon_agent.startswith("local:")
        t = now()
        known_in = spec.get("known_conversations") or []
        scan_secrets(spec.get("machine") or "", "machine")
        scan_secrets(spec.get("general_folder") or "", "general_folder")
        for k in known_in:
            if isinstance(k, dict):
                scan_secrets(k.get("title") or "", "conversation title")
                scan_secrets(k.get("folder") or "", "conversation folder")
        folders_rejected = []
        validated_general_folder = spec.get("general_folder")
        if spec.get("general_folder") is not None:
            try:
                validated_general_folder = validate_folder(
                    spec.get("general_folder"))
            except ValueError as e:
                folders_rejected.append(f"invalid general_folder: {e}")
                validated_general_folder = None
        validated_conv_folders = {}
        invalid_conv_ids = set()
        for k in known_in:
            if not isinstance(k, dict) or not k.get("conversation_id"):
                continue
            cid = k.get("conversation_id")
            if k.get("folder") is None:
                validated_conv_folders[cid] = None
                continue
            try:
                validated_conv_folders[cid] = validate_folder(k.get("folder"))
            except ValueError as e:
                folders_rejected.append(
                    f"invalid folder for conversation {cid}: {e}")
                invalid_conv_ids.add(cid)
        with self.lock, self._conn() as c:
            c.execute(
                """UPDATE daemon_tokens SET last_heartbeat=?
                   WHERE agent_id=?""", (t, daemon_agent))
            if is_local:
                c.execute(
                    """UPDATE daemon SET machine=COALESCE(?,machine),
                       opencode_running=?, general_session_id=?, general_folder=?,
                       busy=?, last_heartbeat=? WHERE id=1""",
                    (spec.get("machine"), int(bool(spec.get("opencode_running"))),
                     spec.get("general_session_id"), validated_general_folder,
                     int(bool(spec.get("busy"))), t))
            # lease heartbeat: extend active jobs while daemon is alive
            c.execute(
                """UPDATE jobs SET lease_expires_at=?, updated_at=?
                   WHERE state IN ('claimed','admitted','working')""",
                (t + LEASE_SECONDS, t))
            known = spec.get("known_conversations") or []
            if is_local:
                for k in known:
                    cid = k.get("conversation_id")
                    if not cid or cid in invalid_conv_ids:
                        continue
                    c.execute(
                        """INSERT INTO daemon_conversations
                           (conversation_id, session_id, folder, title, last_used)
                           VALUES (?,?,?,?,?)
                           ON CONFLICT(conversation_id) DO UPDATE SET
                           session_id=excluded.session_id, folder=excluded.folder,
                           title=excluded.title, last_used=excluded.last_used""",
                        (cid, k.get("session_id"),
                         validated_conv_folders.get(cid, k.get("folder")),
                         k.get("title"), k.get("last_used") or t))
            pending = c.execute(
                "SELECT COUNT(*) n FROM jobs WHERE state='pending'").fetchone()["n"]
            # Identity registry: a daemon may only register identities in
            # its own namespace (local:* / muse:vm:* / vm:*), never human:*
            # or muse:cloud. Author is stamped by channel. Trust is capped
            # at trusted-agent (owner is downgraded).
            upserted, rejected = [], list(folders_rejected)
            presence = "offline"
            if spec.get("opencode_running"):
                presence = "busy" if spec.get("busy") else "idle"
            if is_local:
                general = self.get_identity("local:opencode:general") or {}
                try:
                    self.upsert_identity({
                        "agent_id": "local:opencode:general",
                        "display_name": general.get("display_name", "OpenCode general"),
                        "kind": "agent", "symbol": general.get("symbol", "OC"),
                        "avatar_seed": "local:opencode:general",
                        "color": general.get("color", "#059669"),
                        "harness": "opencode",
                        "device": spec.get("machine") or general.get("device"),
                        "trust": "trusted-agent",
                        "capabilities": general.get("capabilities", []),
                        "presence": presence}, conn=c, heartbeat_at=t)
                    upserted.append("local:opencode:general")
                except ValueError as e:
                    rejected.append(str(e))
                for k in known:
                    cid = k.get("conversation_id")
                    if not cid or cid in invalid_conv_ids:
                        continue
                    aid = f"local:opencode:{cid}"
                    try:
                        self.upsert_identity({
                            "agent_id": aid,
                            "display_name": k.get("title") or cid,
                            "kind": "conversation", "symbol": "OC",
                            "avatar_seed": aid, "color": "#059669",
                            "parent_id": "local:opencode:general",
                            "harness": "opencode",
                            "device": spec.get("machine"),
                            "trust": "trusted-agent",
                            "capabilities": ["code", "build", "test"],
                            "presence": presence}, conn=c, heartbeat_at=t)
                        upserted.append(aid)
                    except ValueError as e:
                        rejected.append(str(e))
            else:
                # Non-local daemon: register its own identity presence.
                # display_name etc. are optional in spec.identity.
                raw = spec.get("identity")
                raw = dict(raw) if isinstance(raw, dict) else {}
                existing = self.get_identity(daemon_agent) or {}
                merged = {}
                for key in ("display_name", "kind", "symbol", "avatar_seed",
                            "color", "parent_id", "harness", "device",
                            "trust", "capabilities"):
                    if existing.get(key) is not None:
                        merged[key] = existing.get(key)
                for key, val in raw.items():
                    if val is not None:
                        merged[key] = val
                merged["agent_id"] = daemon_agent
                merged.setdefault("kind", "agent")
                if merged.get("trust") in (None, "owner"):
                    merged["trust"] = "trusted-agent"
                if not merged.get("device"):
                    merged["device"] = spec.get("machine")
                if not raw.get("presence"):
                    merged["presence"] = presence
                merged.pop("avatar", None)
                merged.pop("last_seen", None)
                try:
                    self.upsert_identity(merged, conn=c, heartbeat_at=t)
                    upserted.append(daemon_agent)
                except ValueError as e:
                    rejected.append(str(e))
            for ident in spec.get("identities") or []:
                aid = str((ident or {}).get("agent_id") or "")
                if prefix is None or not aid.startswith(prefix) \
                        or aid == "muse:cloud" or aid.startswith("human:"):
                    rejected.append(f"daemon may not register identity: {aid}")
                    continue
                try:
                    # daemon-registered identities capped at trusted-agent
                    spec_i = dict(ident)
                    if spec_i.get("trust") == "owner":
                        spec_i["trust"] = "trusted-agent"
                    self.upsert_identity(spec_i, conn=c, heartbeat_at=t)
                    upserted.append(aid)
                except ValueError as e:
                    rejected.append(str(e))
        try:
            if os.path.getsize(self.db_path + "-wal") > 4 * 1024 * 1024:
                with self._conn() as c2:
                    c2.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except OSError:
            pass
        return {"ok": True, "version": VERSION, "server_time": iso(t),
                "pending": pending,
                "lease_seconds": LEASE_SECONDS,
                "daemon_agent": daemon_agent,
                "agent_id": daemon_agent,
                "identities_upserted": list(dict.fromkeys(upserted)),
                "identities_rejected": rejected,
                "folders_rejected": folders_rejected,
                "rejected": rejected}

    def daemon_status(self):
        with self._conn() as c:
            row = dict(c.execute("SELECT * FROM daemon WHERE id=1").fetchone())
            convs = [dict(r) for r in c.execute(
                "SELECT * FROM daemon_conversations ORDER BY last_used DESC").fetchall()]
            daemons = [dict(r) for r in c.execute(
                "SELECT agent_id, machine, paired_at, last_heartbeat "
                "FROM daemon_tokens ORDER BY agent_id").fetchall()]
        row.pop("token_hash", None)
        row["paired"] = bool(row.get("paired_at"))
        row["last_heartbeat"] = iso(row["last_heartbeat"])
        row["paired_at"] = iso(row["paired_at"])
        for cv in convs:
            cv["last_used"] = iso(cv["last_used"])
        row["known_conversations"] = convs
        for d in daemons:
            d["paired_at"] = iso(d["paired_at"])
            d["last_heartbeat"] = iso(d["last_heartbeat"])
            d["paired"] = bool(d["paired_at"])
        row["daemons"] = daemons
        return row

    def heartbeat_fresh(self, agent_id=None):
        """Fresh if the legacy daemon heartbeat is fresh, or (v5) the
        named daemon's daemon_tokens heartbeat is fresh."""
        t = now()
        with self._conn() as c:
            if agent_id:
                row = c.execute(
                    "SELECT last_heartbeat FROM daemon_tokens WHERE agent_id=?",
                    (agent_id,)).fetchone()
                if row and row["last_heartbeat"] \
                        and t - row["last_heartbeat"] <= HEARTBEAT_FRESH_SECONDS:
                    return True
            row = c.execute("SELECT last_heartbeat FROM daemon WHERE id=1").fetchone()
        return bool(row and row["last_heartbeat"]
                    and t - row["last_heartbeat"] <= HEARTBEAT_FRESH_SECONDS)

    # ---------- claim / admitted / release / result ----------
    def claim_once(self, agent_id=None):
        self.sweep()
        if not self.heartbeat_fresh(agent_id):
            return None, "heartbeat_stale"
        t = now()
        agent = str(agent_id or "")
        with self.lock, self._conn() as c:
            # Direct assignment: the local daemon claims unassigned and
            # local:* jobs (unchanged). A non-local daemon (muse:vm:*,
            # vm:*) may only claim jobs assigned exactly to itself.
            # With no agent (legacy direct calls) keep the local rule.
            if agent and not agent.startswith("local:"):
                cond = "assignee_id=?"
                params = (agent,)
            else:
                cond = ("(assignee_id IS NULL OR assignee_id LIKE 'local:%' "
                        "OR assignee_id=?)")
                params = (agent,)
            row = c.execute(
                f"""SELECT * FROM jobs WHERE state='pending' AND expires_at>?
                   AND (approval_required=0 OR approval_status='approved')
                   AND {cond}
                   ORDER BY seq ASC LIMIT 1""", (t,) + params).fetchone()
            if not row:
                return None, "empty"
            c.execute(
                """UPDATE jobs SET state='claimed', lease_expires_at=?, updated_at=?
                   WHERE job_id=? AND state='pending'""",
                (t + LEASE_SECONDS, t, row["job_id"]))
            if c.execute("SELECT changes()").fetchone()[0] == 0:
                return None, "empty"
            conv = c.execute(
                "SELECT * FROM daemon_conversations WHERE conversation_id=?",
                (row["conversation_id"],)).fetchone()
        job = self.get_job(row["job_id"])
        job["routing"] = {
            "known_conversation": bool(conv),
            "session_id": conv["session_id"] if conv else None,
            "registered_folder": conv["folder"] if conv else None,
            "registered_title": conv["title"] if conv else None,
        }
        return job, "claimed"

    def claim_long_poll(self, wait_seconds, agent_id=None):
        deadline = now() + max(0, min(wait_seconds, 25))
        while True:
            job, why = self.claim_once(agent_id=agent_id)
            if job or why == "heartbeat_stale":
                return job, why
            if now() >= deadline:
                return None, "empty"
            time.sleep(0.4)

    def admitted(self, job_id, admission_id):
        if not admission_id:
            raise ValueError("admission_id required")
        t = now()
        with self.lock, self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                return None
            if row["state"] in TERMINAL_STATES:
                raise ValueError(f"cannot admit job in state {row['state']}")
            if row["approval_required"] and row["approval_status"] != "approved":
                raise ValueError("cannot admit job: approval required and not approved")
            if row["state"] in ("admitted", "working") \
                    and row["admission_id"] == admission_id:
                pass  # idempotent re-admit
            elif row["state"] not in ("claimed", "pending"):
                raise ValueError(f"cannot admit job in state {row['state']}")
            else:
                c.execute(
                    """UPDATE jobs SET state='admitted', admission_id=?,
                       lease_expires_at=?, updated_at=? WHERE job_id=?""",
                    (admission_id, t + LEASE_SECONDS, t, job_id))
        return self.get_job(job_id)

    def release(self, job_id, exact_error):
        scan_secrets(exact_error or "", "exact_error")
        t = now()
        with self.lock, self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                return None
            if row["state"] in TERMINAL_STATES:
                raise ValueError(f"cannot release job in state {row['state']}")
            attempts = row["attempts"] + 1
            state = "dead" if attempts >= row["max_attempts"] else "pending"
            c.execute(
                """UPDATE jobs SET state=?, attempts=?, lease_expires_at=NULL,
                   exact_error=?, updated_at=? WHERE job_id=?""",
                (state, attempts, exact_error or "released", t, job_id))
            if state == "dead":
                self._dead_letter(c, row, exact_error or "released, max attempts")
        return self.get_job(job_id)

    def result(self, job_id, spec, daemon_agent=None, agent_id=None):
        status = spec.get("status")
        if status not in ("done", "input_required", "failed"):
            raise ValueError("result status must be done, input_required, or failed")
        job = self.get_job(job_id)
        if not job:
            return None
        if job["state"] in TERMINAL_STATES:
            raise ValueError(f"cannot report result for job in state {job['state']}")
        if job["approval_required"] and job["approval_status"] != "approved":
            raise ValueError("cannot report result: approval required and not approved")
        if len(spec.get("final_text") or "") > MAX_FINAL_TEXT:
            raise ValueError("final_text too large, use an artifact link")
        scan_secrets(spec.get("final_text") or "", "final_text")
        scan_secrets(spec.get("exact_error") or "", "exact_error")
        scan_secrets(spec.get("files_changed") or [], "files_changed")
        scan_secrets(spec.get("tests_run") or [], "tests_run")
        scan_secrets(spec.get("artifact_links") or [], "artifact_links")
        scan_secrets(spec.get("next_step") or "", "next_step")
        scan_secrets(spec.get("session_id") or "", "session_id")
        resolved = str(daemon_agent or agent_id or "")
        if resolved:
            # Result author must match the daemon's namespace; the
            # default author is the daemon itself.
            prefix = daemon_namespace_prefix(resolved)
            author_id = spec.get("author_id") or resolved
            if prefix:
                if not str(author_id).startswith(prefix):
                    raise PermissionError(
                        f"daemon {resolved} may only report results as "
                        f"{prefix}* identities, not {author_id}")
            elif author_id != resolved:
                raise PermissionError(
                    f"daemon {resolved} may only report results as itself, "
                    f"not {author_id}")
        else:
            author_id = spec.get("author_id") or "local:opencode:general"
        author = self.require_identity(author_id)
        envelope = {
            "author_id": author_id,
            "author": author,
            "job_id": job_id,
            "project_id": job.get("project_id") or DEFAULT_PROJECT_ID,
            "conversation_id": job["conversation_id"],
            "folder": job["folder"],
            "session_id": spec.get("session_id"),
            "status": status,
            "admission_id": spec.get("admission_id") or job["admission_id"],
            "final_text": spec.get("final_text") or "",
            "files_changed": spec.get("files_changed") or [],
            "tests_run": spec.get("tests_run") or [],
            "exact_error": spec.get("exact_error"),
            "artifact_links": spec.get("artifact_links") or [],
            "next_step": spec.get("next_step"),
            "reported_at": iso(now()),
        }
        if status == "failed":
            released = self.release(job_id, envelope["exact_error"] or "failed")
            with self.lock, self._conn() as c:
                c.execute("UPDATE jobs SET result_json=? WHERE job_id=?",
                          (json.dumps(envelope), job_id))
            return self.get_job(job_id)
        t = now()
        with self.lock, self._conn() as c:
            c.execute(
                """UPDATE jobs SET state=?, result_json=?, exact_error=?,
                   admission_id=COALESCE(?, admission_id), lease_expires_at=NULL,
                   updated_at=? WHERE job_id=?""",
                (status, json.dumps(envelope), envelope["exact_error"],
                  envelope["admission_id"], t, job_id))
            if envelope["session_id"] \
                    and (not resolved or resolved.startswith("local:")):
                c.execute(
                    """INSERT INTO daemon_conversations
                       (conversation_id, session_id, folder, title, last_used)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(conversation_id) DO UPDATE SET
                       session_id=excluded.session_id, folder=excluded.folder,
                       last_used=excluded.last_used""",
                    (job["conversation_id"], envelope["session_id"],
                     job["folder"], job["title"], t))
        return self.get_job(job_id)


# ---------- HTTP ----------
def make_handler(relay):
    # Per (client, path) rate limit. Legit daemon traffic is a few requests
    # per minute per path; a tight retry loop gets 429 instead of burning
    # CPU, journal space, and egress. Buckets are per path so a flood on a
    # wrong path cannot starve heartbeat or claim.
    hits = collections.defaultdict(collections.deque)
    hits_lock = threading.Lock()

    def rate_limited(client, path):
        t = now()
        with hits_lock:
            q = hits[(client, path)]
            while q and q[0] < t - 60:
                q.popleft()
            if len(q) >= 300:
                return True
            q.append(t)
            return False

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        def _send(self, code, obj, etag=False):
            body = json.dumps(obj, separators=(",", ":")).encode()
            if etag and code == 200:
                tag = '"' + hashlib.sha256(body).hexdigest()[:24] + '"'
                if self.headers.get("If-None-Match") == tag:
                    # Account before releasing the response: a client can
                    # observe the 304 as soon as headers are written.
                    if self.headers.get("X-Forwarded-For") or \
                            self.client_address[0] not in ("127.0.0.1", "::1"):
                        relay.record_egress(512)
                    self.send_response(304)
                    self.send_header("ETag", tag)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            else:
                tag = None
            encoding = None
            if len(body) > 1024 and "gzip" in (
                    self.headers.get("Accept-Encoding") or ""):
                body = gzip.compress(body, compresslevel=6)
                encoding = "gzip"
            # Count the estimated payload before it can be observed by the
            # client, avoiding a race in status reads immediately after GET.
            if self.headers.get("X-Forwarded-For") or \
                    self.client_address[0] not in ("127.0.0.1", "::1"):
                relay.record_egress(len(body))
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if encoding:
                self.send_header("Content-Encoding", encoding)
            if tag:
                self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("body too large")
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw or b"{}")

        def _daemon_auth(self):
            auth = self.headers.get("Authorization") or ""
            token = auth[7:] if auth.startswith("Bearer ") else ""
            return relay.check_daemon_token(token)

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            if rate_limited(self.client_address[0], path):
                return self._send(429, {"error": "rate limited, back off"})
            try:
                if path == "/relay/health":
                    return self._send(200, {"ok": True, "service": "agent-relay",
                                            "version": VERSION})
                if path in ("/relay/identities", "/relay/jobs",
                            "/relay/projects", "/relay/events",
                            "/relay/status", "/relay/capabilities") or \
                        re.fullmatch(r"/relay/jobs/([^/]+)", path):
                    if not self._daemon_auth():
                        return self._send(401, {"error": "daemon token rejected"})
                else:
                    return self._send(404, {"error": "not found"})
                if path == "/relay/status":
                    return self._send(200, relay.status())
                if relay.egress_status()["level"] == "blocked":
                    return self._send(429, {
                        "error": "egress budget 90% reached, bulk reads "
                                 "paused until next month; heartbeat, "
                                 "claim and result still work",
                        "egress": relay.egress_status()})
                if path == "/relay/capabilities":
                    return self._send(200, {"capabilities":
                                            relay.capability_cards()},
                                      etag=True)
                if path == "/relay/identities":
                    return self._send(200, {"identities": relay.list_identities()},
                                      etag=True)
                if path == "/relay/jobs":
                    jobs = relay.list_jobs(
                        state=q.get("state") or q.get("status"),
                        limit=q.get("limit") or 50,
                        project_id=q.get("project_id"),
                        conversation_id=q.get("conversation_id"),
                        assignee_id=q.get("assignee_id"),
                        parent_job_id=q.get("parent_job_id"))
                    return self._send(200, {"jobs": jobs, "count": len(jobs)}, etag=True)
                if path == "/relay/projects":
                    projects = relay.list_projects()
                    return self._send(200, {"projects": projects,
                                            "count": len(projects)}, etag=True)
                if path == "/relay/events":
                    return self._send(200, relay.list_events(
                        since=q.get("since") or q.get("since_seq") or 0,
                        limit=q.get("limit") or 100,
                        project_id=q.get("project_id"),
                        conversation_id=q.get("conversation_id"),
                        kind=q.get("kind")), etag=True)
                m = re.fullmatch(r"/relay/jobs/([^/]+)", path)
                job = relay.get_job(m.group(1))
                if not job:
                    return self._send(404, {"error": "job not found"})
                return self._send(200, job)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": str(e)})

        def do_POST(self):
            path = urlparse(self.path).path.rstrip("/") or "/"
            if rate_limited(self.client_address[0], path):
                return self._send(429, {"error": "rate limited, back off"})
            try:
                spec = self._body()
                if path == "/relay/pair":
                    try:
                        out = relay.pair(spec.get("code"), spec.get("token"),
                                         spec.get("machine"),
                                         agent_id=spec.get("agent_id")
                                         or "local:opencode:general")
                    except PermissionError as e:
                        return self._send(403, {"error": str(e)})
                    return self._send(200, out)
                daemon_agent = self._daemon_auth()
                if not daemon_agent:
                    return self._send(401, {"error": "daemon token rejected"})
                author_prefixes = daemon_author_prefixes(daemon_agent)
                if path == "/relay/daemon/heartbeat":
                    return self._send(200, relay.heartbeat(
                        spec, daemon_agent=daemon_agent))
                if path == "/relay/daemon/rotate-token":
                    return self._send(200, relay.rotate_token(
                        spec.get("new_token"), daemon_agent=daemon_agent))
                if path == "/relay/daemon/claim":
                    # The authenticated daemon identity claims, never a
                    # client-asserted agent_id.
                    job, why = relay.claim_long_poll(
                        float(spec.get("wait_seconds") or 20),
                        agent_id=daemon_agent)
                    if job:
                        return self._send(200, {"job": job})
                    return self._send(200, {"job": None, "reason": why})
                # Fail closed at >=95% of the 800MB budget (and at 100%):
                # nonessential event/bid POSTs are blocked with egress
                # info. Exempt event kinds alert/approval/status pass, and
                # daemon heartbeat/claim/result above/below stay essential.
                mb = re.fullmatch(r"/relay/jobs/([^/]+)/bid", path)
                egress = relay.egress_status()
                if egress["pct"] >= EGRESS_POST_BLOCK_PCT:
                    event_kind = str(spec.get("kind") or "")
                    if mb or (path == "/relay/events"
                              and event_kind not in EGRESS_EXEMPT_EVENT_KINDS):
                        return self._send(429, {
                            "error": "egress budget 95% reached, "
                                     "nonessential POST events/bids blocked "
                                     "until below 95% or next month; "
                                     "alert/approval/status events and "
                                     "daemon heartbeat/claim/result still "
                                     "work",
                            "egress": egress})
                if path == "/relay/events":
                    # Daemon channel speaks only within its own namespace.
                    event = relay.create_event(
                        spec, author_prefixes=author_prefixes,
                        default_author=daemon_agent)
                    return self._send(201, event)
                if mb:
                    ev = relay.bid(
                        mb.group(1),
                        spec.get("author_id") or daemon_agent,
                        spec.get("body") or "",
                        author_prefixes=author_prefixes)
                    if not ev:
                        return self._send(404, {"error": "job not found"})
                    return self._send(201, ev)
                m = re.fullmatch(r"/relay/jobs/([^/]+)/(admitted|release|result)", path)
                if m:
                    job_id, action = m.group(1), m.group(2)
                    if action == "admitted":
                        job = relay.admitted(job_id, spec.get("admission_id"))
                    elif action == "release":
                        job = relay.release(job_id, spec.get("exact_error"))
                    else:
                        job = relay.result(job_id, spec,
                                           daemon_agent=daemon_agent)
                    if not job:
                        return self._send(404, {"error": "job not found"})
                    return self._send(200, job)
                return self._send(404, {"error": "not found"})
            except PermissionError as e:
                return self._send(403, {"error": str(e)})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(500, {"error": str(e)})

    return Handler


def serve(db_path, host, port):
    relay = Relay(db_path)
    server = ThreadingHTTPServer((host, port), make_handler(relay))
    print(f"agent-relay listening on {host}:{port}, db {db_path}", flush=True)
    server.serve_forever()


# ---------- relayctl, Muse side over SSH ----------
def relayctl(argv):
    p = argparse.ArgumentParser(prog="relayctl")
    p.add_argument("--db", default=os.environ.get("RELAY_DB", "/opt/agent-relay/relay.db"))
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("create")
    c.add_argument("--title", required=True)
    c.add_argument("--instruction", required=True)
    c.add_argument("--folder", default=".")
    c.add_argument("--conversation-id")
    c.add_argument("--session-mode", default="new", choices=sorted(SESSION_MODES))
    c.add_argument("--type", default="task", choices=sorted(JOB_TYPES))
    c.add_argument("--create-folder", action="store_true")
    c.add_argument("--allow-write", action="store_true")
    c.add_argument("--allow-network", action="store_true")
    c.add_argument("--approval-required", action="store_true")
    c.add_argument("--author-id", default="muse:cloud")
    c.add_argument("--project-id", default=DEFAULT_PROJECT_ID)
    c.add_argument("--assignee-id")
    c.add_argument("--parent-job-id")

    ls = sub.add_parser("list")
    ls.add_argument("--state")
    ls.add_argument("--limit", type=int, default=20)
    ls.add_argument("--project-id")
    ls.add_argument("--conversation-id")
    ls.add_argument("--assignee-id")
    ls.add_argument("--parent-job-id")

    sub.add_parser("projects")

    ev = sub.add_parser("event")
    ev_sub = ev.add_subparsers(dest="event_cmd", required=True)
    ec = ev_sub.add_parser("create")
    ec.add_argument("--kind", default="broadcast", choices=sorted(EVENT_KINDS))
    ec.add_argument("--body", required=True)
    ec.add_argument("--project-id", default=DEFAULT_PROJECT_ID)
    ec.add_argument("--conversation-id")
    ec.add_argument("--job-id")
    ec.add_argument("--visibility", default="project",
                    choices=sorted(EVENT_VISIBILITIES))
    ec.add_argument("--mentions", default="",
                    help="comma separated agent_ids, required for ping")
    ec.add_argument("--author-id", default="muse:cloud")
    el = ev_sub.add_parser("list")
    el.add_argument("--since", type=int, default=0)
    el.add_argument("--limit", type=int, default=100)
    el.add_argument("--project-id")
    el.add_argument("--conversation-id")
    el.add_argument("--kind", choices=sorted(EVENT_KINDS))

    g = sub.add_parser("get")
    g.add_argument("job_id")

    pc = sub.add_parser("pair-code")
    pc.add_argument("--ttl-minutes", type=int, default=30)

    for name in ("approve", "cancel"):
        s = sub.add_parser(name)
        s.add_argument("job_id")
        if name == "cancel":
            s.add_argument("--reason", default="cancelled by muse")

    sub.add_parser("daemon-status")
    sub.add_parser("identities")
    sub.add_parser("status")
    sub.add_parser("capabilities")
    sub.add_parser("maintenance")
    bk = sub.add_parser("backup")
    bk.add_argument("--out", required=True)
    rt = sub.add_parser("restore-test")
    rt.add_argument("--from", dest="src", required=True)
    rt.add_argument("--to", required=True)
    rt.add_argument("--overwrite", action="store_true")
    asg = sub.add_parser("assign")
    asg.add_argument("job_id")
    asg.add_argument("--assignee-id", required=True)
    bd = sub.add_parser("bid")
    bd.add_argument("job_id")
    bd.add_argument("--body", default="")
    bd.add_argument("--author-id", default="muse:cloud")
    rj = sub.add_parser("reject")
    rj.add_argument("job_id")
    rj.add_argument("--reason", default="approval rejected")

    args = p.parse_args(argv)
    relay = Relay(args.db)
    try:
        return _relayctl_run(args, relay)
    except (ValueError, PermissionError) as e:
        print(json.dumps({"error": str(e)}))
        return 1


def _relayctl_run(args, relay):
    if args.cmd == "create":
        out = relay.create_job({
            "title": args.title, "instruction": args.instruction,
            "folder": args.folder, "conversation_id": args.conversation_id,
            "session_mode": args.session_mode, "type": args.type,
            "create_folder": args.create_folder, "allow_write": args.allow_write,
            "allow_network": args.allow_network,
            "approval_required": args.approval_required,
            "author_id": args.author_id,
            "project_id": args.project_id,
            "assignee_id": args.assignee_id,
            "parent_job_id": args.parent_job_id,
        })
    elif args.cmd == "list":
        out = relay.list_jobs(args.state, args.limit,
                              project_id=args.project_id,
                              conversation_id=args.conversation_id,
                              assignee_id=args.assignee_id,
                              parent_job_id=args.parent_job_id)
    elif args.cmd == "projects":
        out = relay.list_projects()
    elif args.cmd == "event" and args.event_cmd == "create":
        # Muse side over SSH speaks only as muse:* (or vm:perihel).
        out = relay.create_event({
            "kind": args.kind, "body": args.body,
            "project_id": args.project_id,
            "conversation_id": args.conversation_id, "job_id": args.job_id,
            "visibility": args.visibility, "mentions": args.mentions,
            "author_id": args.author_id,
        }, author_prefixes=("muse:", "vm:"), default_author="muse:cloud")
    elif args.cmd == "event" and args.event_cmd == "list":
        out = relay.list_events(since=args.since, limit=args.limit,
                                project_id=args.project_id,
                                conversation_id=args.conversation_id,
                                kind=args.kind)
    elif args.cmd == "get":
        out = relay.get_job(args.job_id)
    elif args.cmd == "pair-code":
        code, expires = relay.make_pairing_code(args.ttl_minutes)
        out = {"pairing_code": code, "expires_at": iso(expires),
               "note": "single use, give to Man To for local daemon config"}
    elif args.cmd == "approve":
        out = relay.approve_job(args.job_id)
    elif args.cmd == "cancel":
        out = relay.cancel_job(args.job_id, args.reason)
    elif args.cmd == "daemon-status":
        out = relay.daemon_status()
    elif args.cmd == "identities":
        out = relay.list_identities()
    elif args.cmd == "status":
        out = relay.status()
    elif args.cmd == "capabilities":
        out = relay.capability_cards()
    elif args.cmd == "maintenance":
        out = relay.maintenance()
    elif args.cmd == "backup":
        out = relay.backup_db(args.out)
    elif args.cmd == "restore-test":
        out = relay.restore_test(args.src, args.to, overwrite=args.overwrite)
    elif args.cmd == "assign":
        out = relay.assign_job(args.job_id, args.assignee_id)
    elif args.cmd == "bid":
        out = relay.bid(args.job_id, args.author_id, args.body,
                        author_prefixes=("muse:", "vm:"))
    elif args.cmd == "reject":
        out = relay.reject_job(args.job_id, args.reason)
    else:
        out = None
    print(json.dumps(out, indent=2))
    return 0 if out is not None else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        serve(os.environ.get("RELAY_DB", "/opt/agent-relay/relay.db"),
              os.environ.get("RELAY_HOST", "127.0.0.1"),
              int(os.environ.get("RELAY_PORT", "47120")))
    else:
        sys.exit(relayctl(sys.argv[1:]))
