#!/usr/bin/env python3
"""Localhost project-view MVP for agent-relay.

Binds 127.0.0.1 ONLY (default port 47121). No inbound internet exposure.
Data: tries relay v3 contract (GET /relay/projects, /relay/events,
/relay/jobs — daemon-token auth, server-side only, token never sent to
the browser); falls back to local state (daemon conversations map +
loopback bus room history) and says so in the UI.

Composer ping/broadcast: manual browser typing is stamped human:manto
by channel; delivery goes to the loopback bus room via the human surface
identity (human@telegram token is read by the bus CLI itself, never by
this server). If the bus is unavailable the ping is echoed locally and
the response says so.

Run: python ui_server.py [--port 47121] [--config config.json]
"""
import argparse, datetime, json, os, re, subprocess, sys, time, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import daemon as dm
import identities as idm
import tasks as tsk
from bus_relay_bridge import parse_bus_history

LOCAL_EVENTS = []  # in-memory pings when bus unavailable
import time as _time_mod
_STARTED_AT = _time_mod.time()

_RELAY_CLIENT = None
_EVENT_CURSOR = 0
_EVENT_CACHE = []
_BUS_CURSOR = 0
_BUS_EVENT_CACHE = []
_BUS_HISTORY_LOCK = Lock()
BUS_HISTORY_LIMIT = 200


def relay_client(cfg):
    """One cached client per process so ETag state survives across polls."""
    global _RELAY_CLIENT
    if _RELAY_CLIENT is None:
        tok = dm.ensure_token(cfg["state_dir"])
        _RELAY_CLIENT = dm.RelayClient(cfg["relay_base_url"], tok)
    return _RELAY_CLIENT


def relay_try(cfg, path):
    return relay_client(cfg)._call("GET", path, timeout=4)


def fetch_events_incremental(cfg):
    """Events via since cursor (limit 50, ETag/304 inside RelayClient).

    Merges into the in-process cache; cursor advances only on success.
    410 CursorTooOld -> one explicit resync from 0, rarely. Returns cache copy.
    """
    global _EVENT_CURSOR, _EVENT_CACHE
    evs = []
    try:
        for _ in range(20):  # cold-start catch-up to head; steady-state is 1 page
            page = relay_client(cfg).list_events(since=_EVENT_CURSOR, limit=50) or []
            evs.extend(page)
            if len(page) < 50:
                break
            _EVENT_CURSOR = max(e.get("seq", 0) for e in page)
    except dm.CursorTooOld:
        _EVENT_CURSOR = 0
        _EVENT_CACHE = []
        evs = relay_client(cfg).list_events(since=0, limit=50) or []
    for e in evs:
        _EVENT_CURSOR = max(_EVENT_CURSOR, int(e.get("seq") or 0))
    if evs:
        seen = {e.get("seq") for e in _EVENT_CACHE}
        _EVENT_CACHE = [e for e in _EVENT_CACHE]
        for e in evs:
            if e.get("seq") not in seen:
                _EVENT_CACHE.append(e)
                seen.add(e.get("seq"))
        _EVENT_CACHE = _EVENT_CACHE[-80:]
    return list(_EVENT_CACHE)


def bus_history(cfg):
    bus = os.path.join(cfg.get("root", dm.ROOT_DEFAULT), "doing-projects", "agent-bus",
                       "target", "debug", "bus.exe")
    global _BUS_CURSOR, _BUS_EVENT_CACHE
    with _BUS_HISTORY_LOCK:
        if not os.path.exists(bus):
            return list(_BUS_EVENT_CACHE[-40:])
        try:
            out = subprocess.run([bus, "history", "--room", "#muse:verify",
                                  "--since", str(_BUS_CURSOR), "--limit", str(BUS_HISTORY_LIMIT)],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=8).stdout
        except Exception:
            return list(_BUS_EVENT_CACHE[-40:])
        events = [{"seq": m["seq"], "author_id": m["author_id"], "kind": m["kind"],
                   "conversation_id": "general", "body": m["body"]}
                  for m in parse_bus_history(out)]
        seen = {event.get("seq") for event in _BUS_EVENT_CACHE}
        for event in events:
            _BUS_CURSOR = max(_BUS_CURSOR, int(event.get("seq") or 0))
            if event.get("seq") not in seen:
                _BUS_EVENT_CACHE.append(unwrap_ui_message(event))
                seen.add(event.get("seq"))
        _BUS_EVENT_CACHE = _BUS_EVENT_CACHE[-80:]
        return list(_BUS_EVENT_CACHE[-40:])


def unwrap_ui_message(event):
    """Remove UI-only transport metadata from a received bus message."""
    result = dict(event)
    match = re.match(r"^\[ui id=([0-9a-f]+) ([^\]]+)\]\s?", str(result.get("body") or ""))
    if not match:
        return result
    result["message_id"] = match.group(1)
    fields = dict(part.split("=", 1) for part in match.group(2).split()
                  if "=" in part)
    if fields.get("conversation"):
        result["conversation_id"] = urllib.parse.unquote(fields["conversation"])
    if fields.get("to"):
        result["to"] = urllib.parse.unquote(fields["to"])
    if fields.get("scope"):
        result["scope"] = fields["scope"]
    result["body"] = str(result.get("body") or "")[match.end():]
    result["delivery_status"] = "Local bus receipt confirmed; recipient delivery and Cue wake unverified."
    return result


def merge_message_sources(relay_events, bus_events, local_events=None):
    """Merge relay, bus and local echoes without bridge duplicates."""
    merged = list(relay_events or [])
    for event in bus_events or []:
        seq, author, kind = event.get("seq"), event.get("author_id") or "", event.get("kind") or ""
        body = str(event.get("body") or "")
        duplicate = any(
            (str(remote.get("body") or "").startswith("[bus->relay] ") and
             f"seq={seq} from={author} kind={kind}\n" in str(remote.get("body") or "")) or
            (body.startswith("[relay->bus] ") and remote.get("seq") is not None and
             body.startswith(f"[relay->bus] seq={remote['seq']} author={remote.get('author_id')} "))
            for remote in relay_events or [])
        if not duplicate:
            merged.append(event)
    source_bodies = [str(event.get("body") or "") for event in merged]
    for event in (local_events or [])[-80:]:
        message_id = event.get("message_id")
        if message_id and any(message_id in body for body in source_bodies):
            continue
        merged.append(event)
        source_bodies.append(str(event.get("body") or ""))
    return merged


def bus_ping(cfg, text):
    bus = os.path.join(cfg.get("root", dm.ROOT_DEFAULT), "doing-projects", "agent-bus",
                       "target", "debug", "bus.exe")
    if not os.path.exists(bus):
        return False
    env = dict(os.environ, AGENT_ID="human@telegram")  # human surface token inside bus CLI
    r = subprocess.run([bus, "send", "--room", "#muse:verify", "--kind", "chat",
                        "--text", text], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=10, env=env)
    return r.returncode == 0


def collect_state(cfg):
    """Returns (source, projects, events). Relay v3 preferred, local fallback."""
    # --- try relay v3 contract ---
    try:
        proj = relay_try(cfg, "/relay/projects")
        projects = proj.get("projects") or proj.get("data") or []
        local_map = dm.ConversationMap(cfg["state_dir"]).data
        for p in projects:  # normalize conversation entries (ids or objects)
            norm = []
            for c in p.get("conversations") or []:
                if not isinstance(c, dict):
                    c = {"conversation_id": c, "session_id": None, "folder": None, "title": c}
                e = local_map.get(c.get("conversation_id")) or {}
                if not c.get("session_id"):
                    c["session_id"] = e.get("session_id")
                if not c.get("folder"):
                    c["folder"] = e.get("folder_rel")
                if not c.get("title") or c.get("title") == c.get("conversation_id"):
                    c["title"] = e.get("title") or c.get("title")
                norm.append(c)
            p["conversations"] = norm
        try:
            events = fetch_events_incremental(cfg)
        except Exception:
            events = list(_EVENT_CACHE)
        # Job input/output as events, so the view shows Muse instruction ->
        # local result even where no explicit event was emitted.
        try:
            jobs = (relay_try(cfg, "/relay/jobs?limit=20").get("jobs") or [])
            for j in reversed(jobs):
                events.append({"author_id": j.get("author_id") or "muse:cloud",
                               "kind": "message", "conversation_id": j.get("conversation_id"),
                               "job_id": j.get("job_id"),
                               "body": f"[{j.get('title') or j.get('job_id')}] {j.get('instruction', '')}"})
                res = j.get("result") or {}
                if res.get("final_text"):
                    events.append({"author_id": res.get("author_id") or "local:opencode:general",
                                   "kind": "message", "conversation_id": j.get("conversation_id"),
                                   "job_id": j.get("job_id"), "body": res["final_text"]})
        except Exception:
            pass
        if projects:
            merge_ui_conversations(projects, cfg["state_dir"])
            return "relay", projects, merge_message_sources(events, bus_history(cfg), LOCAL_EVENTS)
    except Exception:
        pass
    # --- local fallback ---
    cmap = dm.ConversationMap(cfg["state_dir"])
    convs = [{"conversation_id": cid, "session_id": e.get("session_id"),
              "folder": e.get("folder_rel", "."), "title": e.get("title")}
             for cid, e in sorted(cmap.data.items())]
    if cfg.get("current_session_id") and all(c["session_id"] != cfg["current_session_id"] for c in convs):
        convs.insert(0, {"conversation_id": cfg.get("general_conversation_id") or "general",
                         "session_id": cfg["current_session_id"],
                         "folder": cfg.get("current_folder_rel", "."),
                         "title": cfg.get("general_title") or "OpenCode general"})
    projects = [{"project_id": "agent-bus", "title": "agent-bus (general)",
                 "conversations": convs}]
    merge_ui_conversations(projects, cfg["state_dir"])
    events = merge_message_sources([], bus_history(cfg), LOCAL_EVENTS)
    return "local-fallback", projects, events


def identities_view(cfg):
    try:  # relay v3 registry preferred when live
        rel = relay_try(cfg, "/relay/identities").get("identities") or []
        if rel:
            return [{"agent_id": i.get("agent_id"), "display_name": i.get("display_name"),
                     "kind": i.get("kind"), "symbol": i.get("symbol"),
                     "color": (i.get("avatar") or {}).get("color") or i.get("color"),
                     "parent_id": i.get("parent_id"), "presence": validated_presence(i),
                     "last_seen": i.get("last_seen"), "harness": i.get("harness"),
                     "device": i.get("device"), "capabilities": i.get("capabilities"),
                     "trust": i.get("trust")} for i in rel]
    except Exception:
        pass
    seeds = idm.seed_identities(cfg.get("current_session_id", ""), cfg.get("general_title", ""))
    out = []
    for i in seeds:
        av = i.get("avatar") or {}
        out.append({"agent_id": i["agent_id"], "display_name": i["display_name"],
                    "kind": i["kind"], "symbol": i["symbol"], "color": av.get("color"),
                    "parent_id": i.get("parent_id"), "presence": validated_presence(i),
                    "last_seen": i.get("last_seen"), "harness": i.get("harness"),
                    "device": i.get("device"), "capabilities": i.get("capabilities"),
                    "trust": i.get("trust")})
    return out


_HEALTH_CACHE = {"ts": 0.0, "data": None}
HEALTH_TTL_S = 30


def health_summary(cfg, now=None):
    """Relay v5 status -> small health object. Cached 30s (egress discipline).

    Data source is the existing /relay/status only; no new external calls.
    """
    import time as _time
    now = _time.time() if now is None else now
    if _HEALTH_CACHE["data"] is not None and now - _HEALTH_CACHE["ts"] < HEALTH_TTL_S:
        return _HEALTH_CACHE["data"]
    try:
        st = relay_try(cfg, "/relay/status")
    except Exception as e:
        err = {"error": str(e)[:160], "version": None, "egress": None}
        _HEALTH_CACHE.update(ts=now, data=err)  # cache failures too (dead relay)
        return err
    daemon = st.get("daemon") or {}
    jobs = st.get("jobs") or {}
    egress = st.get("egress") or {}

    def _fresh(entry):
        if entry.get("fresh") is not None:
            return bool(entry.get("fresh"))
        try:
            from datetime import datetime, timezone
            ref = datetime.strptime(st.get("server_time"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            hb = datetime.strptime(entry.get("last_heartbeat"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            return (ref - hb).total_seconds() < 180
        except Exception:
            return None

    out = {
        "version": st.get("version"),
        "server_time": st.get("server_time"),
        "daemons": [{"agent_id": d.get("agent_id"), "machine": d.get("machine"),
                     "fresh": _fresh(d), "last_heartbeat": d.get("last_heartbeat")}
                    for d in (daemon.get("daemons") or [])],
        "local_daemon_fresh": daemon.get("fresh"),
        "jobs_by_state": jobs.get("by_state") or {},
        "pending": jobs.get("pending"),
        "dead": jobs.get("dead"),
        "dead_letter_alerts": (st.get("events") or {}).get("dead_letter_alerts"),
        "egress": {"month": egress.get("month"),
                   "bytes_out_estimate": egress.get("bytes_out_estimate"),
                   "budget_bytes": egress.get("budget_bytes"),
                   "pct": egress.get("pct"), "level": egress.get("level")},
        "caps": st.get("caps") or {},
    }
    _HEALTH_CACHE.update(ts=now, data=out)
    return out


def _timestamp_epoch(value):
    """Parse relay epoch timestamps and ISO-8601 timestamps without guessing."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        try:
            return float(raw)
        except ValueError:
            try:
                parsed = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=datetime.timezone.utc)
                return parsed.timestamp()
            except ValueError:
                return None
    return None

def validated_presence(identity, now=None):
    if identity.get("disabled") is True or identity.get("presence") == "disabled" or identity.get("agent_id") == "vm:perihel":
        return "disabled"
    presence = identity.get("presence")
    seen = _timestamp_epoch(identity.get("last_seen"))
    age = (time.time() if now is None else now) - seen if seen is not None else None
    return presence if presence in ("online", "busy", "idle") and age is not None and -5 <= age <= 90 else "offline"

def task_status_summary(value):
    known = {
        "pending": ("queued", "Queued", "Work is waiting to start."),
        "queued": ("queued", "Queued", "Work is waiting to start."),
        "running": ("in_progress", "In progress", "Work is underway."),
        "active": ("in_progress", "In progress", "Work is underway."),
        "done": ("completed", "Completed", "Work is marked complete."),
        "completed": ("completed", "Completed", "Work is marked complete."),
        "succeeded": ("completed", "Completed", "Work is marked complete."),
        "failed": ("blocked", "Blocked", "Progress needs attention."),
        "blocked": ("blocked", "Blocked", "Progress needs attention."),
        "blocked-approval": ("awaiting_approval", "Awaiting approval", "The next step is waiting for approval."),
        "approved": ("approved", "Approved", "Approval was recorded."),
        "rejected": ("declined", "Declined", "The request was declined."),
        "expired": ("expired", "Expired", "The approval window has expired."),
    }
    code, label, rationale = known.get(str(value or "").lower(), ("unknown", "Status unavailable", "No recognized status was recorded."))
    return {"status_code": code, "status": label, "rationale": rationale}

def ui_conversation_store(state_dir):
    try:
        with open(os.path.join(state_dir, "ui-conversations.json"), encoding="utf-8") as f:
            data = json.load(f)
        return [item for item in data if isinstance(item, dict) and isinstance(item.get("conversation_id"), str)]
    except (OSError, ValueError, TypeError):
        return []

def create_ui_conversation(state_dir, requested_title=""):
    conversations = ui_conversation_store(state_dir)
    title = re.sub(r"[\x00-\x1f\x7f]", " ", str(requested_title or "")).strip()[:100]
    if not title:
        title = f"New conversation {len(conversations) + 1}"
    item = {"conversation_id": "ui-" + uuid.uuid4().hex[:24], "title": title,
            "folder": ".", "session_id": None, "created_at": time.time()}
    conversations.append(item)
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    target = os.path.join(state_dir, "ui-conversations.json")
    temporary = target + f".{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(conversations[-200:], f, ensure_ascii=False, indent=1)
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return item

def merge_ui_conversations(projects, state_dir):
    additions = ui_conversation_store(state_dir)
    if not additions:
        return projects
    target = next((p for p in projects if p.get("project_id") == "agent-bus"), None)
    if target is None and projects:
        target = projects[0]
    if target is None:
        target = {"project_id": "agent-bus", "title": "agent-bus (general)", "conversations": []}
        projects.append(target)
    current = target.setdefault("conversations", [])
    ids = {c.get("conversation_id") if isinstance(c, dict) else c for c in current}
    current.extend(item for item in additions if item["conversation_id"] not in ids)
    return projects

def rank_conversation_search(query, projects, events):
    q = str(query or "").strip().casefold()
    if not q:
        return []
    conversations, bodies = {}, {}
    for project in projects or []:
        for item in project.get("conversations") or []:
            conv = item if isinstance(item, dict) else {"conversation_id": str(item), "title": str(item)}
            if conv.get("conversation_id"):
                conversations[conv["conversation_id"]] = conv
    for event in events or []:
        cid = event.get("conversation_id") or "general"
        if cid in conversations:
            bodies[cid] = bodies.get(cid, "") + "\n" + str(event.get("body") or event.get("final_text") or "")
    results = []
    for cid, conv in conversations.items():
        title = str(conv.get("title") or cid)
        low_id, low_title, body = cid.casefold(), title.casefold(), bodies.get(cid, "")
        low_body, score, match, snippet = body.casefold(), 0, "", ""
        if low_id == q: score, match = 1200, "ID"
        elif low_id.startswith(q): score, match = 900, "ID"
        elif q in low_id: score, match = 750, "ID"
        elif low_title == q: score, match = 700, "title"
        elif low_title.startswith(q): score, match = 600, "title"
        elif any(word.startswith(q) for word in low_title.split()): score, match = 500, "title"
        elif q in low_title: score, match = 400, "title"
        elif q in low_body:
            score, match = 100, "message"
            at = low_body.index(q)
            snippet = re.sub(r"\s+", " ", body[max(0, at - 55):at + len(q) + 90]).strip()
        if score:
            results.append({"conversation_id": cid, "title": title, "score": score,
                            "match": match, "snippet": snippet})
    return sorted(results, key=lambda item: (-item["score"], item["conversation_id"]))[:30]

def capability_cards(cfg):
    """Machine-readable capability cards (loopback JSON + sidebar source)."""
    folders = sorted({e.get("folder_rel", ".")
                      for e in dm.ConversationMap(cfg["state_dir"]).data.values()})
    cards = []
    for i in identities_view(cfg):
        cards.append({
            "agent_id": i["agent_id"], "display_name": i["display_name"],
            "harness": i.get("harness"), "device": i.get("device"),
            "capabilities": i.get("capabilities") or [],
            "presence": i.get("presence"), "last_seen": i.get("last_seen"),
            "trust": i.get("trust"), "folder_scopes": folders or ["."],
            "parent_id": i.get("parent_id"),
        })
    return cards


def tasks_summary(cfg):
    task_store = tsk.TaskStore(cfg["state_dir"])
    store = task_store.data
    return {"subtasks": [task_status_summary(s.get("status")) for s in store.get("subtasks", {}).values()],
            "approvals": [task_status_summary(a.get("state")) for a in store.get("approvals", {}).values()],
            "assignments": [{"status_code": "assigned", "status": "Assigned",
                             "rationale": "Assignment recorded; execution status is not verified."}
                            for _ in store.get("assignments", [])[-10:]],
            "todos": [task_status_summary("done" if todo.get("done") else "pending")
                      for todo in task_store.list_todos()],
            "bid_notices": [{"status_code": "notice_only", "status": "Notice only",
                             "rationale": "Notice only; no automatic reassignment."}
                            for _ in store.get("bid_notices", [])[-10:]]}


MAX_EVENTS = 80
MAX_BODY_CHARS = 20000


def cap_events(events):
    """Payload cap: last MAX_EVENTS, each body truncated server-side."""
    out = []
    for e in events[-MAX_EVENTS:]:
        e = dict(e)
        body = e.get("body") or ""
        if len(body) > MAX_BODY_CHARS:
            e["body"] = body[:MAX_BODY_CHARS]
            e["body_truncated"] = True
        out.append(e)
    return out


PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_page.html"), encoding="utf-8").read()

class Handler(BaseHTTPRequestHandler):
    cfg = {}

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _vendor(self, rel):
        """Serve vendored libs loopback-only. Allowlist by extension + realpath."""
        import urllib.parse
        rel = urllib.parse.unquote(rel)
        if ".." in rel.split("/") or rel.startswith("/"):
            return self._json({"ok": False, "error": "bad path"}, 404)
        exts = {".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2"}
        ext = os.path.splitext(rel)[1].lower()
        if ext not in exts:
            return self._json({"ok": False, "error": "not found"}, 404)
        base = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
        path = os.path.realpath(os.path.join(base, rel))
        if not path.startswith(base + os.sep) or not os.path.isfile(path):
            return self._json({"ok": False, "error": "not found"}, 404)
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", exts[ext])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def _reject_untrusted_host(self):
        host = self.headers.get("Host", "")
        try:
            if not re.fullmatch(r"(?i)(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host):
                raise ValueError("invalid or non-loopback host")
            parsed = urllib.parse.urlsplit("//" + host)
            hostname = (parsed.hostname or "").lower()
            port = parsed.port  # Reject malformed/out-of-range ports.
            if port is not None and not 1 <= port <= 65535:
                raise ValueError("invalid port")
            if parsed.username is not None or parsed.password is not None or hostname not in ("127.0.0.1", "localhost"):
                raise ValueError("non-loopback host")
        except ValueError:
            self._json({"ok": False, "error": "loopback host required"}, 403)
            return True
        origin = self.headers.get("Origin")
        if origin:
            try:
                parsed_origin = urllib.parse.urlsplit(origin)
                _ = parsed_origin.port
                if (parsed_origin.scheme != "http" or parsed_origin.username is not None or
                    parsed_origin.password is not None or parsed_origin.hostname not in ("127.0.0.1", "localhost") or
                    parsed_origin.path or parsed_origin.query or parsed_origin.fragment or
                    parsed_origin.netloc.lower() != host.lower()):
                    raise ValueError("cross-origin request")
            except ValueError:
                self._json({"ok": False, "error": "same-origin request required"}, 403)
                return True
        return False
    def do_GET(self):
        if self._reject_untrusted_host():
            return
        if self.path in ("/", "/index.html"):
            body = PAGE.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers(); self.wfile.write(body)
        elif self.path in ("/.well-known/agent-card.json", "/agent-card.json"):
            card_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent-card.json")
            try:
                with open(card_path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception:
                self._json({"ok": False, "error": "agent card unavailable"}, 404)
        elif self.path.startswith("/vendor/"):
            self._vendor(self.path[len("/vendor/"):].split("?")[0])
        elif urllib.parse.urlsplit(self.path).path == "/api/search":
            source, projects, events = collect_state(self.cfg)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("q", [""])[0]
            self._json({"query": query, "results": rank_conversation_search(query, projects, events)})
        elif urllib.parse.urlsplit(self.path).path == "/api/state":
            source, projects, events = collect_state(self.cfg)
            self._json({"source": source, "projects": projects, "events": cap_events(events),
                        "identities": identities_view(self.cfg),
                        "health": health_summary(self.cfg),
                        "tasks": tasks_summary(self.cfg)})
        elif self.path.startswith("/api/ping-local"):
            import time as _t
            self._json({"ok": True, "service": "project-view",
                        "uptime_s": round(_t.time() - _STARTED_AT, 1),
                        "time": int(_t.time())})
        elif self.path.startswith("/api/capabilities"):
            self._json({"capabilities": capability_cards(self.cfg)})
        elif self.path.startswith("/api/tasks"):
            self._json(tasks_summary(self.cfg))
        else:
            self._json({"ok": False, "error": "not found"}, 404)

    def _relay_event(self, kind, body, mentions=None):
        try:
            r = relay_client(self.cfg)._call("POST", "/relay/events", {
                "project_id": "agent-bus", "kind": kind, "visibility": "project",
                "mentions": mentions or [], "body": body}, timeout=15)
            return {"seq": r.get("seq"), "event_id": r.get("event_id")}
        except Exception as e:
            return {"error": str(e)[:200]}

    def _task_post(self, req):
        author = req.get("author_id") or "human:manto"
        if author not in ("human:manto", "computer:manto", "phone:manto"):
            return self._json({"ok": False, "error": f"channel cannot stamp author {author!r}"}, 403)
        store = tsk.TaskStore(self.cfg["state_dir"])
        if self.path == "/api/todo":
            action = str(req.get("action") or "add")
            if action == "toggle":
                try:
                    rec = store.set_todo_done(str(req.get("id") or ""),
                                               bool(req.get("done", True)))
                except KeyError:
                    return self._json({"ok": False, "error": "unknown todo id"}, 400)
                return self._json({"ok": True, "record": rec})
            if action == "delete":
                return self._json({"ok": True,
                                   "deleted": store.delete_todo(str(req.get("id") or ""))})
            due = req.get("due_at")
            if isinstance(due, str) and due:
                try:
                    from datetime import datetime
                    due = datetime.fromisoformat(due).timestamp()
                except Exception:
                    return self._json({"ok": False, "error": "bad due_at"}, 400)
            try:
                rec = store.add_todo(req.get("text") or "", due_at=due, author=author)
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            return self._json({"ok": True, "record": rec})
        if self.path == "/api/assign":
            assignee = str(req.get("assignee") or "local:opencode:general")[:200]
            text = str(req.get("text") or "")[:4000]
            if not text.strip():
                return self._json({"ok": False, "error": "empty text"}, 400)
            rec = store.assign_direct(text, assignee, author)
            ev = self._relay_event("message", f"[direct-assign] to={assignee} by={author}: {text}")
            return self._json({"ok": True, "record": rec, "event": ev})
        if self.path == "/api/bid-notice":
            text = str(req.get("text") or "")[:4000]
            if not text.strip():
                return self._json({"ok": False, "error": "empty text"}, 400)
            rec = store.bid_notice(text, author)
            ev = self._relay_event("message", f"[bid-notice] by={author}: {text} (notice only, no auto-assign)")
            return self._json({"ok": True, "record": rec, "event": ev})
        # /api/approve
        job_id = str(req.get("job_id") or "")
        if not job_id:
            return self._json({"ok": False, "error": "job_id required"}, 400)
        try:
            rec = store.decide_approval(job_id, bool(req.get("approve", True)), author)
        except (KeyError, ValueError) as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        ev = self._relay_event("message", f"[approval] job={job_id} {rec['decision']} by={author}")
        return self._json({"ok": True, "record": rec, "event": ev})

    def do_POST(self):
        if self._reject_untrusted_host():
            return
        if self.path not in ("/api/ping", "/api/conversations", "/api/assign", "/api/bid-notice", "/api/approve", "/api/todo"):
            return self._json({"ok": False, "error": "not found"}, 404)
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0:
                raise ValueError()
        except ValueError:
            return self._json({"ok": False, "error": "invalid content length"}, 400)
        if n > 65536:
            return self._json({"ok": False, "error": "request body too large"}, 413)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"ok": False, "error": "bad json"}, 400)
        if not isinstance(req, dict):
            return self._json({"ok": False, "error": "bad json"}, 400)
        if self.path == "/api/conversations":
            conversation = create_ui_conversation(self.cfg["state_dir"], req.get("title", ""))
            return self._json({"ok": True, "conversation": conversation}, 201)
        if self.path in ("/api/assign", "/api/bid-notice", "/api/approve", "/api/todo"):
            return self._task_post(req)
        # Channel stamp: manual browser typing defaults human:manto; picker may
        # only choose human/human-device identities (UI offers only those).
        author = req.get("author_id") or "human:manto"
        if author not in ("human:manto", "computer:manto", "phone:manto"):
            return self._json({"ok": False, "error": f"channel cannot stamp author {author!r}"}, 403)
        scope = "broadcast" if req.get("scope") == "broadcast" else "conversation"
        conversation_id = str(req.get("conversation_id") or self.cfg.get("general_conversation_id") or "general")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", conversation_id):
            return self._json({"ok": False, "error": "invalid conversation_id"}, 400)
        recipient = str(req.get("to") or "muse:cloud")
        allowed_recipients = {"local:opencode:general", "muse:cloud", "Cue local", "Cue VM", "oracle-micro1 VM", "human:manto"}
        if recipient not in allowed_recipients:
            return self._json({"ok": False, "error": "unknown or unavailable recipient"}, 400)
        text = str(req.get("text") or "")[:4000]
        if not text.strip():
            return self._json({"ok": False, "error": "empty text"}, 400)
        message_id = uuid.uuid4().hex
        wire = (f"[ui id={message_id} scope={scope} from={urllib.parse.quote(author, safe='')} "
                f"to={urllib.parse.quote(recipient, safe='')} conversation={urllib.parse.quote(conversation_id, safe='')}] {text}")
        delivered = bus_ping(self.cfg, wire)
        delivery_status = ("Local bus command accepted; recipient delivery and Cue wake unverified."
                           if delivered else "Local echo only; bus receipt, recipient delivery, and Cue wake unverified.")
        ev = {"author_id": author, "kind": "message", "conversation_id": conversation_id,
              "to": recipient, "body": text, "scope": scope, "message_id": message_id,
              "delivery_status": delivery_status}
        if not delivered:
            LOCAL_EVENTS.append(ev)
            del LOCAL_EVENTS[:-80]
        self._json({"ok": True, "delivered_via": "local-bus" if delivered else "local-echo",
                    "delivery_status": delivery_status, "message_id": message_id,
                    "author_id": author, "scope": scope, "conversation_id": conversation_id,
                    "to": recipient})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47121)
    ap.add_argument("--config", default="config.json")
    a = ap.parse_args()
    Handler.cfg = dm.load_config(a.config)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"agent-relay ui on http://127.0.0.1:{a.port}/ (loopback only)")
    srv.serve_forever()


if __name__ == "__main__":
    main()
