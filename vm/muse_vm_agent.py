#!/usr/bin/env python3
"""Muse VM OpenCode agent daemon (identity muse:vm:opencode).

Stdlib only. Runs on the Muse VM, pairs with the relay once using a
locally generated token, heartbeats as muse:vm:opencode, claims jobs
assigned to it, refuses write work, runs read-only jobs through the
free OpenCode model, and posts a result envelope plus an output event.

Relay contract (see relay.py / PROTOCOL.md):
  POST /relay/pair              {code, token, machine, agent_id}  (no auth)
  POST /relay/daemon/heartbeat  Authorization: Bearer <token>
  POST /relay/daemon/claim      Authorization: Bearer <token>  {wait_seconds}
  POST /relay/jobs/{id}/release Authorization: Bearer <token>  {exact_error}
  POST /relay/jobs/{id}/result  Authorization: Bearer <token>  envelope
  POST /relay/events            Authorization: Bearer <token>  {kind, body, ...}

The token is generated locally, stored chmod 600 under the state dir,
and never printed or logged.
"""
import argparse
import gzip
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

AGENT_ID = "muse:vm:opencode"
MACHINE = "muse-vm"
DISPLAY_NAME = "Muse VM OpenCode"
DEFAULT_RELAY_BASE = "https://136-118-85-54.sslip.io/relay"
DEFAULT_MODEL = "opencode/muse-ember-1.1-free"
FREE_MODELS = [
    "muse-ember-1.1-free",
    "flint-v1.1-free",
    "deepseek-v4.1-flash-free",
    "mimo-v2.6-flash-free",
    "hy4-flash-free",
]
WRITE_TYPES = {"code_change", "build_test"}
INSTRUCTION_CAP = 4000
CAPTURE_TAIL = 12000
FINAL_TEXT_CAP = 12000
EVENT_BODY_CAP = 8000
EXACT_ERROR_CAP = 2000
RELEASE_ERROR_CAP = 500
OPENCODE_TIMEOUT = 600
CLAIM_WAIT_SECONDS = 5
HEARTBEAT_SECONDS = 30
RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate-limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "429",
    "quota exceeded",
    "limit exceeded",
    "resource_exhausted",
    "resource exhausted",
)
SILENT_TEST_TITLE = "SILENT-TEST-PONG hostname UTC"
SILENT_PROOF_JOB_ID = "20261228-090434-muse-silent-test-20261228-read-only-h-f630"
SILENT_PROOF_TITLE = (
    "SILENT-TEST-20261228 read only hostname and UTC time. Reply "
    "SILENT-TEST-PONG plus hostname and UTC time. No writes, no network, "
    "no external actions. allow_write=false allow_network=false."
)
_MARKER_KV_RE = re.compile(r"marker\s*[:=]\s*([A-Za-z0-9][A-Za-z0-9_-]*)", re.I)
_MARKER_TOKEN_RE = re.compile(r"\b([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+)\b")


def log(msg):
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}",
          flush=True)


def get_state_dir(state_dir=None):
    if state_dir:
        return os.path.expanduser(str(state_dir))
    env = os.environ.get("MUSE_VM_AGENT_STATE")
    if env:
        return os.path.expanduser(env)
    return os.path.expanduser("~/.local/state/muse-vm-agent")


# Backwards-friendly alias.
def state_dir_path(state_dir=None):
    return get_state_dir(state_dir)


def get_relay_base(relay_base=None):
    if relay_base:
        return str(relay_base).rstrip("/")
    env = os.environ.get("RELAY_BASE")
    if env:
        return env.rstrip("/")
    return DEFAULT_RELAY_BASE


def token_path(state_dir=None):
    return os.path.join(get_state_dir(state_dir), "token.txt")


def ensure_token(state_dir=None):
    """Return the local daemon token, generating it once if absent.

    secrets.token_hex(32) -> 64 hex chars. File is chmod 600 and the
    token value is never printed or logged by this module.
    """
    directory = get_state_dir(state_dir)
    path = os.path.join(directory, "token.txt")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                existing = f.read().strip()
        except OSError:
            existing = ""
        if len(existing) >= 32:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return existing
    token = secrets.token_hex(32)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


def identity_spec(presence="idle"):
    if presence not in ("idle", "busy"):
        presence = "idle"
    return {
        "agent_id": AGENT_ID,
        "display_name": DISPLAY_NAME,
        "kind": "agent",
        "symbol": "MV",
        "color": "#7c3aed",
        "harness": "opencode",
        "device": MACHINE,
        "trust": "trusted-agent",
        "capabilities": ["readonly-review", "free-model"],
        "presence": presence,
    }


def is_free_model(model):
    return bool(model) and str(model).strip().endswith("-free")


def full_model(model):
    model = str(model or "").strip()
    if not model:
        return DEFAULT_MODEL
    if "/" in model:
        return model
    return "opencode/" + model


def default_model():
    """Configured model (env MUSE_VM_MODEL), free only.

    A non-free configured model is never used: fall back to the
    default free model. Cost 0, free only.
    """
    configured = (os.environ.get("MUSE_VM_MODEL") or "").strip()
    if configured and is_free_model(configured):
        return full_model(configured)
    return DEFAULT_MODEL


def rotation_models():
    """Free models to try in order: configured/default first, then
    every FREE_MODELS entry (all end -free) not already tried."""
    ordered = []
    for model in [default_model()] + [full_model(m) for m in FREE_MODELS]:
        if is_free_model(model) and model not in ordered:
            ordered.append(model)
    return ordered


def is_rate_limit_error(text):
    if not text:
        return False
    lowered = str(text).lower()
    return any(marker in lowered for marker in RATE_LIMIT_MARKERS)


def extract_marker(text):
    """Marker token from an instruction, if present (e.g. MUSEVM-DAEMON-OK)."""
    if not text:
        return None
    m = _MARKER_KV_RE.search(str(text))
    if m:
        return m.group(1)
    m = _MARKER_TOKEN_RE.search(str(text))
    return m.group(1) if m else None


_ENVELOPE_FOOTER_RE = re.compile(
    r"^Envelope id=[A-Za-z0-9_-]{1,128}; rules and evidence metadata follow\.$"
)
_WORKER_ENVELOPE_FOOTER_RE = re.compile(
    r"^Envelope id=[A-Za-z0-9_-]{1,128} "
    r"to=[A-Za-z0-9:_-]{1,128} via=mailbox port=worker-mailbox "
    r"mode=current folder=(?:\.|[A-Za-z0-9][A-Za-z0-9._/-]{0,127})$"
)


def parse_claimed_task(job):
    """Keep task text; remove only the exact recognized envelope footer and its metadata."""
    if not isinstance(job, dict):
        raise ValueError("claimed job envelope is invalid")
    title = job.get("title")
    instruction = job.get("instruction")
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise ValueError("claimed job title is missing or exceeds 200 characters")
    if "\n" in title or "\r" in title:
        raise ValueError("claimed job title must be a single line")
    if not isinstance(instruction, str) or not instruction.strip():
        raise ValueError("claimed job instruction is missing")
    lines = instruction.splitlines()
    first_line = lines[0].strip()
    expected_title = title.strip()
    job_type = job.get("type")
    accepted_headers = {expected_title}
    if isinstance(job_type, str) and job_type.strip():
        accepted_headers.add(f"[{job_type.strip()}] {expected_title}")
    if first_line not in accepted_headers:
        raise ValueError("claimed job title does not match the first instruction line")
    # Only this exact, blank-line-delimited footer signature starts envelope
    # metadata. Similar-looking user task lines remain part of the prompt.
    footer_at = next((i for i in range(2, len(lines))
                      if not lines[i - 1].strip()
                      and any(pattern.fullmatch(lines[i].strip())
                              for pattern in (_ENVELOPE_FOOTER_RE,
                                              _WORKER_ENVELOPE_FOOTER_RE))), None)
    task_lines = lines[:footer_at] if footer_at is not None else lines
    task = "\n".join(task_lines).strip()
    if len(task) > INSTRUCTION_CAP:
        task = task[:INSTRUCTION_CAP]
    return title.strip(), task


def _is_exact_silent_proof(job, title, instruction):
    return (
        isinstance(job, dict)
        and job.get("job_id") == SILENT_PROOF_JOB_ID
        and job.get("project_id") == "agent-bus"
        and job.get("folder") == "."
        and job.get("assignee_id") == "muse:vm:cue-whatsapp"
        and job.get("type") == "task"
        and job.get("title") == SILENT_PROOF_TITLE == title
        and instruction == "[task] " + SILENT_PROOF_TITLE
        and job.get("allow_write") is False
        and job.get("allow_network") is False
        and job.get("approval_required") is False
    )


def backoff_seconds(consecutive_errors):
    """10, 20, 40, 80, 160, then 300s cap."""
    try:
        n = int(consecutive_errors)
    except (TypeError, ValueError):
        n = 1
    n = max(1, n)
    return min(300, 10 * (2 ** min(n - 1, 5)))


def opencode_bin():
    env = os.environ.get("OPENCODE_BIN")
    if env:
        return env
    candidate = os.path.expanduser("~/.opencode/bin/opencode")
    if os.path.exists(candidate):
        return candidate
    return shutil.which("opencode") or "opencode"


def _to_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


class MuseVmAgent:
    """Relay daemon for muse:vm:opencode on the Muse VM."""

    def __init__(self, state_dir=None, relay_base=None, opener=None,
                 token=None, runner=None, **kwargs):
        # Accept a few common alias keyword names without changing the
        # canonical (state_dir, relay_base, opener, token) signature.
        if state_dir is None:
            state_dir = (kwargs.pop("state_directory", None)
                         or kwargs.pop("state", None))
        if relay_base is None:
            relay_base = (kwargs.pop("base_url", None)
                          or kwargs.pop("base", None)
                          or kwargs.pop("relay_url", None))
        if opener is None:
            opener = (kwargs.pop("http_opener", None)
                      or kwargs.pop("urlopen", None)
                      or kwargs.pop("transport", None))
        if token is None:
            token = kwargs.pop("auth_token", None)
        if runner is None:
            runner = kwargs.pop("run", None) or kwargs.pop("executor", None)
        self._opencode_bin = (kwargs.pop("opencode_bin", None)
                              or kwargs.pop("exe", None)
                              or kwargs.pop("bin_path", None))
        if kwargs:
            raise TypeError(
                f"unexpected keyword arguments: {sorted(kwargs)}")
        self.state_dir = get_state_dir(state_dir)
        self.relay_base = get_relay_base(relay_base)
        self._open = opener or urllib.request.urlopen
        self._token_value = token
        self._runner = runner

    # -- token / status -------------------------------------------------
    def ensure_token(self):
        if self._token_value and len(str(self._token_value)) >= 32:
            return str(self._token_value)
        token = ensure_token(self.state_dir)
        self._token_value = token
        return token

    get_token = ensure_token

    def _get_token(self):
        if self._token_value:
            return str(self._token_value)
        return self.ensure_token()

    def token_exists(self):
        if self._token_value:
            return True
        return os.path.exists(token_path(self.state_dir))

    def status(self):
        """Status without ever exposing the token value."""
        return {
            "agent_id": AGENT_ID,
            "machine": MACHINE,
            "token_exists": bool(self.token_exists()),
            "state_dir": self.state_dir,
            "relay_base": self.relay_base,
        }

    # -- HTTP transport --------------------------------------------------
    def _url(self, path):
        # path is a full relay path such as "/relay/pair". The default
        # RELAY_BASE already ends in "/relay", so avoid doubling it.
        base = self.relay_base.rstrip("/")
        if base.endswith("/relay") and path.startswith("/relay/"):
            return base + path[len("/relay"):]
        return base + path

    def _call(self, method, path, body=None, timeout=30, auth=True):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        }
        if auth:
            headers["Authorization"] = f"Bearer {self._get_token()}"
        req = urllib.request.Request(
            self._url(path), data=data, method=method, headers=headers)
        try:
            opened = self._open(req, timeout=timeout)
        except TypeError as exc:
            # Tolerate simple fake openers defined as opener(req).
            if "timeout" not in str(exc) and "unexpected" not in str(exc) \
                    and "takes" not in str(exc):
                raise
            opened = self._open(req)
        if hasattr(opened, "__enter__"):
            with opened as resp:
                return self._parse_response(resp)
        return self._parse_response(opened)

    @staticmethod
    def _parse_response(resp):
        raw = resp.read() if hasattr(resp, "read") else b""
        if raw is None:
            return {}
        if isinstance(raw, str):
            text = raw
        else:
            headers = getattr(resp, "headers", None) or {}
            encoding = ""
            try:
                encoding = headers.get("Content-Encoding") or ""
            except Exception:
                encoding = ""
            if raw and "gzip" in str(encoding).lower():
                raw = gzip.decompress(raw)
            text = raw.decode("utf-8", "replace")
        if not text.strip():
            return {}
        return json.loads(text)

    # -- relay endpoints -------------------------------------------------
    def pair(self, code):
        token = self.ensure_token()
        payload = {
            "code": str(code).strip(),
            "token": token,
            "machine": MACHINE,
            "agent_id": AGENT_ID,
        }
        return self._call("POST", "/relay/pair", payload, auth=False)

    def heartbeat(self, busy=False, presence=None):
        pres = presence or ("busy" if busy else "idle")
        if pres not in ("idle", "busy"):
            pres = "busy" if busy else "idle"
        ident = identity_spec(pres)
        payload = {
            "machine": MACHINE,
            "opencode_running": True,
            "busy": pres == "busy",
            "identity": ident,
        }
        return self._call("POST", "/relay/daemon/heartbeat", payload)

    def claim(self, wait_seconds=CLAIM_WAIT_SECONDS):
        wait = max(0, int(wait_seconds))
        return self._call("POST", "/relay/daemon/claim",
                          {"wait_seconds": wait}, timeout=wait + 15)

    def release(self, job_id, exact_error):
        payload = {"exact_error": str(exact_error)[:RELEASE_ERROR_CAP]}
        return self._call("POST", f"/relay/jobs/{job_id}/release", payload)

    def post_result(self, job_id, envelope):
        return self._call("POST", f"/relay/jobs/{job_id}/result", envelope)

    def post_event(self, kind, body, job=None, author_id=AGENT_ID):
        payload = {
            "kind": kind,
            "author_id": author_id,
            "body": str(body)[:EVENT_BODY_CAP],
        }
        if job:
            if job.get("job_id"):
                payload["job_id"] = job["job_id"]
            if job.get("project_id"):
                payload["project_id"] = job["project_id"]
            if job.get("conversation_id"):
                payload["conversation_id"] = job["conversation_id"]
        return self._call("POST", "/relay/events", payload)

    create_event = post_event

    def _post_output_event(self, job, output_text):
        try:
            _title, task = parse_claimed_task(job)
        except ValueError:
            task = ""
        marker = extract_marker(task)
        text = output_text or ""
        if marker:
            body = f"{marker}\n{text}"
        else:
            body = text
        body = body[:EVENT_BODY_CAP]
        return self.post_event("output", body, job=job, author_id=AGENT_ID)

    # -- opencode execution ----------------------------------------------
    def run_opencode(self, job):
        """Run one read-only job via opencode run on a free model.

        Rotates to the next free model only on an exact rate/limit
        error text. Never uses a non-free model.
        """
        try:
            title, instruction = parse_claimed_task(job)
        except ValueError as exc:
            return {
                "status": "input_required",
                "final_text": "",
                "exact_error": f"job envelope blocked: {exc}"[:EXACT_ERROR_CAP],
                "model": None,
                "next_step": "resubmit with the task title as the first instruction line",
            }
        if title.startswith("SILENT-TEST-"):
            if not _is_exact_silent_proof(job, title, instruction):
                return {
                    "status": "input_required",
                    "final_text": "",
                    "exact_error": "silent proof requires the exact authorized f630 task, assignee, folder, approval status, and read-only/no-network scope",
                    "model": None,
                    "next_step": "resubmit only the exact authorized bounded proof task",
                }
            stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            return {
                "status": "done",
                "final_text": f"SILENT-TEST-PONG hostname={socket.gethostname()} UTC={stamp}",
                "exact_error": None,
                "model": "local-read-only-proof",
                "next_step": None,
            }
        exe = self._opencode_bin or opencode_bin()
        runner = self._runner or subprocess.run
        models = rotation_models()
        last_tail = ""
        last_model = models[0] if models else DEFAULT_MODEL
        last_code = None
        for index, model in enumerate(models):
            last_model = model
            argv = [exe, "run", "--model", model, "--title", title,
                    instruction]
            try:
                result = runner(
                    argv,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
            except subprocess.TimeoutExpired as exc:
                combined = (_to_text(getattr(exc, "stdout", ""))
                            + _to_text(getattr(exc, "stderr", "")))
                tail = combined[-CAPTURE_TAIL:]
                return {
                    "status": "failed",
                    "final_text": tail,
                    "exact_error": (
                        f"opencode timeout after 600s model={model}"
                    )[:EXACT_ERROR_CAP],
                    "model": model,
                    "next_step": "retry later on a free model",
                }
            except OSError as exc:
                return {
                    "status": "failed",
                    "final_text": "",
                    "exact_error": (
                        f"opencode failed to start ({type(exc).__name__}): {exc}"
                    )[:EXACT_ERROR_CAP],
                    "model": model,
                    "next_step": "install opencode on the Muse VM",
                }
            stdout = _to_text(getattr(result, "stdout", ""))
            stderr = _to_text(getattr(result, "stderr", ""))
            combined = stdout + ("\n" if stdout and stderr else "") + stderr
            tail = combined[-CAPTURE_TAIL:]
            last_tail = tail
            last_code = getattr(result, "returncode", 1)
            if last_code == 0:
                return {
                    "status": "done",
                    "final_text": tail,
                    "exact_error": None,
                    "model": model,
                    "next_step": None,
                }
            if is_rate_limit_error(combined) and index < len(models) - 1:
                continue
            return {
                "status": "failed",
                "final_text": tail,
                "exact_error": (
                    f"opencode exit {last_code} model={model}: {tail}"
                )[:EXACT_ERROR_CAP],
                "model": model,
                "next_step": "retry later on a free model",
            }
        return {
            "status": "failed",
            "final_text": last_tail,
            "exact_error": (
                f"all free models rate-limited; last model={last_model} "
                f"exit {last_code}: {last_tail}"
            )[:EXACT_ERROR_CAP],
            "model": last_model,
            "next_step": "retry later on a free model",
        }

    execute_job = run_opencode

    # -- one claim cycle ---------------------------------------------------
    def once(self, wait_seconds=CLAIM_WAIT_SECONDS):
        claimed = self.claim(wait_seconds=wait_seconds)
        job = claimed.get("job") if isinstance(claimed, dict) else None
        if not job:
            return None
        job_id = job.get("job_id")
        if not job_id:
            return None
        if job.get("allow_write") or job.get("type") in WRITE_TYPES:
            exact_error = (
                f"refused: {AGENT_ID} is readonly-review only; "
                f"allow_write={bool(job.get('allow_write'))} "
                f"type={job.get('type')} "
                "code_change/build_test/write jobs refused"
            )[:RELEASE_ERROR_CAP]
            self.release(job_id, exact_error)
            log(f"released refused job {job_id}")
            return {
                "job_id": job_id,
                "status": "released",
                "exact_error": exact_error,
                "author_id": AGENT_ID,
            }
        executed = self.run_opencode(job)
        envelope = {
            "job_id": job_id,
            "author_id": AGENT_ID,
            "status": executed["status"],
            "final_text": str(executed.get("final_text") or "")[:FINAL_TEXT_CAP],
            "files_changed": [],
            "tests_run": [],
            "exact_error": executed.get("exact_error"),
            "artifact_links": [],
            "next_step": executed.get("next_step"),
        }
        self.post_result(job_id, envelope)
        try:
            self._post_output_event(job, envelope["final_text"])
        except Exception as exc:  # noqa: BLE001 - result already posted
            log(f"output event failed for {job_id}: {type(exc).__name__}")
        log(f"job {job_id} result status={envelope['status']}")
        return envelope

    def loop(self, max_iterations=None):
        errors = 0
        iterations = 0
        last_heartbeat = 0.0
        while max_iterations is None or iterations < max_iterations:
            iterations += 1
            try:
                now_mono = time.monotonic()
                if not last_heartbeat or now_mono - last_heartbeat >= HEARTBEAT_SECONDS:
                    self.heartbeat(busy=False)
                    last_heartbeat = time.monotonic()
                self.once()
                errors = 0
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - daemon must survive
                errors += 1
                delay = backoff_seconds(errors)
                log(f"loop error {type(exc).__name__}; "
                    f"backoff {delay}s (error {errors})")
                time.sleep(delay)


# Aliases for callers/tests that use a generic daemon/agent name.
MuseVMAgent = MuseVmAgent
Agent = MuseVmAgent
Daemon = MuseVmAgent


def pair(code, **kwargs):
    return MuseVmAgent(**kwargs).pair(code)


def heartbeat(busy=False, **kwargs):
    return MuseVmAgent(**kwargs).heartbeat(busy=busy)


def once(**kwargs):
    return MuseVmAgent(**kwargs).once()


def loop(**kwargs):
    return MuseVmAgent(**kwargs).loop()


def status(**kwargs):
    return MuseVmAgent(**kwargs).status()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="muse-vm-agent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pair", help="pair with a one-time code")
    p.add_argument("code")
    sub.add_parser("heartbeat", help="send one heartbeat")
    sub.add_parser("once", help="claim and handle at most one job")
    sub.add_parser("loop", help="heartbeat/claim loop")
    sub.add_parser("status", help="local status (token existence only)")
    args = parser.parse_args(argv)
    agent = MuseVmAgent()
    try:
        if args.cmd == "pair":
            agent.pair(args.code)
            print(json.dumps({"paired": True, "agent_id": AGENT_ID,
                              "machine": MACHINE}))
        elif args.cmd == "heartbeat":
            agent.heartbeat(busy=False)
            print(json.dumps({"ok": True, "agent_id": AGENT_ID}))
        elif args.cmd == "once":
            handled = agent.once()
            print(json.dumps({
                "handled": handled is not None,
                "status": (handled or {}).get("status"),
                "job_id": (handled or {}).get("job_id"),
                "author_id": AGENT_ID,
            }))
        elif args.cmd == "loop":
            agent.loop()
        elif args.cmd == "status":
            print(json.dumps(agent.status()))
    except Exception as exc:  # noqa: BLE001 - never print the token
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
