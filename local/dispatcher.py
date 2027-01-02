#!/usr/bin/env python3
"""Local dispatcher + lineup dashboard for the agent-relay mailbox.

One loopback page to (a) summon any harness — mailbox daemon, local OpenCode,
or a desktop app — with a chosen model/agent and a fallback chain, and (b) see
the whole lineup: which daemon is fresh, who links to whom, which project maps
to which online URL, and the conversation/session ids per harness.

Binds 127.0.0.1 ONLY (default port 47140). No inbound internet exposure.
Run: python dispatcher.py [--port 47140] [--lineup lineup.json]

Mailbox auth is the ZCode orchestrator token (read from the file named in
lineup.json at request time, never logged, never sent to the browser). Jobs are
created through POST /relay/jobs; fallback re-assigns only while the job is
still pending and unclaimed (checked immediately before POST /assign, as the
Worker's assign does not guard state itself).
"""
import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PAGE = HERE / "dispatcher_page.html"
JOB_TYPES = {"ping", "task", "summarise_file", "code_change", "build_test", "local_check", "question"}
SUMMONABLE = {"mailbox", "local-opencode", "desktop-a11y", "desktop-focus"}
ALLOWED_LAUNCH = ("cue://", "manus://", "workbuddy-ai://", "zcode://", "opencode://",
                  "http://127.0.0.1:", "http://localhost:", "https://")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class WorkerError(Exception):
    def __init__(self, status, body):
        super().__init__(f"worker {status}: {str(body)[:300]}")
        self.status = status
        self.body = body


# ---------------------------------------------------------------- config
def load_lineup(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def mailbox_token(cfg):
    p = cfg["mailbox"]["token_file"]
    with open(p, encoding="utf-8") as f:
        tok = f.read().strip()
    if len(tok) < 32:
        raise WorkerError(0, "daemon token missing or too short")
    return tok


def worker(cfg, method, path, body=None, timeout=20):
    """One authenticated call to the Cloudflare Worker mailbox."""
    base = cfg["mailbox"]["base_url"].rstrip("/")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": f"Bearer {mailbox_token(cfg)}",
        "Content-Type": "application/json",
        # Cloudflare rejects urllib's default UA with 403 error 1010.
        "User-Agent": cfg["mailbox"].get("user_agent", "agent-relay/5"),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            raise WorkerError(e.code, json.loads(raw))
        except json.JSONDecodeError:
            raise WorkerError(e.code, raw)
    except urllib.error.URLError as e:
        raise WorkerError(0, f"mailbox unreachable: {e.reason}")


# ---------------------------------------------------------------- live state
def tcp_open(port, host="127.0.0.1", timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


_CACHE = {}


def cached(key, ttl, fn):
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        val = fn()
    except Exception as e:  # keep the page alive when a probe fails
        val = {"error": str(e)[:200]}
    _CACHE[key] = (time.time(), val)
    return val


def opencode_cmd(cfg):
    return cfg["local"].get("opencode_cmd", "opencode.cmd")


def opencode_api(cfg, method, path, body=None, timeout=40):
    argv = [opencode_cmd(cfg), "api", method, path]
    if body is not None:
        argv += ["--data", json.dumps(body)]
    r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(f"opencode api {method} {path} failed: {(r.stdout + r.stderr)[:300]}")
    if not r.stdout.strip():
        raise RuntimeError(f"opencode api {method} {path} returned no JSON")
    return json.loads(r.stdout)


def opencode_info(cfg):
    """Service info (version, dynamic port) — cached a minute."""
    return cached("oc_info", 60, lambda: opencode_api(cfg, "GET", "/api/info").get("info")
                  or opencode_api(cfg, "GET", "/api/info"))


def opencode_options(cfg):
    """Providers → models (GET /api/model, v2 shape: id = providerID/modelID) and agents."""
    def fetch():
        models = opencode_api(cfg, "GET", "/api/model")
        models = models.get("data", models) if isinstance(models, dict) else models
        by_prov = {}
        for m in models or []:
            if m.get("type") and m.get("type") != "chat":
                continue
            pid = m.get("providerID") or (m.get("id") or "").split("/")[0]
            by_prov.setdefault(pid, []).append({"id": m.get("id") or m["modelID"], "label": m.get("name") or m.get("modelID")})
        providers = [{"id": p, "models": sorted(ms, key=lambda x: x["label"])} for p, ms in sorted(by_prov.items())]
        ag = opencode_api(cfg, "GET", "/api/agent")
        agents = [{"id": a.get("name"), "label": f"{a.get('name')} ({a.get('mode')})"}
                  for a in (ag.get("data") or []) if a.get("name")]
        return {"providers": providers, "agents": agents}
    return cached("oc_options", 300, fetch)


def desktop_running(cfg, h):
    proc = (h.get("process") or "").lower()

    def check():
        r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {h.get('process')}.exe", "/NH"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=15, creationflags=NO_WINDOW)
        return {"running": proc and proc in r.stdout.lower()}
    return cached(f"proc:{proc}", 10, check)


def live_mailbox(cfg):
    def get(path):
        return worker(cfg, "GET", path, timeout=15)
    out = {}
    for key, path in (("status", "/relay/status"), ("identities", "/relay/identities"),
                      ("jobs", "/relay/jobs?limit=60"), ("projects", "/relay/projects")):
        try:
            out[key] = get(path)
        except WorkerError as e:
            out[key] = {"error": str(e)}
    return out


def live_state(cfg):
    mb = live_mailbox(cfg)
    services = []
    for s in cfg.get("local_services", []):
        port = s.get("port")
        if s.get("dynamic_port"):
            info = opencode_info(cfg)
            url = (info.get("urls") or [None])[0] if isinstance(info, dict) else None
            m = re.search(r":(\d+)", url or "")
            port = int(m.group(1)) if m else None
            services.append({**s, "port": port, "url": url or s.get("url"), "up": bool(url)})
            continue
        services.append({**s, "up": tcp_open(port) if port else False})
    desktops = {h["id"]: desktop_running(cfg, h) for h in cfg["harnesses"] if h["kind"].startswith("desktop")}
    return {"mailbox": mb, "services": services, "desktops": desktops,
            "opencode": opencode_info(cfg), "now": iso_now()}


def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_lineup(cfg):
    """Static lineup + live mailbox state → one object for the page."""
    state = live_state(cfg)
    mb = state["mailbox"]
    daemons = (mb.get("status") or {}).get("daemons") or {}
    idents = mb.get("identities") or {}
    if isinstance(idents, dict) and "identities" in idents:
        idents = idents["identities"]
    jobs = (mb.get("jobs") or {}).get("jobs") or []
    by_state = {}
    for j in jobs:
        by_state[j.get("state")] = by_state.get(j.get("state"), 0) + 1
    harnesses = []
    for h in cfg["harnesses"]:
        d = daemons.get(h.get("identity") or "", None)
        fresh = bool(d and d.get("fresh")) if d else None
        desktop = state["desktops"].get(h["id"])
        presence = ("fresh" if fresh else "stale") if fresh is not None else \
                   ("running" if desktop and desktop.get("running") else ("closed" if desktop else "n/a"))
        harnesses.append({**h, "presence": presence, "daemon": d,
                          "assignable": h.get("assignable", True) and bool(h.get("identity")),
                          "open_jobs": sum(1 for j in jobs if j.get("assignee_id") == h.get("identity")
                                           and j.get("state") in ("pending", "claimed", "admitted", "working"))})
    return {"harnesses": harnesses, "links": cfg["links"], "services": state["services"],
            "projects": cfg["projects"], "conversations": cfg["conversations"],
            "mailbox": {"status": mb.get("status"), "identities": idents, "jobs": jobs[:40],
                        "jobs_by_state": by_state, "projects": mb.get("projects"),
                        "errors": {k: v["error"] for k, v in mb.items() if isinstance(v, dict) and "error" in v}},
            "opencode": state["opencode"], "now": state["now"]}


# ---------------------------------------------------------------- dispatch
class Store:
    """Dispatch records in <state_dir>/dispatches.json (newest first)."""

    def __init__(self, state_dir):
        self.path = Path(state_dir) / "dispatches.json"
        self.lock = threading.Lock()
        self.data = []
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f) or []
        except Exception:
            self.data = []

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data[:200], f, indent=1)

    def put(self, rec):
        with self.lock:
            self.data = [r for r in self.data if r["id"] != rec["id"]] + [rec]
            self.data.sort(key=lambda r: r["created_at"], reverse=True)
            self.save()
            return rec

    def get(self, did):
        with self.lock:
            return next((r for r in self.data if r["id"] == did), None)

    def all(self):
        with self.lock:
            return list(self.data)


def by_id(cfg):
    return {h["id"]: h for h in cfg["harnesses"]}


def plan_chain(req, cfg):
    """Validate the request and return the ordered list of harness dicts."""
    hs = by_id(cfg)
    first = req.get("harness")
    if first not in hs:
        raise ValueError(f"unknown harness {first!r}")
    chain = [hs[first]]
    for fid in req.get("fallback") or []:
        h = hs.get(fid)
        if not h:
            raise ValueError(f"unknown fallback harness {fid!r}")
        if h["id"] not in [c["id"] for c in chain]:
            chain.append(h)
    if len(chain) > 5:
        raise ValueError("fallback chain too long (max 5 harnesses)")
    for h in chain:
        if h.get("summon") not in SUMMONABLE:
            raise ValueError(f"{h['label']} cannot be summoned")
    if not chain[0].get("summon", "").startswith("mailbox") and len(chain) > 1:
        raise ValueError("fallback chains apply to mailbox harnesses only")
    for h in chain:
        if h.get("summon") == "mailbox" and not h.get("identity"):
            raise ValueError(f"{h['label']} has no mailbox identity")
        if len(chain) > 1 and h.get("summon") != "mailbox":
            raise ValueError(f"{h['label']} is not a mailbox harness; only mailbox harnesses can sit in a fallback chain")
    return chain


def parse_model(model):
    """'provider/model' → {providerID, modelID}; anything else → None."""
    if not model or "/" not in model:
        return None
    p, m = model.split("/", 1)
    return {"providerID": p, "modelID": m}


def build_job(cfg, h, req, chain, did):
    title = req.get("title") or (req.get("prompt") or "")[:60]
    tag = " · ".join(x for x in [h["label"], req.get("model") or None, req.get("agent") or None] if x)
    proof = bool(req.get("proof")) and h.get("proof_instruction")
    instruction = h["proof_instruction"] if proof else req["prompt"]
    return {
        "job_id": f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-zcode-dispatch-{did[-6:]}",
        "project_id": cfg["mailbox"].get("project_id", "agent-bus"),
        "conversation_id": h.get("conversation_id") or None,
        "folder": ".",
        "session_mode": h.get("session_mode") or "new",
        "type": "task" if proof else (req.get("type") if req.get("type") in JOB_TYPES else "task"),
        "title": (f"proof ping [{tag}]" if proof else f"{title[:150]} [{tag}]")[:200],
        "instruction": instruction,
        "assignee_id": h["identity"],
        "allow_write": False if proof else bool(req.get("allow_write")),
        "allow_network": False if proof else bool(req.get("allow_network")),
        "approval_required": False,
        # Persisted by the Worker since PR 27: harness/model/agent are bounded
        # strings, fallback_chain is a list of known assignee identity ids.
        "dispatch": {"harness": h["id"], "model": req.get("model") or None, "agent": req.get("agent") or None,
                     "fallback_chain": [c["identity"] for c in chain[1:]],
                     "claim_timeout_seconds": int(req.get("claim_timeout_seconds") or 90),
                     "dispatch_id": did},
    }


def start_dispatch(cfg, req, store):
    prompt = (req.get("prompt") or "").strip()
    if not prompt and not req.get("proof"):
        raise ValueError("prompt required")
    if len(prompt) > 30000:
        raise ValueError("prompt too large")
    req["prompt"] = prompt
    chain = plan_chain(req, cfg)
    first = chain[0]
    if req.get("proof"):
        # Proof pings are only defined for mailbox harnesses with a known
        # read-only instruction (Oracle today).
        if first.get("summon") != "mailbox" or not first.get("proof_instruction"):
            raise ValueError(f"{first['label']} has no proof instruction")
        req["prompt"] = first["proof_instruction"]
    did = uuid.uuid4().hex[:12]
    rec = {"id": did, "created_at": iso_now(), "harness": first["id"], "chain": [c["id"] for c in chain],
           "model": req.get("model") or None, "agent": req.get("agent") or None, "type": req.get("type") or "task",
           "prompt": prompt[:500], "claim_timeout_seconds": int(req.get("claim_timeout_seconds") or 90),
           "status": "created", "job_id": None, "history": [{"at": iso_now(), "event": "created"}]}
    kind = first.get("summon")
    if kind == "mailbox":
        job = build_job(cfg, first, req, chain, did)
        try:
            out = worker(cfg, "POST", "/relay/jobs", job)
        except WorkerError as e:
            rec["status"] = "failed"
            rec["history"].append({"at": iso_now(), "event": f"create failed: {e}"})
            store.put(rec)
            raise
        rec["job_id"] = job["job_id"]
        rec["status"] = "pending"
        rec["history"].append({"at": iso_now(), "event": f"job {job['job_id']} assigned to {first['identity']}"})
        store.put(rec)
        if len(chain) > 1:
            threading.Thread(target=watch_fallback, args=(cfg, rec, chain, store), daemon=True).start()
    elif kind == "local-opencode":
        rec = summon_opencode(cfg, first, req, rec, store)
    else:
        rec = summon_desktop(cfg, first, req, rec, store)
    return rec


def should_reassign(job, idx, chain_len, elapsed, timeout):
    """Fallback decision, kept pure so it can be tested.

    Only ever re-assign while the job is still pending, unclaimed and untried,
    after the per-harness timeout, and only while a next harness exists. The
    Worker's assign does not guard state, so callers check this right before
    POST /assign. Once claimed/admitted/done/failed the fallback stops.
    """
    if idx + 1 >= chain_len:
        return False
    if elapsed < timeout:
        return False
    return job.get("state") == "pending" and not job.get("claimed_by") and not job.get("attempts")


def watch_fallback(cfg, rec, chain, store):
    """Hand the job down the chain while it stays pending and unclaimed.

    Each assignee gets its own full timeout window. The dispatch is only marked
    unclaimed when the LAST member has also timed out and the job is still
    pending; any other state change (claimed/admitted/done/input_required/...)
    ends the watcher with that state recorded.
    """
    timeout = rec["claim_timeout_seconds"]
    assigned_at = time.time()
    idx = 0
    while True:
        time.sleep(5)
        cur = store.get(rec["id"]) or rec
        if cur.get("status") != "pending":
            return
        try:
            job = worker(cfg, "GET", f"/relay/jobs/{rec['job_id']}")
        except WorkerError as e:
            cur["history"].append({"at": iso_now(), "event": f"poll failed: {e}"})
            store.put(cur)
            continue
        st = job.get("state")
        if st != "pending":
            _record_state(cur, job, st)
            store.put(cur)
            return
        elapsed = time.time() - assigned_at
        if elapsed < timeout:
            continue
        if not should_reassign(job, idx, len(chain), elapsed, timeout):
            if idx + 1 >= len(chain):
                cur["status"] = "unclaimed"
                cur["history"].append({"at": iso_now(), "event": f"fallback chain exhausted; job still pending on {chain[-1]['identity']} (a late claim will still be picked up)"})
                store.put(cur)
                return
            continue
        nxt = chain[idx + 1]
        try:
            worker(cfg, "POST", f"/relay/jobs/{rec['job_id']}/assign", {"assignee_id": nxt["identity"]})
        except WorkerError as e:
            # 409 = the Worker's assign guard: someone claimed between our poll
            # and the re-assign. That is the good outcome; keep watching.
            cur["history"].append({"at": iso_now(), "event": f"re-assign to {nxt['id']} refused ({e.status}): {str(e.body)[:120]}"})
            store.put(cur)
            continue
        idx += 1
        assigned_at = time.time()
        cur["harness"] = nxt["id"]
        cur["history"].append({"at": iso_now(), "event": f"unclaimed for {timeout}s → reassigned to {nxt['identity']}"})
        store.put(cur)


def _record_state(rec, job, state):
    rec["status"] = state
    if job.get("result"):
        rec["result"] = {k: job["result"].get(k) for k in ("final_text", "exact_error", "reported_at", "author_id")}
    rec["history"].append({"at": iso_now(), "event": f"{state} by {job.get('claimed_by') or (job.get('result') or {}).get('author_id') or 'unknown'}"})


def summon_opencode(cfg, h, req, rec, store):
    """Direct path: new OpenCode session, prompt with the chosen agent + model."""
    try:
        title = (req.get("title") or req["prompt"][:60])[:80]
        s = opencode_api(cfg, "POST", "/api/session", {"title": title, "sessionMode": h.get("session_mode") or "new"})
        sid = (s.get("data") or s).get("id") if isinstance(s, dict) else None
        if not sid:
            raise RuntimeError(f"no session id in {str(s)[:200]}")
        body = {"text": req["prompt"], "id": f"msg_zcode-dispatch-{rec['id']}"}  # id must start with msg_
        agent = req.get("agent")
        if agent and not agent.startswith("opencode/"):
            body["agent"] = agent
        pm = parse_model(req.get("model") or "")
        if pm:
            body["model"] = pm
        out = opencode_api(cfg, "POST", f"/api/session/{sid}/prompt", body)
        rec.update({"status": "sent", "session_id": sid,
                    "history": rec["history"] + [{"at": iso_now(), "event": f"prompted OpenCode session {sid}"}]})
    except Exception as e:
        rec.update({"status": "failed", "history": rec["history"] + [{"at": iso_now(), "event": f"failed: {e}"}]})
    return store.put(rec)


def summon_desktop(cfg, h, req, rec, store):
    """Desktop app via UI Automation (summon-desktop.ps1). Never moves the mouse."""
    script = HERE / cfg["local"].get("summon_script", "summon-desktop.ps1")
    argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script),
            "-App", h["id"], "-Text", req["prompt"]]
    if req.get("agent"):
        argv += ["-Agent", req["agent"]]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=120, creationflags=NO_WINDOW)
        ok = r.returncode == 0 and '"ok":true' in (r.stdout or "").replace(" ", "")
        rec.update({"status": "sent" if ok else "failed",
                    "history": rec["history"] + [{"at": iso_now(),
                                                  "event": (r.stdout or r.stderr).strip()[-400:]}]})
    except Exception as e:
        rec.update({"status": "failed", "history": rec["history"] + [{"at": iso_now(), "event": f"failed: {e}"}]})
    return store.put(rec)


def refresh_dispatches(cfg, store):
    """Refresh mailbox-backed dispatch records from live job state (orchestrator scope)."""
    try:
        jobs = {j["job_id"]: j for j in (worker(cfg, "GET", "/relay/jobs?limit=200").get("jobs") or [])}
    except WorkerError:
        return store.all()
    for rec in store.all():
        if not rec.get("job_id") or rec.get("status") not in ("pending", "claimed", "admitted", "working", "unclaimed"):
            continue
        j = jobs.get(rec["job_id"])
        if not j:
            continue
        st = j.get("state")
        # "unclaimed" is our own label for a job still pending after the chain
        # timed out; keep it until the job actually changes state.
        if st and st != rec.get("status") and not (rec.get("status") == "unclaimed" and st == "pending"):
            _record_state(rec, j, st)
            store.put(rec)
    return store.all()


def launch(cfg, target):
    if not any(target.startswith(p) for p in ALLOWED_LAUNCH):
        raise ValueError("launch target not allowed")
    if os.name == "nt":
        os.startfile(target)
    else:
        subprocess.Popen(["xdg-open", target])
    return {"ok": True, "target": target}


# ---------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    cfg = None
    store = None

    def log_message(self, fmt, *args):  # keep the console quiet; errors go to the page
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body = PAGE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/lineup":
            self._json(merge_lineup(self.cfg))
        elif path == "/api/options":
            out = {"opencode": opencode_options(self.cfg)}
            for h in self.cfg["harnesses"]:
                out[h["id"]] = {"models": h.get("models") or [], "agents": h.get("agents") or []}
            self._json(out)
        elif path == "/api/dispatches":
            self._json({"dispatches": refresh_dispatches(self.cfg, self.store)})
        elif path == "/api/health":
            self._json({"ok": True, "service": "dispatcher", "now": iso_now()})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            if path == "/api/dispatch":
                self._json({"ok": True, "dispatch": start_dispatch(self.cfg, self._body(), self.store)}, 201)
            elif path == "/api/launch":
                self._json(launch(self.cfg, (self._body().get("target") or "").strip()))
            elif path.startswith("/api/dispatch/") and path.endswith("/abandon"):
                self._json(self._abandon(path.split("/")[3]))
            else:
                self._json({"error": "not found"}, 404)
        except WorkerError as e:
            self._json({"ok": False, "error": str(e), "status": e.status}, 502 if e.status in (0, 502, 503) else 400)
        except (ValueError, KeyError) as e:
            self._json({"ok": False, "error": str(e)}, 400)
        except Exception as e:
            self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)

    def _abandon(self, did):
        rec = self.store.get(did)
        if not rec or not rec.get("job_id"):
            raise ValueError("no such mailbox dispatch")
        job = worker(self.cfg, "GET", f"/relay/jobs/{rec['job_id']}")
        if job.get("state") == "pending":
            worker(self.cfg, "POST", "/relay/daemon/claim", {"wait_seconds": 0})
        worker(self.cfg, "POST", f"/relay/jobs/{rec['job_id']}/release",
               {"exact_error": "released from dispatcher by user"})
        rec.update({"status": "released", "history": rec["history"] + [{"at": iso_now(), "event": "released by user"}]})
        self.store.put(rec)
        return {"ok": True, "dispatch": rec}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47140)
    ap.add_argument("--lineup", default=str(HERE / "lineup.json"))
    a = ap.parse_args()
    cfg = load_lineup(a.lineup)
    Handler.cfg = cfg
    Handler.store = Store(cfg["local"].get("state_dir", str(Path.home() / ".agent-relay")))
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"dispatcher: http://127.0.0.1:{a.port}/  lineup={a.lineup}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
