#!/usr/bin/env python3
"""Local relay daemon skeleton (phase 2 prep, no real relay yet).

Contract (Muse / Man To, 13 Dec 23:35 HKT):
  Muse creates jobs via SSH CLI on Perihel; this daemon long-polls the
  https relay, heartbeats, claim-lease 120s (heartbeat extension),
  admits via OpenCode synthetic queue (NEVER steer) with a deterministic
  admission id, acks admitted only after admission returns, posts the
  result envelope, and releases back to pending on admission failure.

  session_mode:
    new     -> create OpenCode session at root/<folder>, map conversation_id
    reuse   -> resume mapped session; folder must match the mapped folder
    current -> inject into the locally registered current session

  Pairing: daemon generates its own token locally (state/token.txt, never
  in repo/room/Telegram); operator types a one-time pairing code into
  local config; daemon POSTs {code, token, machine} ONCE over HTTPS to
  /relay/pair and the relay stores only sha256(token).

  Claim IS the long poll: POST /relay/daemon/claim {wait_seconds:25}
  returns a claimed job (120s lease started server-side) or null.
  Lease extension rides /relay/daemon/heartbeat (no per-job lease call).

Transport (RelayClient / OpenCodeClient) is injected, so unit tests run
fully in-process: no ports, no network.
"""
import gzip, hashlib, json, os, re, secrets, shutil, subprocess, time, urllib.error, urllib.request, uuid
from pathlib import Path

try:
    import identities as idm
    import claims as clm
    import tasks as tsk
    import secretscan as secs
    import telegram_mirror as tgm
except ImportError:  # package import (local.daemon)
    from . import identities as idm
    from . import claims as clm
    from . import tasks as tsk
    from . import secretscan as secs
    from . import telegram_mirror as tgm

ROOT_DEFAULT = r"C:\Users\totot\Documents\antigravity_projects"
LEASE_SECS = 120
EXEC_TIMEOUT_SECS = 900


class JobError(Exception):
    pass


class CursorTooOld(Exception):
    """Relay answered 410 for an events ?since= cursor; caller must resync."""


# ---------------------------------------------------------------- folders
def resolve_folder(root: str, rel: str, create: bool = False) -> str:
    """Folder from a job is relative to root. Reject absolute / traversal."""
    if rel is None:
        rel = "."
    if os.path.isabs(rel) or re.match(r"^[A-Za-z]:", rel) or rel.startswith(("\\\\", "/")):
        raise JobError(f"absolute folder rejected: {rel!r}")
    parts = [p for p in re.split(r"[\\/]+", rel) if p not in ("", ".")]
    if ".." in parts:
        raise JobError(f"folder traversal rejected: {rel!r}")
    base = Path(root).resolve()
    target = (base / Path(*parts)).resolve() if parts else base
    if not target.is_relative_to(base):
        raise JobError(f"folder escapes root: {rel!r}")
    if not target.exists():
        if not create:
            raise JobError(f"folder does not exist (create_folder not set): {rel!r}")
        target.mkdir(parents=True, exist_ok=True)
    return str(target)


def release_backoff_delay(consecutive_releases: int) -> int:
    """Seconds to wait before claiming again after a release.

    10, 20, 40, 80, 160, then 300s cap. Prevents a deterministic routing
    error from burning the server's max_attempts (5) in seconds; the job
    reaches dead-letter over minutes, leaving room for a fix or a human.
    """
    n = max(1, int(consecutive_releases))
    return min(10 * (2 ** (n - 1)), 300)


def deterministic_admission_id(job_id: str, conversation_id: str, session_id: str) -> str:
    h = hashlib.sha256(f"{job_id}:{conversation_id}:{session_id}".encode()).hexdigest()
    return "msg_" + h[:26]


# ---------------------------------------------------------------- state
class ConversationMap:
    def __init__(self, state_dir: str):
        self.path = os.path.join(state_dir, "conversations.json")
        self.data = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)

    MAX_ENTRIES = 200

    def put(self, cid, session_id, folder_rel, title=None):
        self.data[cid] = {"session_id": session_id, "folder_rel": folder_rel,
                          "title": title or f"relay:{cid}",
                          "created_at": time.time(), "last_used_at": time.time()}
        # Prune least-recently-used beyond cap so state stays bounded.
        while len(self.data) > self.MAX_ENTRIES:
            oldest = min(self.data, key=lambda k: self.data[k].get("last_used_at", 0))
            del self.data[oldest]
        self.save()

    def get(self, cid):
        return self.data.get(cid)


def ensure_token(state_dir: str) -> str:
    p = os.path.join(state_dir, "token.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    tok = secrets.token_urlsafe(32)
    os.makedirs(state_dir, exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(tok)
    return tok


def pairing_registration(token: str, code: str, machine: str = ""):
    """One-time HTTPS exchange; relay stores only sha256(token)."""
    return {"code": code, "token": token, "machine": machine}


JOB_TYPES = {"task", "summarise_file", "code_change", "build_test",
             "local_check", "question"}
WRITE_TYPES = {"code_change", "build_test"}


# ---------------------------------------------------------------- OpenCode
class OpenCodeClient:
    """Thin subprocess wrapper over `opencode api` (argv list = safe quoting)."""

    def __init__(self, exe=None):
        self.exe = exe or shutil.which("opencode.exe") or shutil.which("opencode") or "opencode"

    def _api(self, method, path, payload=None):
        argv = [self.exe, "api", method, path]
        if payload is not None:
            argv += ["--data", json.dumps(payload)]
        r = subprocess.run(argv, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise JobError(f"opencode api {method} {path} failed: {(r.stdout + r.stderr)[:400]}")
        return json.loads(r.stdout).get("data")

    def create_session(self, title, folder_abs):
        # Verified endpoint: POST /api/session {"title":..., "location":{"directory":...}}
        return self._api("post", "/api/session",
                         {"title": title, "location": {"directory": folder_abs}})["id"]

    def admit_synthetic(self, session_id, text, admission_id):
        return self._api("post", f"/api/session/{session_id}/synthetic", {
            "id": admission_id, "text": text, "delivery": "queue", "resume": True,
            "metadata": {"source": "agent-relay", "admission_id": admission_id},
        })

    def list_messages(self, session_id):
        return self._api("get", f"/api/session/{session_id}/message") or []

    def session_active(self):
        return self._api("get", "/api/session/active") or {}

    def session_info(self, session_id):
        return self._api("get", f"/api/session/{session_id}") or {}


# ---------------------------------------------------------------- relay
class RelayClient:
    """HTTPS client for the Perihel relay (loopback on VM, Caddy in front)."""

    def __init__(self, base_url, token, opener=None):
        self.base = base_url.rstrip("/")
        self.token = token
        self._open = opener or urllib.request.urlopen
        self._events_etag = None
        self._events_etag_path = None
        self.stats = {"notes": []}  # per-request log entries for egress audits

    def _headers(self, extra=None):
        # User-Agent is load-bearing: Cloudflare error 1010 blocks the
        # default Python-urllib UA with 403 before auth ever runs.
        h = {"Authorization": f"Bearer {self.token}",
             "Content-Type": "application/json",
             "Accept-Encoding": "gzip",
             "User-Agent": "agent-relay/5"}
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _decode(r, raw):
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip" and raw:
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")

    def _call(self, method, path, body=None, timeout=40):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers=self._headers())
        with self._open(req, timeout=timeout) as r:
            raw = self._decode(r, r.read())
            self._note(method, path.split("?")[0], r.status, len(raw))
            return json.loads(raw) if raw else {}

    def _note(self, method, path, status, nbytes):
        notes = self.stats["notes"]
        notes.append((method, path, status, nbytes))
        if len(notes) > 1000:  # bounded: long-running daemons must not grow RAM
            del notes[: len(notes) - 1000]

    def register_pairing(self, code, machine=""):
        return self._call("POST", "/relay/pair",
                          pairing_registration(self.token, code, machine))

    def heartbeat(self, payload=None):
        return self._call("POST", "/relay/daemon/heartbeat", payload or {})

    def claim_next(self, wait_secs=25):
        """Long poll that IS the claim (lease starts server-side)."""
        d = self._call("POST", "/relay/daemon/claim",
                       {"wait_seconds": wait_secs}, timeout=wait_secs + 10)
        return d.get("job")

    # heartbeat doubles as lease extension (protocol); kept name for callers
    def lease_heartbeat(self, payload=None):
        return self.heartbeat(payload)

    def ack_admitted(self, job_id, admission_id):
        return self._call("POST", f"/relay/jobs/{job_id}/admitted",
                          {"admission_id": admission_id})

    def post_result(self, job_id, envelope):
        return self._call("POST", f"/relay/jobs/{job_id}/result", envelope)

    def list_jobs(self, state=None, limit=50):
        q = f"?limit={limit}" + (f"&state={state}" if state else "")
        return self._call("GET", f"/relay/jobs{q}").get("jobs") or []

    def list_events(self, since=None, limit=50):
        """Incremental event poll: since cursor + ETag/304 + gzip.

        Returns only events after `since`. Repeating the same query with the
        stored ETag yields 304 -> [] (no change, no re-render upstream).
        410 raises CursorTooOld so callers resync from 0 explicitly.
        """
        limit = min(int(limit), 50)
        q = f"?limit={limit}" + (f"&since={since}" if since is not None else "")
        path = f"/relay/events{q}"
        headers = {}
        if self._events_etag and self._events_etag_path == path:
            headers["If-None-Match"] = self._events_etag
        req = urllib.request.Request(self.base + path, method="GET",
                                     headers=self._headers(headers))
        try:
            with self._open(req, timeout=15) as r:
                raw = self._decode(r, r.read())
                self._note("GET", "/relay/events", r.status, len(raw))
                etag = r.headers.get("ETag")
                if etag:
                    self._events_etag, self._events_etag_path = etag, path
                return json.loads(raw).get("events") or [] if raw else []
        except urllib.error.HTTPError as e:
            self._note("GET", "/relay/events", e.code, 0)
            if e.code == 304:
                return []
            if e.code == 410:
                self._events_etag = self._events_etag_path = None
                raise CursorTooOld(f"events cursor too old (since={since})")
            raise

    def release(self, job_id, error):
        return self._call("POST", f"/relay/jobs/{job_id}/release",
                          {"exact_error": str(error)[:500]})


# ---------------------------------------------------------------- daemon
class Daemon:
    def __init__(self, config, relay, opencode):
        self.cfg = config
        self.relay = relay
        self.oc = opencode
        self.conversations = ConversationMap(config["state_dir"])
        self._event_cursor = 0  # incremental events poll; survives across jobs in-process
        self._mirror = None

    def _mirror_queue(self, etype, job_id, title="", text=""):
        """One-way Telegram mirror emit (flag-gated, default off).

        Never breaks the daemon: any mirror failure is swallowed. Live send
        requires config telegram_mirror_enabled=true plus token file +
        chat id; sender token is read only inside the send factory.
        """
        if not self.cfg.get("telegram_mirror_enabled"):
            return False
        try:
            if self._mirror is None:
                home = self.cfg.get("telegram_home") or os.path.join(
                    os.path.expanduser("~"), ".agent-bus")
                send_fn = self.cfg.get("telegram_send_fn") or \
                    tgm.telegram_send_factory(os.path.join(home, "telegram.token"))
                self._mirror = tgm.TelegramMirror(
                    self.cfg["state_dir"], send_fn=send_fn,
                    chat_id=tgm.load_chat_id(home), enabled=True)
            queued = self._mirror.queue({
                "type": etype, "event_id": f"{job_id}:{etype}",
                "job_id": job_id, "title": title, "text": text})
            if queued:
                self._mirror.flush()
            return queued
        except Exception:
            return False

    def resolve_target(self, job):
        root = self.cfg.get("root", ROOT_DEFAULT)
        mode = job.get("session_mode", "new")
        cid = job.get("conversation_id")
        folder_rel = job.get("folder", ".")

        if mode == "current":
            sid = self.cfg.get("current_session_id")
            if not sid:
                raise JobError("session_mode=current but no current session registered locally")
            # Persist the mapping (root-cause fix): a current-mode job's
            # conversation_id must become known locally so a later reuse
            # job for the same identifier routes instead of releasing.
            if cid and not self.conversations.get(cid):
                self.conversations.put(cid, sid, folder_rel,
                                       title=job.get("title") or self.cfg.get("general_title") or "relay:current")
            entry = self.conversations.get(cid) if cid else None
            return cid or "current", sid, folder_rel, entry

        folder_abs = resolve_folder(root, folder_rel, create=bool(job.get("create_folder")))

        def adopt_hint():
            """Relay routing hint adoption: only when hint session is the
            general session or an already-mapped session. Never guess."""
            hint = job.get("routing") or {}
            hs = hint.get("session_id")
            if not hs:
                return None
            known_sids = {self.cfg.get("current_session_id")} | {
                e.get("session_id") for e in self.conversations.data.values()}
            if hs not in known_sids:
                return None
            reg_folder = hint.get("registered_folder") or folder_rel
            if os.path.normpath(reg_folder) != os.path.normpath(folder_rel) \
                    and folder_rel not in (".", ""):
                raise JobError(f"folder mismatch for conversation {cid}: "
                               f"mapped={reg_folder} job={folder_rel}")
            self.conversations.put(cid, hs, reg_folder,
                                   title=hint.get("registered_title") or f"relay:{cid}")
            return self.conversations.get(cid)

        if mode == "reuse":
            if not cid:
                raise JobError("session_mode=reuse requires conversation_id")
            entry = self.conversations.get(cid) or adopt_hint()
            if not entry:
                raise JobError(f"unknown conversation_id: {cid}")
            if os.path.normpath(os.path.join(root, entry["folder_rel"])) != os.path.normpath(folder_abs):
                raise JobError(f"folder mismatch for conversation {cid}: "
                               f"mapped={entry['folder_rel']} job={folder_rel}")
            entry["last_used_at"] = time.time(); self.conversations.save()
            return cid, entry["session_id"], folder_rel, entry

        # new
        if cid and self.conversations.get(cid):
            entry = self.conversations.get(cid)
            if os.path.normpath(os.path.join(root, entry["folder_rel"])) != os.path.normpath(folder_abs):
                raise JobError(f"conversation_id {cid} already mapped to a different folder")
            return cid, entry["session_id"], folder_rel, entry
        if cid:
            entry = adopt_hint()
            if entry:
                return cid, entry["session_id"], folder_rel, entry
        if not cid:
            cid = uuid.uuid4().hex
        sid = self.oc.create_session(f"relay:{cid}", folder_abs)
        self.conversations.put(cid, sid, folder_rel, title=f"relay:{cid}")
        return cid, sid, folder_rel, self.conversations.get(cid)

    def route(self, job):
        """Routing table lookup: identifier -> {conversation_id, session_id, folder, title}.

        known id -> exact chat; unknown + new -> create+register;
        current -> general chat; unknown + reuse -> JobError (release, never guess).
        """
        cid, sid, folder_rel, entry = self.resolve_target(job)
        return {"conversation_id": cid, "session_id": sid, "folder_rel": folder_rel,
                "folder": os.path.join(self.cfg.get("root", ROOT_DEFAULT), folder_rel),
                "title": (entry or {}).get("title") if entry else None,
                "is_general": sid == self.cfg.get("current_session_id")}

    def heartbeat_payload(self):
        """Registration heartbeat per PROTOCOL.md: general session, busy/idle,
        known conversations (identifier -> session_id, folder, title)."""
        import socket
        general_sid = self.cfg.get("current_session_id")
        busy = False
        opencode_running = False
        try:
            active = self.oc.session_active() or {}
            opencode_running = True
            busy = general_sid in active and active[general_sid].get("type") == "running"
        except Exception:
            busy = False
        # Cap payload: most-recent 50 conversations (relay keeps full
        # registry; heartbeat response size should not grow unbounded).
        recent = sorted(self.conversations.data.items(),
                        key=lambda kv: kv[1].get("last_used_at", 0), reverse=True)[:50]
        known = [{"conversation_id": cid, "session_id": e.get("session_id"),
                  "folder": e.get("folder_rel", "."), "title": e.get("title"),
                  "last_used": e.get("last_used_at")}
                 for cid, e in sorted(recent)]
        # General chat registers as a known conversation so results authored
        # local:opencode:<general_conversation_id> are accepted by the relay.
        gen_cid = self.cfg.get("general_conversation_id")
        if gen_cid and general_sid and gen_cid not in self.conversations.data:
            known.insert(0, {"conversation_id": gen_cid, "session_id": general_sid,
                             "folder": self.cfg.get("current_folder_rel", "."),
                             "title": self.cfg.get("general_title", "OpenCode general chat"),
                             "last_used": time.time()})
        return {
            "machine": self.cfg.get("machine") or socket.gethostname(),
            "opencode_running": opencode_running,
            "general_session_id": general_sid,
            "general_folder": self.cfg.get("current_folder_rel", "."),
            "general_conversation_id": gen_cid,
            "busy": busy,
            "known_conversations": known,
            "identities": self.heartbeat_identities(busy, opencode_running),
        }

    def heartbeat_identities(self, busy=False, opencode_running=False):
        """local:* identity specs for relay heartbeat upsert (never human/muse).

        Relay auto-registers known_conversations as
        local:opencode:<conversation_id>; here we send general + any
        configured local subagents as extra identities.
        """
        seeds = {i["agent_id"]: i for i in idm.seed_identities(
            self.cfg.get("current_session_id", ""),
            self.cfg.get("general_title", ""))}
        presence = "busy" if busy else ("idle" if opencode_running else "offline")

        def spec(ident, pres):
            av = ident.get("avatar") or {}
            return {"agent_id": ident["agent_id"], "display_name": ident["display_name"],
                    "kind": ident["kind"], "symbol": ident["symbol"],
                    "avatar_seed": av.get("seed", ident["agent_id"]),
                    "color": av.get("color", "#059669"),
                    "parent_id": ident.get("parent_id"), "harness": ident.get("harness"),
                    "device": ident.get("device") or self.cfg.get("machine"),
                    "trust": "trusted-agent" if ident.get("trust") == "owner" else ident.get("trust"),
                    "capabilities": ident.get("capabilities", []), "presence": pres}

        out = []
        general = seeds.get("local:opencode:general")
        if general:
            out.append(spec(general, presence))
        for s in self.cfg.get("subagents", []) or []:
            parent = s.get("parent_id", "local:opencode:general")
            p = seeds.get(parent, general)
            fam = (p.get("avatar") or {}).get("color") if p else "#059669"
            sub = idm.subagent_identity(parent, s.get("id") or s.get("sub_id", "sub"),
                                        s.get("display_name") or s.get("name", "subagent"), fam)
            out.append(spec(sub, s.get("presence", "busy")))
        return [o for o in out if o["agent_id"].startswith("local:")]

    def result_author_id(self, conversation_id):
        """Mapped conversations author their own results; current/general
        jobs with an unmapped relay cid author as the general identity,
        which the relay always has registered."""
        if conversation_id and self.conversations.get(conversation_id):
            return f"local:opencode:{conversation_id}"
        if conversation_id == self.cfg.get("general_conversation_id"):
            return f"local:opencode:{conversation_id}"
        return "local:opencode:general"

    def routing_notice(self, job, cid, sid, folder_rel):
        """Short notice into general chat when work routes elsewhere.

        Synthetic queue delivery (never steer) with an explicit
        do-no-work instruction; skipped when target IS the general chat
        or no general session is registered.
        """
        general_sid = self.cfg.get("current_session_id")
        if not general_sid or sid == general_sid:
            return False
        notice_id = "msg_" + hashlib.sha256(
            f"{job['job_id']}:notice:{sid}".encode()).hexdigest()[:26]
        text = (f"[routing] job_id={job['job_id']} conversation_id={cid} "
                f"folder={folder_rel} routed to session {sid}. "
                f"Routing notice only: reply one line ROUTED-OK, do no work.")
        self.oc.admit_synthetic(general_sid, text, notice_id)
        return True

    def process_one(self, job):
        """Job arrives already claimed by claim_next (lease server-side)."""
        job_id = job["job_id"]
        jtype = job.get("type", "task")
        if jtype == "ping":
            # Priority-0 wake check: answered by the daemon itself with
            # no synthetic admission, so a ping costs zero session
            # tokens. Presence/heartbeat is touched so the caller can
            # confirm freshness from the result alone.
            hb_ok = False
            try:
                hb_ok = bool(self.relay.heartbeat(
                    self.heartbeat_payload()).get("ok"))
            except Exception:
                hb_ok = False
            cid = job.get("conversation_id")
            env = {
                "job_id": job_id, "admission_id": "",
                "conversation_id": cid,
                "session_id": self.cfg.get("current_session_id", ""),
                "folder": job.get("folder", "."),
                "author_id": self.result_author_id(cid),
                "status": "done",
                "final_text": (
                    f"ping ok: daemon alive, heartbeat_ok={hb_ok}, "
                    f"session={self.cfg.get('current_session_id', '')}, "
                    f"relay={getattr(self.relay, 'base', '')}, ts={int(time.time())}"),
                "files_changed": [], "tests_run": [],
                "artifact_links": [], "exact_error": None,
                "next_step": "ping answered by daemon, no session turn spent",
            }
            self.relay.post_result(job_id, env)
            return env
        if jtype not in JOB_TYPES:
            err = f"unsupported job type: {jtype}"
            self.relay.release(job_id, err)
            return {"job_id": job_id, "status": "released", "exact_error": err}
        if jtype in WRITE_TYPES and not job.get("allow_write"):
            err = f"allow_write=false for write job type {jtype}"
            self.relay.release(job_id, err)
            return {"job_id": job_id, "status": "released", "exact_error": err}
        # Approval gate: flagged jobs pause in blocked-approval until an
        # owner (human:*) approves within 10 minutes. Never auto-approve.
        if job.get("approval_required") or job.get("destructive"):
            store = tsk.TaskStore(self.cfg["state_dir"])
            if not store.approval_valid(job_id):
                reason = ("destructive" if job.get("destructive") else "approval_required")
                store.block_approval(job_id, reason)
                err = f"blocked-approval: {reason} for {job_id}; owner approval required"
                self._mirror_queue("blocked", job_id, title=job.get("title") or job_id, text=err)
                self.relay.release(job_id, err)
                return {"job_id": job_id, "status": "released", "exact_error": err}
        if jtype in WRITE_TYPES:
            # Claim check before edits: bridge-owned scoped leases. A claim
            # held by another identity is told back explicitly, never overwritten.
            conflict = clm.ClaimStore(self.cfg["state_dir"]).conflict_for(
                job.get("folder", "."), "local:opencode:general")
            if conflict:
                self.relay.release(job_id, conflict)
                return {"job_id": job_id, "status": "released", "exact_error": conflict}
        try:
            routed = self.route(job)
            cid, sid, folder_rel = routed["conversation_id"], routed["session_id"], routed["folder_rel"]
            self.routing_notice(job, cid, sid, folder_rel)
        except Exception as e:
            self.relay.release(job_id, e)
            return {"job_id": job_id, "status": "released", "exact_error": str(e)}
        # Relay suggests adm_... ids; OpenCode requires ^msg_, so use the
        # suggestion only if it fits, else our deterministic msg_ id.
        suggested = str(job.get("suggested_admission_id") or "")
        admission_id = suggested if suggested.startswith("msg_") else \
            deterministic_admission_id(job_id, cid, sid)
        limits = job.get("limits") or {}
        instruction = (
            f"[relay -> opencode] job_id={job_id} conversation_id={cid} "
            f"admission_id={admission_id} origin=muse-relay trust=peer(unverified-origin). "
            f"Irreversible work needs Man To approval naming this job.\n"
            f"Folder scope: {folder_rel} (under local root). "
            f"allow_write={job.get('allow_write')} allow_network={job.get('allow_network')} "
            f"limits={limits}\n"
            f"{job.get('instruction', '')}\n"
            f"Publish your FINAL result by running this exact command from the "
            f"worktree (keep --job-id as shown, replace only quoted values):\n"
            f"python3 local/report_result.py --config local/config.json "
            f"--job-id {job_id} --final-text \"YOUR FINAL TEXT\" "
            f"[--status done] [--files '[]'] [--tests '[]'] [--next-step \"...\"]\n"
            f"Plain/session text is NOT a reliable result (inference is a bounded "
            f"fallback only). The relay stamps your author from the daemon token; "
            f"never claim human:* or muse:* authorship. queue delivery, never steer."
        )
        # Register conversation identity via heartbeat before admitting, so a
        # result authored local:opencode:<cid> is accepted by the relay.
        try:
            self.relay.heartbeat(self.heartbeat_payload())
        except Exception:
            pass
        admitted_after_ms = 0
        try:
            admitted = self.oc.admit_synthetic(sid, instruction, admission_id)
            admitted_after_ms = int(((admitted or {}).get("time") or {}).get("created", 0))
        except Exception as e:
            self.relay.release(job_id, e)
            return {"job_id": job_id, "status": "released", "exact_error": str(e)}
        self.relay.ack_admitted(job_id, admission_id)

        envelope = self.wait_for_result(job, sid, admission_id, admitted_after_ms,
                                        conversation_id=cid)
        # Secret scan before emit: redact any secret-shaped span in final_text.
        if envelope.get("final_text"):
            cleaned, kinds = secs.redact(envelope["final_text"])
            if kinds:
                envelope["final_text"] = cleaned
                envelope["secret_scan"] = {"redacted": kinds}
        if envelope.get("status") == "failed" and str(envelope.get("exact_error", "")).startswith("timeout"):
            # Bounded timeout: release explicitly with the exact error instead
            # of posting a failed result, so the job reclaims cleanly.
            self.relay.release(job_id, envelope["exact_error"])
            envelope["status"] = "released"
            return envelope
        self.relay.post_result(job_id, envelope)
        self._mirror_queue("done" if envelope.get("status") == "done" else "error",
                            job_id, title=job.get("title") or job_id,
                            text=str(envelope.get("final_text") or "")[:300])
        return envelope

    def resume_orphans(self):
        """Adopt claimed/admitted jobs left by a previous daemon instance.

        A daemon restart during result-wait used to orphan the admitted job
        forever: heartbeat extends its lease globally while the new instance
        only claims pending jobs. On startup: claimed (never ack-admitted)
        jobs are released for reclaim; admitted jobs resume result capture
        against the recorded admission_id (deterministic id prevents any
        double injection — we never re-admit here).
        """
        resumed = []
        list_jobs = getattr(self.relay, "list_jobs", None)
        if list_jobs is None:
            return resumed
        for state in ("admitted", "claimed"):
            try:
                jobs = list_jobs(state=state) or []
            except Exception:
                jobs = []
            for job in jobs:
                job_id = job.get("job_id")
                if not job_id:
                    continue
                if state == "claimed":
                    self.relay.release(job_id, "orphaned claimed job after daemon restart, released for reclaim")
                    resumed.append((job_id, "released-claimed"))
                    continue
                # admitted: find admission message in target session by id
                admission_id = job.get("admission_id") or deterministic_admission_id(
                    job_id, job.get("conversation_id") or "", self.cfg.get("current_session_id", ""))
                try:
                    routed = self.route(job)
                    cid, sid = routed["conversation_id"], routed["session_id"]
                except Exception as e:
                    self.relay.release(job_id, f"orphaned admitted job: cannot route ({e})")
                    resumed.append((job_id, "released-unroutable"))
                    continue
                admitted_after_ms = 0
                found = False
                try:
                    for m in self.oc.list_messages(sid):
                        if m.get("id") == admission_id:
                            admitted_after_ms = int((m.get("time") or {}).get("created", 0))
                            found = True
                            break
                except Exception:
                    found = False
                if not found:
                    self.relay.release(job_id, "orphaned admitted job: admission message not found in session")
                    resumed.append((job_id, "released-notfound"))
                    continue
                env = self.wait_for_result(job, sid, admission_id, admitted_after_ms,
                                           conversation_id=cid)
                if env.get("status") == "failed" and str(env.get("exact_error", "")).startswith("timeout"):
                    self.relay.release(job_id, env["exact_error"])
                    resumed.append((job_id, "released-timeout"))
                else:
                    self.relay.post_result(job_id, env)
                    resumed.append((job_id, "result-posted"))
        return resumed

    def _session_running(self, sid):
        """True/False from /api/session/active; None when unknown (no such API)."""
        fn = getattr(self.oc, "session_active", None)
        if fn is None:
            return None
        try:
            active = fn() or {}
        except Exception:
            return None
        return sid in active and active[sid].get("type") == "running"

    def _turn_finished(self, sid, admitted_after_ms):
        """True only when the session idle timestamp advanced past admission.

        Round-4 root cause: between model steps of a live turn the session
        can drop out of /api/session/active (or the check can be unknown),
        so running=False + settle captured interim text. time.idle only
        advances when a turn actually ends, so it is the reliable gate.
        Returns None when the client has no session_info (test doubles),
        False on lookup failure (keep waiting, never guess final).
        """
        fn = getattr(self.oc, "session_info", None)
        if fn is None:
            return None
        try:
            info = fn(sid) or {}
        except Exception:
            return False
        idle = int(((info.get("time") or {}).get("idle", 0)) or 0)
        if admitted_after_ms:
            return idle > admitted_after_ms
        return idle > 0

    def explicit_result(self, job_id):
        """Phase A: agent-authored kind=output event bound to this job.

        Authorship is stamped by the relay from the daemon token, not from
        the event body. Returns the body envelope dict, or None. Any run of
        report_result.py publishes exactly this event.
        """
        list_events = getattr(self.relay, "list_events", None)
        if list_events is None:
            return None
        # Incremental only: since=cursor, limit=50/page, <=3 pages per poll.
        # ETag/304 handled inside RelayClient.list_events (304 -> []).
        for _page in range(3):
            try:
                events = list_events(since=self._event_cursor, limit=50) or []
                if not events:
                    return None
                for e in events:
                    self._event_cursor = max(self._event_cursor, int(e.get("seq") or 0))
                    if e.get("kind") != "output" or e.get("job_id") != job_id:
                        continue
                    body = e.get("body")
                    if isinstance(body, str):
                        try:
                            body = json.loads(body)
                        except Exception:
                            continue
                    if isinstance(body, dict) and body.get("final_text"):
                        return body
                if len(events) < 50:
                    return None
            except CursorTooOld:
                self._event_cursor = 0  # rare explicit resync, next polls catch up
                return None
            except Exception:
                return None
        return None

    def _normalize_envelope(self, raw, job, sid, admission_id, conversation_id):
        """Build the protocol envelope; routing/authorship stay daemon-owned."""
        cid = conversation_id or job.get("conversation_id")
        env = {"job_id": job["job_id"], "admission_id": admission_id,
               "conversation_id": cid, "session_id": sid,
               "folder": job.get("folder", "."),
               "author_id": self.result_author_id(cid),
               "status": raw.get("status") or "done",
               "final_text": raw.get("final_text") or "",
               "files_changed": raw.get("files_changed") or [],
               "tests_run": [
                   t if isinstance(t, dict) else {"name": str(t), "result": "pass"}
                   for t in (raw.get("tests_run") or [])],
               "exact_error": raw.get("exact_error"),
               "artifact_links": raw.get("artifact_links") or [],
               "next_step": raw.get("next_step")}
        return env

    def wait_for_result(self, job, sid, admission_id, admitted_after_ms=0, conversation_id=None):
        """Capture the result: explicit relay event first, bounded inference fallback.

        Phase A removes the inference race. The agent that did the work runs
        report_result.py, which publishes a kind=output relay event bound to
        job_id; that event is authoritative and wins on the first poll.
        Session-message inference stays only as a bounded fallback inside
        result_inference_seconds (default 20s) — it can no longer fire
        twelve minutes later on an interim line. Routing and authorship are
        always daemon-owned, never body-asserted.
        """
        timeout = int(job.get("timeout_s", EXEC_TIMEOUT_SECS))
        settle = float(self.cfg.get("result_settle_seconds", 2))
        poll = float(self.cfg.get("result_poll_seconds", 2))
        inference_window = float(self.cfg.get("result_inference_seconds", 20))
        started = time.time()
        deadline = started + timeout
        last_lease_hb = time.time()
        stable_key = None
        stable_since = time.time()
        while time.time() < deadline:
            if time.time() - last_lease_hb > 60:
                try:
                    self.relay.heartbeat(self.heartbeat_payload())  # extends lease
                except Exception:
                    pass
                last_lease_hb = time.time()

            # Phase A primary path: agent-authored output event for this job.
            explicit = self.explicit_result(job["job_id"])
            if explicit is not None:
                return self._normalize_envelope(explicit, job, sid, admission_id, conversation_id)

            # Bounded fallback only: infer from session text early in the turn.
            if (time.time() - started) <= inference_window:
                try:
                    msgs = self.oc.list_messages(sid)
                except Exception:
                    msgs = []
                texts = []
                for m in msgs:
                    if m.get("type") != "assistant":
                        continue
                    if admitted_after_ms and int((m.get("time") or {}).get("created", 0)) < admitted_after_ms:
                        continue  # ignore earlier turns in a reused session
                    if not (m.get("time") or {}).get("completed"):
                        continue
                    for p in m.get("content") or []:
                        if p.get("type") == "text" and p.get("text"):
                            texts.append(p["text"])
                if texts:
                    key = hashlib.sha256(texts[-1].encode()).hexdigest() + f":{len(texts)}"
                    if key != stable_key:
                        stable_key = key
                        stable_since = time.time()
                    finished = self._turn_finished(sid, admitted_after_ms)
                    if finished is None:
                        # No session_info on this client (test doubles): fall back
                        # to running-state + settle.
                        running = self._session_running(sid)
                        finished = running is not True
                    settled = (time.time() - stable_since) >= settle
                    if finished and settled:
                        final = texts[-1]
                        raw = {}
                        try:
                            parsed = json.loads(final)
                            if isinstance(parsed, dict) and "final_text" in parsed:
                                raw = parsed
                        except Exception:
                            pass
                        return self._normalize_envelope(
                            raw if raw else {"final_text": final},
                            job, sid, admission_id, conversation_id)
            time.sleep(poll)
        cid = conversation_id or job.get("conversation_id")
        return {"job_id": job["job_id"], "admission_id": admission_id,
                "conversation_id": cid, "session_id": sid, "folder": job.get("folder", "."),
                "author_id": self.result_author_id(cid),
                "status": "failed", "final_text": "",
                "files_changed": [], "tests_run": [], "artifact_links": [],
                "exact_error": f"timeout after {timeout}s waiting for explicit result event",
                "next_step": "Man To to inspect session / run report_result.py"}

    def run(self, max_jobs=None):
        try:
            self.resume_orphans()
        except Exception:
            pass
        done = 0
        releases = {}  # job_id -> consecutive release count this run
        last_hb = 0.0
        claim_failures = 0
        while max_jobs is None or done < max_jobs:
            # Adaptive heartbeat: claim long-poll already spaces iterations
            # ~25s idle; skip a redundant heartbeat if one is <20s old.
            if time.time() - last_hb >= 20:
                try:
                    self.relay.heartbeat(self.heartbeat_payload())
                except Exception:
                    pass
                last_hb = time.time()
            try:
                job = self.relay.claim_next(25)
                claim_failures = 0
            except Exception:
                # Transport failure (dead mailbox, reset, timeout): back off
                # exponentially 5s..60s cap instead of hammering every 5s.
                claim_failures += 1
                delay = min(5 * (2 ** (claim_failures - 1)), 60)
                time.sleep(delay)
                continue
            if not job:
                continue
            result = self.process_one(job)
            done += 1
            if result.get("status") == "released":
                # Backoff before claiming again: a deterministic routing
                # error (unknown reuse) must not burn server attempts in
                # seconds. Exponential 10s..300s cap per consecutive release.
                n = releases.get(job["job_id"], 0) + 1
                releases[job["job_id"]] = n
                delay = release_backoff_delay(n)
                time.sleep(delay)
            else:
                releases.pop(job["job_id"], None)
        return done


def load_config(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("root", ROOT_DEFAULT)
    cfg.setdefault("state_dir", os.path.join(os.path.expanduser("~"), ".agent-relay"))
    # Worker mailbox migration: relay_base_url is just the mailbox URL.
    # worker_base_url is an accepted alias; RELAY_BASE_URL env wins over
    # both (no code change needed when the Worker URL is issued).
    # Reload behaviour: config is read once at process start; restart the
    # daemon to pick up a new mailbox URL.
    if not cfg.get("relay_base_url") and cfg.get("worker_base_url"):
        cfg["relay_base_url"] = cfg["worker_base_url"]
    env_url = os.environ.get("RELAY_BASE_URL")
    if env_url:
        cfg["relay_base_url"] = env_url
    return cfg


def pair_if_code(cfg, relay, config_path=None):
    """Pair once if config carries a one-time pairing_code.

    On success the code is cleared from the config file immediately (single
    use). On any failure the daemon keeps running (claim backoff retries)
    and the code stays for the next restart. Returns True if paired now.
    """
    code = cfg.get("pairing_code")
    if not code:
        return False
    import socket, sys
    try:
        relay.register_pairing(code, cfg.get("machine") or socket.gethostname())
    except Exception as e:
        print(f"daemon: pairing failed ({type(e).__name__}); will retry on restart",
              file=sys.stderr)
        return False
    cfg["pairing_code"] = ""
    if config_path and os.path.exists(config_path):
        try:
            with open(config_path, encoding="utf-8") as f:
                on_disk = json.load(f)
            on_disk["pairing_code"] = ""
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(on_disk, f, indent=1)
        except Exception:
            pass
    return True


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--check", action="store_true", help="validate config/folders, print root, exit")
    a = ap.parse_args()
    cfg = load_config(a.config)
    os.makedirs(cfg["state_dir"], exist_ok=True)
    if a.check:
        print(json.dumps({"root": cfg["root"], "root_exists": os.path.isdir(cfg["root"]),
                          "state_dir": cfg["state_dir"],
                          "current_session_registered": bool(cfg.get("current_session_id"))}, indent=1))
        raise SystemExit(0)
    token = ensure_token(cfg["state_dir"])
    relay = RelayClient(cfg["relay_base_url"], token)
    pair_if_code(cfg, relay, a.config)
    Daemon(cfg, relay, OpenCodeClient()).run()
