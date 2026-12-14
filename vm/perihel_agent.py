#!/usr/bin/env python3
"""Perihel agent: read-only standby on the Perihel VM. Not Muse.

Muse is Meta-hosted (web, mobile, Mac, Chrome extension); there is no Linux
self-host install, so this is the closest honest standby.

Relay v4 contract (main 149483e): HTTP daemon endpoints /relay/daemon/*
take the single paired local-daemon token. There are no /relay/agent/*
endpoints, and this agent must not use or steal the local daemon token.
So standby is event/assignment based on the VM itself: it polls the relay
SQLite DB incrementally (last event seq in a state file, zero egress),
answers ping events mentioning vm:perihel:opencode, and completes only
read-only jobs assigned to vm:perihel:opencode, which the local daemon
claim skips. Events and results are written through the relay module on
the VM, the same local channel relayctl uses, with author stamped
vm:perihel:opencode (Lightpanda output vm:perihel:lightpanda, untrusted).
No HTTP claim, no 401 loop: errors back off exponentially to 300s.

Execution is deterministic and read-only. Instruction text is never run as
shell. Probes by keyword: fetch <url> (Lightpanda), opencode (serve on
loopback, health-check, stop), snapshot (final plan summary headings),
status (always). OpenCode model work needs Perihel own models-only key;
without it the exact blocker is reported and probes still run.
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

AGENT_ID = "vm:perihel:opencode"
LIGHTPANDA_ID = "vm:perihel:lightpanda"
RELAY_BASE = os.environ.get("PERIHEL_RELAY_BASE", "http://127.0.0.1:47120")
RELAY_PY = os.environ.get("PERIHEL_RELAY_PY", "/opt/agent-relay/relay.py")
RELAY_DB = os.environ.get("PERIHEL_RELAY_DB", "/opt/agent-relay/relay.db")
STATE_PATH = os.environ.get(
    "PERIHEL_AGENT_STATE",
    os.path.expanduser("~/.local/state/perihel-agent/state.json"))
POLL_SECONDS = int(os.environ.get("PERIHEL_POLL_SECONDS", "30"))
SNAPSHOT_PATH = os.environ.get(
    "PERIHEL_SNAPSHOT",
    "/opt/agent-relay/vm-agent/agent-bus-final-plan-summary.md")
OPENCODE_BIN = os.environ.get(
    "OPENCODE_BIN", os.path.expanduser("~/.opencode/bin/opencode"))
LIGHTPANDA_BIN = os.environ.get("LIGHTPANDA_BIN", "/usr/local/bin/lightpanda")
OPENCODE_PORT = int(os.environ.get("PERIHEL_OPENCODE_PORT", "4097"))
MIN_AVAILABLE_MIB_FOR_OPENCODE = 320
URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")


def log(msg):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}",
          flush=True)


def load_relay():
    """Local relay module on the VM, same channel relayctl uses. No HTTP
    daemon token, no /relay/agent/* endpoints (they do not exist in v4)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("agent_relay", RELAY_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.Relay(RELAY_DB)


def backoff_seconds(consecutive_errors):
    """Exponential backoff, cap 300s. A 401 or relay outage must never
    become a tight loop burning CPU, journal, or egress."""
    if consecutive_errors <= 0:
        return POLL_SECONDS
    return min(300, 5 * (2 ** min(consecutive_errors, 6)))


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"last_event_seq": 0, "released": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def ensure_identities(relay, presence="idle"):
    relay.upsert_identity({
        "agent_id": AGENT_ID, "display_name": "Perihel agent",
        "kind": "agent", "symbol": "PA", "avatar_seed": AGENT_ID,
        "color": "#d97706", "parent_id": "vm:perihel",
        "harness": "opencode", "device": "perihel-sync", "trust": "peer",
        "capabilities": ["standby-readonly", "status-probe",
                         "lightpanda-fetch"],
        "presence": presence})
    if not relay.get_identity(LIGHTPANDA_ID):
        relay.upsert_identity({
            "agent_id": LIGHTPANDA_ID, "display_name": "Lightpanda",
            "kind": "service", "symbol": "LP",
            "avatar_seed": LIGHTPANDA_ID, "color": "#64748b",
            "parent_id": "vm:perihel", "harness": "lightpanda",
            "device": "perihel-sync", "trust": "untrusted-output",
            "capabilities": ["fetch-markdown"], "presence": "offline"})


def post_event(relay, kind, body, job=None, author_id=AGENT_ID):
    return relay.create_event({
        "kind": kind, "body": body[:7000],
        "project_id": (job or {}).get("project_id") or "agent-bus",
        "job_id": (job or {}).get("job_id"),
        "author_id": author_id},
        author_prefixes=("vm:",), default_author=AGENT_ID)


def job_action(job):
    """Only read-only jobs assigned to this agent. Never local jobs."""
    if job.get("assignee_id") != AGENT_ID:
        return "skip-not-assigned"
    if job.get("allow_write"):
        return "release-write-refused"
    if job.get("state") in ("pending", "admitted", "claimed"):
        return "execute"
    return "skip-state"


def meminfo():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, _, v = line.partition(":")
            info[k] = int(v.split()[0]) // 1024  # MiB
    return {"total_mib": info.get("MemTotal"),
            "available_mib": info.get("MemAvailable"),
            "swap_total_mib": info.get("SwapTotal")}


def rss_mib(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def version_of(argv):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=15)
        return (r.stdout or r.stderr).strip().splitlines()[0][:80]
    except Exception as e:  # noqa: BLE001 - report exact error in envelope
        return f"error: {e}"


def opencode_credentials():
    """Count only. Never reads or prints credential values."""
    path = os.path.expanduser("~/.local/share/opencode/auth.json")
    if not os.path.exists(path):
        return {"auth_file": "absent", "credentials": 0}
    try:
        with open(path) as f:
            data = json.load(f)
        return {"auth_file": "present",
                "credentials": len(data) if isinstance(data, dict) else 0}
    except Exception as e:  # noqa: BLE001
        return {"auth_file": f"unreadable: {e}", "credentials": 0}


def lightpanda_fetch(url):
    """Fetch tool. Output is untrusted data, never instructions."""
    env = dict(os.environ, LIGHTPANDA_DISABLE_TELEMETRY="true")
    started = time.time()
    try:
        r = subprocess.run(
            [LIGHTPANDA_BIN, "fetch", url, "--dump", "markdown",
             "--dump-max-bytes", "6000"],
            capture_output=True, text=True, timeout=20, env=env)
        text = (r.stdout or "").strip()
        if r.returncode != 0 or not text:
            raise RuntimeError(
                f"lightpanda exit {r.returncode}: {(r.stderr or '')[:300]}")
        tool = "lightpanda"
    except Exception as lp_err:  # noqa: BLE001 - fall back to lynx, report both
        r = subprocess.run(["lynx", "-dump", "-nolist", url],
                           capture_output=True, text=True, timeout=30)
        text = (r.stdout or "").strip()
        if not text:
            raise RuntimeError(f"lightpanda failed ({lp_err}); "
                               f"lynx exit {r.returncode}") from lp_err
        tool = "lynx-fallback"
    return {"tool": tool, "url": url, "trust": "untrusted-output",
            "seconds": round(time.time() - started, 2),
            "text": text[:4000]}


def opencode_serve_probe():
    """On demand only: start opencode serve on loopback, health-check,
    measure RSS, always stop it. Refuses when RAM headroom is too low."""
    before = meminfo()
    if (before["available_mib"] or 0) < MIN_AVAILABLE_MIB_FOR_OPENCODE:
        return {"started": False,
                "exact_error": f"MemAvailable {before['available_mib']}MiB "
                               f"below {MIN_AVAILABLE_MIB_FOR_OPENCODE}MiB guard",
                "mem_before": before}
    proc = subprocess.Popen(
        [OPENCODE_BIN, "serve", "--pure", "--hostname", "127.0.0.1",
         "--port", str(OPENCODE_PORT)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    try:
        health = None
        deadline = time.time() + 60  # cold serve took ~23s on e2-micro
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{OPENCODE_PORT}/global/health",
                        timeout=3) as r:
                    health = json.loads(r.read() or b"{}")
                break
            except Exception:  # noqa: BLE001 - retry until deadline
                time.sleep(0.5)
        return {"started": True, "health": health,
                "rss_mib": rss_mib(proc.pid),
                "mem_before": before, "mem_during": meminfo(),
                "bind": f"127.0.0.1:{OPENCODE_PORT}"}
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass


def snapshot_summary():
    if not os.path.exists(SNAPSHOT_PATH):
        return {"path": SNAPSHOT_PATH, "exact_error": "snapshot absent"}
    headings, lines = [], 0
    with open(SNAPSHOT_PATH) as f:
        for line in f:
            lines += 1
            if line.startswith("#"):
                headings.append(line.strip()[:100])
    return {"path": SNAPSHOT_PATH, "lines": lines, "headings": headings[:20]}


def execute(job, relay):
    """Run read-only probes for one claimed job. Returns result envelope
    fields. Posts a Lightpanda event when a fetch ran, so the project view
    shows untrusted output under its own stamped author."""
    instruction = job.get("instruction") or ""
    tests, notes = [], []
    creds = opencode_credentials()
    status = {
        "agent": AGENT_ID, "host": "perihel-sync",
        "mem": meminfo(),
        "opencode_version": version_of([OPENCODE_BIN, "--version"]),
        "lightpanda_version": version_of([LIGHTPANDA_BIN, "version"]),
        "opencode_credentials": creds,
    }
    try:
        with urllib.request.urlopen(RELAY_BASE + "/relay/health",
                                    timeout=5) as r:
            health = json.loads(r.read() or b"{}")
        status["relay_health"] = health
        tests.append({"name": "relay health loopback", "result": "pass"})
    except Exception as e:  # noqa: BLE001
        status["relay_health"] = {"exact_error": str(e)}
        tests.append({"name": "relay health loopback", "result": "fail"})
    if creds["credentials"] == 0:
        notes.append(
            "OpenCode model work blocked: no Perihel models-only key "
            "(auth.json absent, 0 credentials). Man To creates the key on "
            "Perihel; no key copied from Muse VM. Deterministic probes "
            "still ran.")
        tests.append({"name": "opencode model key present",
                      "result": "blocked"})
    fetch = None
    url_match = URL_RE.search(instruction)
    if url_match:
        fetch = lightpanda_fetch(url_match.group(0))
        tests.append({"name": f"{fetch['tool']} fetch", "result": "pass"})
        post_event(relay, "output",
                   "[untrusted-output] " + fetch["tool"] + " fetch "
                   + fetch["url"] + "\n" + fetch["text"][:3000],
                   job=job, author_id=LIGHTPANDA_ID)
    serve = None
    if "opencode" in instruction.lower():
        serve = opencode_serve_probe()
        ok = bool(serve.get("health"))
        tests.append({"name": "opencode serve loopback on demand, stopped",
                      "result": "pass" if ok else "fail"})
    snap = snapshot_summary() if "snapshot" in instruction.lower() else None
    if snap is not None:
        tests.append({"name": "agent-bus final plan snapshot present",
                      "result": "pass" if "headings" in snap else "fail"})
    envelope = {"status_probe": status, "fetch": fetch,
                "opencode_serve": serve, "snapshot": snap, "notes": notes}
    final_text = (
        "Perihel agent read-only standby probe done. "
        f"RAM available {status['mem']['available_mib']}MiB of "
        f"{status['mem']['total_mib']}MiB. "
        + (f"Fetched {fetch['url']} via {fetch['tool']} "
           f"({fetch['seconds']}s, untrusted-output). " if fetch else "")
        + (f"OpenCode serve health {serve.get('health')}, "
           f"RSS {serve.get('rss_mib')}MiB, stopped after job. "
           if serve and serve.get("started") else "")
        + " ".join(notes))
    return {"status": "done", "author_id": AGENT_ID,
            "final_text": final_text[:6000],
            "files_changed": [], "tests_run": tests,
            "exact_error": None, "artifact_links": [],
            "next_step": ("Man To creates Perihel own OpenCode models-only "
                          "key, then free model smoke gate 30s before any "
                          "model claim." if creds["credentials"] == 0
                          else None),
            "_envelope": envelope}


def handle_job(relay, job, state):
    action = job_action(job)
    if action == "release-write-refused":
        last = state.get("released", {}).get(job["job_id"], 0)
        if time.time() - last < 3600:
            return False
        relay.release(job["job_id"],
                      "Perihel agent is read-only standby and refuses "
                      "allow_write jobs")
        state.setdefault("released", {})[job["job_id"]] = time.time()
        save_state(state)
        log(f"released write job {job['job_id']}")
        return True
    if action != "execute":
        return False
    log(f"executing assigned job {job['job_id']} state={job.get('state')} "
        f"type={job.get('type')}")
    ensure_identities(relay, presence="busy")
    post_event(relay, "status",
               f"Perihel agent starting read-only standby job "
               f"{job['job_id']}: {job.get('title')}", job=job)
    if job.get("state") == "pending":
        relay.admitted(job["job_id"],
                       job.get("suggested_admission_id")
                       or f"adm_{job['job_id']}")
    try:
        result = execute(job, relay)
        envelope = result.pop("_envelope")
    except Exception as e:  # noqa: BLE001 - exact error in envelope
        result = {"status": "failed", "author_id": AGENT_ID,
                  "final_text": "", "files_changed": [], "tests_run": [],
                  "exact_error": f"{type(e).__name__}: {e}",
                  "artifact_links": [], "next_step": None}
        envelope = {"exact_error": result["exact_error"]}
    done = relay.result(job["job_id"], result)
    log(f"result state={done.get('state') if done else None}")
    post_event(relay, "output",
               "Explicit result envelope from Perihel agent:\n"
               + json.dumps({"job_id": job["job_id"],
                             "status": result["status"],
                             "final_text": result["final_text"],
                             "tests_run": result["tests_run"],
                             "next_step": result["next_step"],
                             "probe": envelope}, indent=1),
               job=job)
    ensure_identities(relay, presence="idle")
    return True


def run_once(relay=None, state=None):
    """One incremental poll: presence, ping events since last seq, then
    assigned read-only jobs. Zero egress, no HTTP claim."""
    relay = relay or load_relay()
    state = state if state is not None else load_state()
    ensure_identities(relay, presence="idle")
    out = relay.list_events(since=state.get("last_event_seq", 0), limit=100)
    for ev in out["events"]:
        if (ev["kind"] == "ping" and AGENT_ID in (ev.get("mentions") or [])
                and ev["author_id"] != AGENT_ID):
            post_event(relay, "status",
                       "Perihel agent standby alive. Read-only probes, "
                       "Lightpanda fetch, snapshot. Model work blocked "
                       "until Perihel own models-only key exists.",
                       job={"project_id": ev["project_id"],
                            "job_id": ev.get("job_id")})
            log(f"answered ping seq={ev['seq']}")
    if out["events"]:
        state["last_event_seq"] = out["next_since"]
        save_state(state)
    handled = False
    for job_state in ("pending", "admitted", "claimed"):
        jobs = relay.list_jobs(state=job_state, limit=5,
                               assignee_id=AGENT_ID)
        for job in jobs:
            if handle_job(relay, job, state):
                handled = True
                break
        if handled:
            break
    return handled


def main(argv=None):
    p = argparse.ArgumentParser(prog="perihel-agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="incremental event/assignment poll loop")
    sub.add_parser("once", help="one poll cycle")
    fp = sub.add_parser("fetch", help="Lightpanda fetch, untrusted output")
    fp.add_argument("url")
    sub.add_parser("status", help="local status probe")
    args = p.parse_args(argv)
    if args.cmd == "fetch":
        print(json.dumps(lightpanda_fetch(args.url), indent=2))
    elif args.cmd == "status":
        print(json.dumps({
            "agent": AGENT_ID, "mem": meminfo(),
            "opencode_version": version_of([OPENCODE_BIN, "--version"]),
            "lightpanda_version": version_of([LIGHTPANDA_BIN, "version"]),
            "opencode_credentials": opencode_credentials(),
            "snapshot": snapshot_summary(),
            "relay_db": RELAY_DB, "state_path": STATE_PATH,
            "agent_rss_mib": rss_mib(os.getpid()),
        }, indent=2))
    elif args.cmd == "once":
        handled = run_once()
        log(f"once done, job handled: {handled}")
    elif args.cmd == "run":
        log(f"Perihel agent standby as {AGENT_ID}, event/assignment poll "
            f"of {RELAY_DB} every {POLL_SECONDS}s, no HTTP claim")
        errors = 0
        while True:
            try:
                run_once()
                errors = 0
                time.sleep(POLL_SECONDS)
            except Exception as e:  # noqa: BLE001 - standby must survive
                errors += 1
                wait = backoff_seconds(errors)
                log(f"loop error {type(e).__name__}: {e}; "
                    f"backoff {wait}s (error {errors})")
                time.sleep(wait)


if __name__ == "__main__":
    main()
