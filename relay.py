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

VERSION = 3
DEFAULT_PROJECT_ID = "agent-bus"
PROJECT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
EVENT_KINDS = {"ping", "broadcast", "message", "prompt", "output", "tool",
               "status", "next_step", "approval", "error", "presence", "note"}
EVENT_VISIBILITIES = {"project", "conversation", "private", "public"}
MAX_EVENT_BODY = 16 * 1024
LEASE_SECONDS = 120
HEARTBEAT_FRESH_SECONDS = 90
EXPIRY_DAYS = 7
MAX_ATTEMPTS = 5
MAX_BODY = 256 * 1024
JOB_TYPES = {"task", "summarise_file", "code_change", "build_test", "local_check", "question"}
SESSION_MODES = {"new", "reuse", "current"}
STATES = {"pending", "claimed", "admitted", "working", "done", "input_required", "dead", "cancelled"}
LOCAL_ROOT = r"C:\Users\totot\Documents\antigravity_projects"
IDENTITY_KINDS = {"human", "human-device", "agent", "subagent", "conversation",
                  "web-agent", "machine-agent", "service"}
TRUST_LEVELS = {"owner", "trusted-agent", "peer", "untrusted-output", "service"}
PRESENCE_STATES = {"online", "busy", "idle", "offline"}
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


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def deterministic_admission_id(job_id):
    return "adm_" + sha("agent-relay:" + job_id)[:24]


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
    if "\x00" in f or ":" in f:
        raise ValueError("folder contains illegal characters")
    if f.startswith("/") or f.startswith("~"):
        raise ValueError("folder must be relative, absolute paths rejected")
    parts = [p for p in f.split("/") if p not in ("", ".")]
    for p in parts:
        if p == "..":
            raise ValueError("folder traversal (..) rejected")
    return "/".join(parts) if parts else "."


class Relay:
    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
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
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_project_seq "
                      "ON jobs (project_id, seq)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_conversation_seq "
                      "ON jobs (conversation_id, seq)")
            t = now()
            for seed in SEED_IDENTITIES:
                c.execute(
                    """INSERT OR IGNORE INTO identities
                       (agent_id, display_name, kind, symbol, avatar_seed, color,
                        parent_id, harness, device, trust, capabilities_json,
                        presence, last_seen, created_at, updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (seed["agent_id"], seed["display_name"], seed["kind"],
                     seed["symbol"], seed["avatar_seed"], seed["color"],
                     seed["parent_id"], seed["harness"], seed["device"],
                     seed["trust"], json.dumps(seed["capabilities"]),
                     "online" if seed["agent_id"] == "vm:perihel" else "offline",
                     t if seed["agent_id"] == "vm:perihel" else None, t, t))
            c.execute(
                """UPDATE identities SET presence='online', last_seen=?, updated_at=?
                   WHERE agent_id='vm:perihel'""", (t, t))

    # ---------- identities ----------
    def _row_to_identity(self, row):
        ident = dict(row)
        ident["capabilities"] = json.loads(ident.pop("capabilities_json") or "[]")
        ident["avatar"] = {"type": "initials", "seed": ident["avatar_seed"],
                           "color": ident["color"], "symbol": ident["symbol"]}
        ident["last_seen"] = iso(ident["last_seen"])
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

    def upsert_identity(self, spec, conn=None):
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
        last_seen = spec.get("last_seen_epoch") or (t if presence != "offline" else None)
        sql = """INSERT INTO identities
                 (agent_id, display_name, kind, symbol, avatar_seed, color,
                  parent_id, harness, device, trust, capabilities_json,
                  presence, last_seen, created_at, updated_at)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(agent_id) DO UPDATE SET
                 display_name=excluded.display_name, kind=excluded.kind,
                 symbol=excluded.symbol, avatar_seed=excluded.avatar_seed,
                 color=excluded.color, parent_id=excluded.parent_id,
                 harness=excluded.harness, device=excluded.device,
                 trust=excluded.trust,
                 capabilities_json=excluded.capabilities_json,
                 presence=excluded.presence,
                 last_seen=COALESCE(excluded.last_seen, identities.last_seen),
                 updated_at=excluded.updated_at"""
        params = (agent_id, display, kind, symbol,
                  str(spec.get("avatar_seed") or agent_id),
                  str(spec.get("color") or "#64748b"),
                  spec.get("parent_id"), spec.get("harness"), spec.get("device"),
                  trust, json.dumps(caps), presence, last_seen, t, t)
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
        if len(instruction) > 64 * 1024:
            raise ValueError("instruction too large, use an artifact link")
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
                   max_attempts, created_at, expires_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?,?)""",
                (
                    job_id, project_id, conversation_id, folder, int(bool(spec.get("create_folder"))),
                    session_mode, jtype, title, instruction,
                    int(bool(spec.get("allow_write"))), int(bool(spec.get("allow_network"))),
                    int(approval_required),
                    "pending" if approval_required else "not_required",
                    json.dumps(limits), origin, author_id,
                    int(spec.get("max_attempts") or MAX_ATTEMPTS),
                    t, t + expiry_days * 86400, t,
                ),
            )
        return self.get_job(job_id)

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
                  conversation_id=None):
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
        sql = "SELECT * FROM jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(clamp_limit(limit, default=50, maximum=200))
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
        params.append(clamp_limit(limit, default=100, maximum=500))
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
            c.execute(
                """UPDATE jobs SET state='dead', exact_error='expired before claim',
                   updated_at=? WHERE state='pending' AND expires_at<?""", (t, t))
            rows = c.execute(
                """SELECT job_id, attempts, max_attempts FROM jobs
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

    def approve_job(self, job_id):
        with self.lock, self._conn() as c:
            cur = c.execute(
                "UPDATE jobs SET approval_status='approved', updated_at=? WHERE job_id=?",
                (now(), job_id))
            if cur.rowcount == 0:
                return None
        return self.get_job(job_id)

    def cancel_job(self, job_id, reason="cancelled by muse"):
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

    def pair(self, code, token, machine):
        if not code or not token or len(token) < 32:
            raise ValueError("code and a daemon token of at least 32 chars required")
        t = now()
        with self.lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM pairing WHERE code_hash=?", (sha(code.strip().upper()),)).fetchone()
            if not row or row["used"] or row["expires_at"] < t:
                raise PermissionError("pairing code invalid, used, or expired")
            c.execute("UPDATE pairing SET used=1 WHERE code_hash=?", (row["code_hash"],))
            c.execute(
                """UPDATE daemon SET token_hash=?, machine=?, paired_at=? WHERE id=1""",
                (sha(token), machine, t))
        return {"paired": True, "machine": machine}

    def check_daemon_token(self, token):
        if not token:
            return False
        with self._conn() as c:
            row = c.execute("SELECT token_hash FROM daemon WHERE id=1").fetchone()
        if not row or not row["token_hash"]:
            return False
        return hmac.compare_digest(row["token_hash"], sha(token))

    def heartbeat(self, spec):
        t = now()
        with self.lock, self._conn() as c:
            c.execute(
                """UPDATE daemon SET machine=COALESCE(?,machine),
                   opencode_running=?, general_session_id=?, general_folder=?,
                   busy=?, last_heartbeat=? WHERE id=1""",
                (spec.get("machine"), int(bool(spec.get("opencode_running"))),
                 spec.get("general_session_id"), spec.get("general_folder"),
                 int(bool(spec.get("busy"))), t))
            # lease heartbeat: extend active jobs while daemon is alive
            c.execute(
                """UPDATE jobs SET lease_expires_at=?, updated_at=?
                   WHERE state IN ('claimed','admitted','working')""",
                (t + LEASE_SECONDS, t))
            known = spec.get("known_conversations") or []
            for k in known:
                cid = k.get("conversation_id")
                if not cid:
                    continue
                c.execute(
                    """INSERT INTO daemon_conversations
                       (conversation_id, session_id, folder, title, last_used)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(conversation_id) DO UPDATE SET
                       session_id=excluded.session_id, folder=excluded.folder,
                       title=excluded.title, last_used=excluded.last_used""",
                    (cid, k.get("session_id"), k.get("folder"), k.get("title"),
                     k.get("last_used") or t))
            pending = c.execute(
                "SELECT COUNT(*) n FROM jobs WHERE state='pending'").fetchone()["n"]
            # identity registry: daemon may only register local:* identities,
            # never human or muse identities. Author is stamped by channel.
            upserted, rejected = [], []
            presence = "offline"
            if spec.get("opencode_running"):
                presence = "busy" if spec.get("busy") else "idle"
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
                    "presence": presence}, conn=c)
                upserted.append("local:opencode:general")
            except ValueError as e:
                rejected.append(str(e))
            for k in known:
                cid = k.get("conversation_id")
                if not cid:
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
                        "presence": presence}, conn=c)
                    upserted.append(aid)
                except ValueError as e:
                    rejected.append(str(e))
            for ident in spec.get("identities") or []:
                aid = str((ident or {}).get("agent_id") or "")
                if not aid.startswith("local:"):
                    rejected.append(f"daemon may not register identity: {aid}")
                    continue
                try:
                    # daemon-registered locals are capped at trusted-agent
                    spec_i = dict(ident)
                    if spec_i.get("trust") == "owner":
                        spec_i["trust"] = "trusted-agent"
                    self.upsert_identity(spec_i, conn=c)
                    upserted.append(aid)
                except ValueError as e:
                    rejected.append(str(e))
        return {"ok": True, "server_time": iso(t), "pending": pending,
                "lease_seconds": LEASE_SECONDS,
                "identities_upserted": upserted,
                "identities_rejected": rejected}

    def daemon_status(self):
        with self._conn() as c:
            row = dict(c.execute("SELECT * FROM daemon WHERE id=1").fetchone())
            convs = [dict(r) for r in c.execute(
                "SELECT * FROM daemon_conversations ORDER BY last_used DESC").fetchall()]
        row.pop("token_hash", None)
        row["paired"] = bool(row.get("paired_at"))
        row["last_heartbeat"] = iso(row["last_heartbeat"])
        row["paired_at"] = iso(row["paired_at"])
        for cv in convs:
            cv["last_used"] = iso(cv["last_used"])
        row["known_conversations"] = convs
        return row

    def heartbeat_fresh(self):
        with self._conn() as c:
            row = c.execute("SELECT last_heartbeat FROM daemon WHERE id=1").fetchone()
        return bool(row and row["last_heartbeat"]
                    and now() - row["last_heartbeat"] <= HEARTBEAT_FRESH_SECONDS)

    # ---------- claim / admitted / release / result ----------
    def claim_once(self):
        self.sweep()
        if not self.heartbeat_fresh():
            return None, "heartbeat_stale"
        t = now()
        with self.lock, self._conn() as c:
            row = c.execute(
                """SELECT * FROM jobs WHERE state='pending' AND expires_at>?
                   AND (approval_required=0 OR approval_status='approved')
                   ORDER BY seq ASC LIMIT 1""", (t,)).fetchone()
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

    def claim_long_poll(self, wait_seconds):
        deadline = now() + max(0, min(wait_seconds, 25))
        while True:
            job, why = self.claim_once()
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
            if row["state"] in ("admitted", "working", "done") \
                    and row["admission_id"] == admission_id:
                return self.get_job(job_id)  # idempotent re-admit
            if row["state"] not in ("claimed", "pending"):
                raise ValueError(f"cannot admit job in state {row['state']}")
            c.execute(
                """UPDATE jobs SET state='admitted', admission_id=?,
                   lease_expires_at=?, updated_at=? WHERE job_id=?""",
                (admission_id, t + LEASE_SECONDS, t, job_id))
        return self.get_job(job_id)

    def release(self, job_id, exact_error):
        t = now()
        with self.lock, self._conn() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                return None
            attempts = row["attempts"] + 1
            state = "dead" if attempts >= row["max_attempts"] else "pending"
            c.execute(
                """UPDATE jobs SET state=?, attempts=?, lease_expires_at=NULL,
                   exact_error=?, updated_at=? WHERE job_id=?""",
                (state, attempts, exact_error or "released", t, job_id))
        return self.get_job(job_id)

    def result(self, job_id, spec):
        status = spec.get("status")
        if status not in ("done", "input_required", "failed"):
            raise ValueError("result status must be done, input_required, or failed")
        job = self.get_job(job_id)
        if not job:
            return None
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
            if envelope["session_id"]:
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
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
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
            try:
                if path == "/relay/health":
                    return self._send(200, {"ok": True, "service": "agent-relay",
                                            "version": VERSION})
                if path in ("/relay/identities", "/relay/jobs",
                            "/relay/projects", "/relay/events") or \
                        re.fullmatch(r"/relay/jobs/([^/]+)", path):
                    if not self._daemon_auth():
                        return self._send(401, {"error": "daemon token rejected"})
                else:
                    return self._send(404, {"error": "not found"})
                if path == "/relay/identities":
                    return self._send(200, {"identities": relay.list_identities()})
                if path == "/relay/jobs":
                    jobs = relay.list_jobs(
                        state=q.get("state") or q.get("status"),
                        limit=q.get("limit") or 50,
                        project_id=q.get("project_id"),
                        conversation_id=q.get("conversation_id"))
                    return self._send(200, {"jobs": jobs, "count": len(jobs)})
                if path == "/relay/projects":
                    projects = relay.list_projects()
                    return self._send(200, {"projects": projects,
                                            "count": len(projects)})
                if path == "/relay/events":
                    return self._send(200, relay.list_events(
                        since=q.get("since") or q.get("since_seq") or 0,
                        limit=q.get("limit") or 100,
                        project_id=q.get("project_id"),
                        conversation_id=q.get("conversation_id"),
                        kind=q.get("kind")))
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
            try:
                spec = self._body()
                if path == "/relay/pair":
                    try:
                        out = relay.pair(spec.get("code"), spec.get("token"),
                                         spec.get("machine"))
                    except PermissionError as e:
                        return self._send(403, {"error": str(e)})
                    return self._send(200, out)
                if not self._daemon_auth():
                    return self._send(401, {"error": "daemon token rejected"})
                if path == "/relay/daemon/heartbeat":
                    return self._send(200, relay.heartbeat(spec))
                if path == "/relay/daemon/claim":
                    job, why = relay.claim_long_poll(float(spec.get("wait_seconds") or 20))
                    if job:
                        return self._send(200, {"job": job})
                    return self._send(200, {"job": None, "reason": why})
                if path == "/relay/events":
                    # Daemon channel speaks only as local:* identities.
                    event = relay.create_event(
                        spec, author_prefixes=("local:",),
                        default_author="local:opencode:general")
                    return self._send(201, event)
                m = re.fullmatch(r"/relay/jobs/([^/]+)/(admitted|release|result)", path)
                if m:
                    job_id, action = m.group(1), m.group(2)
                    if action == "admitted":
                        job = relay.admitted(job_id, spec.get("admission_id"))
                    elif action == "release":
                        job = relay.release(job_id, spec.get("exact_error"))
                    else:
                        job = relay.result(job_id, spec)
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

    ls = sub.add_parser("list")
    ls.add_argument("--state")
    ls.add_argument("--limit", type=int, default=20)
    ls.add_argument("--project-id")
    ls.add_argument("--conversation-id")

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

    args = p.parse_args(argv)
    relay = Relay(args.db)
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
        })
    elif args.cmd == "list":
        out = relay.list_jobs(args.state, args.limit,
                              project_id=args.project_id,
                              conversation_id=args.conversation_id)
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
