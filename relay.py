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

VERSION = 2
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
PRESENCE_STATES = {"online", "busy", "idle", "offline", "disabled"}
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
    """Expose active states only while their heartbeat remains fresh."""
    if presence == "disabled":
        return "disabled"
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
                    heartbeat_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT OR IGNORE INTO daemon (id) VALUES (1);
                """
            )
            cols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
            if "author_id" not in cols:
                c.execute("ALTER TABLE jobs ADD COLUMN author_id TEXT NOT NULL DEFAULT 'muse:cloud'")
            identity_cols = {r["name"] for r in c.execute("PRAGMA table_info(identities)")}
            if "heartbeat_at" not in identity_cols:
                # Legacy last_seen values may have come from startup seeding, not a heartbeat.
                c.execute("ALTER TABLE identities ADD COLUMN heartbeat_at REAL")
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
                     seed.get("presence", "offline"), None, None, t, t))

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
        last_seen = (heartbeat_at if heartbeat_at is not None
                     else spec.get("last_seen_epoch"))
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
                """INSERT INTO jobs (job_id, conversation_id, folder, create_folder,
                   session_mode, type, title, instruction, allow_write, allow_network,
                   approval_required, approval_status, limits_json, origin, author_id, state,
                   max_attempts, created_at, expires_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?,?)""",
                (
                    job_id, conversation_id, folder, int(bool(spec.get("create_folder"))),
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

    def list_jobs(self, state=None, limit=50):
        self.sweep()
        with self._conn() as c:
            if state:
                rows = c.execute(
                    "SELECT * FROM jobs WHERE state=? ORDER BY seq DESC LIMIT ?",
                    (state, limit)).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM jobs ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_job(r) for r in rows]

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
                    "presence": presence}, conn=c, heartbeat_at=t)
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
                        "presence": presence}, conn=c, heartbeat_at=t)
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
                    self.upsert_identity(spec_i, conn=c, heartbeat_at=t)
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
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                if path == "/relay/health":
                    return self._send(200, {"ok": True, "service": "agent-relay",
                                            "version": VERSION})
                if path == "/relay/identities":
                    if not self._daemon_auth():
                        return self._send(401, {"error": "daemon token rejected"})
                    return self._send(200, {"identities": relay.list_identities()})
                m = re.fullmatch(r"/relay/jobs/([^/]+)", path)
                if m:
                    if not self._daemon_auth():
                        return self._send(401, {"error": "daemon token rejected"})
                    job = relay.get_job(m.group(1))
                    if not job:
                        return self._send(404, {"error": "job not found"})
                    return self._send(200, job)
                return self._send(404, {"error": "not found"})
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

    ls = sub.add_parser("list")
    ls.add_argument("--state")
    ls.add_argument("--limit", type=int, default=20)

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
        })
    elif args.cmd == "list":
        out = relay.list_jobs(args.state, args.limit)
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
