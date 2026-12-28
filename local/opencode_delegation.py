"""Strict handler for the one owner-authorized OpenCode delegation protocol.

The incoming body is never treated as instructions. Only the complete fixed
message template is accepted; each stage maps to a built-in operation.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import stat
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

import secretscan

MAILBOX_BASE_URL = "https://agent-relay-mailbox.lmntofu.workers.dev"
MAILBOX_TOKEN_PATH = pathlib.Path.home() / ".local/state/manus-agent-bus-daemon/cue-whatsapp-token"
MAILBOX_USER_AGENT = "agent-relay/5"
MAILBOX_TIMEOUT_SECONDS = 6
MAILBOX_JOB_LIST_MAX_BYTES = 8_000_000
DOCS_OPENAPI_URL = "https://opencode.ai/docs/openapi.json"
DOCS_AUTH_URL = "https://opencode.ai/docs/cli/web/"
MAX_OPENAPI_BYTES = 1_500_000


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

# A complete, anchored grammar: a prefix by itself or extra free-form text is
# inert. The round operations and project path are not supplied by the body.
DELEGATE_TEXT_RE = re.compile(
    r"^DELEGATE-OPENCODE-(?P<run_date>[0-9]{8}) "
    r"Round1 fetch https://opencode\.ai/docs/server/ analyse prompt endpoint\. "
    r"Round2 list recent OpenCode session antigravity_projects\. "
    r"Round3 prompt OpenCode analyse folder and reply summary\. "
    r"Delegate, multi round, reply each round\.$"
)


class DelegationBlocker(RuntimeError):
    """A precise, bounded reason a fixed stage could not be completed."""


def parse_delegation_text(text: Any) -> str | None:
    if not isinstance(text, str):
        return None
    match = DELEGATE_TEXT_RE.fullmatch(text)
    return match.group("run_date") if match else None


def round_state_key(event_id: str, round_number: int) -> str:
    if round_number not in (1, 2, 3):
        raise ValueError("round must be 1, 2, or 3")
    if not re.fullmatch(r"in:[0-9a-f]{32}", event_id):
        raise ValueError("invalid source event id")
    return f"{event_id}:ROUND{round_number}"


def round_reply_id(event_id: str, round_number: int) -> str:
    round_state_key(event_id, round_number)
    return f"cue-delegate-round{round_number}-{event_id.removeprefix('in:')}"


def normalize_task_content(content: str) -> str:
    if not isinstance(content, str) or not content.strip():
        raise ValueError("task content must be a non-empty string")
    normalized = unicodedata.normalize("NFKC", content).casefold()
    # Older handoffs included their source event ID in the instruction. That is
    # provenance, not task identity, and must not split semantic deduplication.
    normalized = re.sub(
        r",\s*for owner-authorized source event (?:in\s+)?in:[0-9a-f]{32}\.",
        ".", normalized)
    return " ".join(normalized.split())


def handoff_idempotency_key(round_number: int, destination: str, instruction: str) -> str:
    if round_number not in (2, 3) or not isinstance(destination, str) or not destination:
        raise ValueError("invalid handoff round or destination")
    identity = {
        "round": round_number,
        "destination": destination,
        "task": normalize_task_content(instruction),
    }
    encoded = json.dumps(identity, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_round_reply(event: dict[str, Any], round_number: int, result: str,
                      now: datetime, elapsed_seconds: float) -> dict[str, Any]:
    if round_number not in (1, 2, 3):
        raise ValueError("round must be 1, 2, or 3")
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not re.fullmatch(r"in:[0-9a-f]{32}", event_id):
        raise ValueError("invalid source event id")
    if not isinstance(result, str) or not result.strip() or len(result) > 6000:
        raise ValueError("round result is empty or too large")
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    seq = int(event["seq"])
    return {
        "from": "cue:sandbox",
        "conversation_id": "tailnet-chat",
        "channel": "tailnet-browser",
        "message_id": round_reply_id(event_id, round_number),
        "reply_to": event_id,
        "text": (f"ROUND{round_number} request={event_id} source_seq={seq} "
                 f"stage=opencode_round{round_number} result={result.strip()} "
                 f"timestamp={stamp} elapsed_seconds={max(0.0, elapsed_seconds):.3f}"),
    }


def _read_limited(opener: Any, url: str, max_bytes: int, timeout: int,
                  accept: str) -> bytes:
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "Cue-delegation-test/1"})
    with opener.open(req, timeout=timeout) as response:
        final = urllib.parse.urlsplit(response.geturl())
        if final.scheme != "https" or final.hostname != "opencode.ai":
            raise DelegationBlocker("official docs request left the opencode.ai HTTPS origin")
        raw = response.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise DelegationBlocker("official OpenCode documentation exceeded the bounded response size")
    return raw


def fetch_opencode_prompt_summary(opener: Any) -> str:
    try:
        spec = json.loads(_read_limited(opener, DOCS_OPENAPI_URL, MAX_OPENAPI_BYTES,
                                        timeout=7, accept="application/json").decode("utf-8"))
        auth_doc = _read_limited(opener, DOCS_AUTH_URL, 30_000, timeout=5,
                                 accept="text/markdown,text/plain;q=0.9,*/*;q=0.1").decode("utf-8")
    except DelegationBlocker:
        raise
    except Exception as exc:
        raise DelegationBlocker(f"official OpenCode documentation unavailable ({type(exc).__name__})") from None

    paths = spec.get("paths", {})
    routes = {
        "prompt": ("/api/session/{sessionID}/prompt", "post"),
        "sessions": ("/api/session", "get"),
        "messages": ("/api/session/{sessionID}/message", "get"),
        "wait": ("/api/experimental/session/{sessionID}/wait", "post"),
        "events": ("/api/event", "get"),
    }
    operations = {name: paths.get(path, {}).get(method)
                  for name, (path, method) in routes.items()}
    if any(not isinstance(operation, dict) for operation in operations.values()):
        missing = ", ".join(name for name, operation in operations.items() if not isinstance(operation, dict))
        raise DelegationBlocker(f"official OpenAPI document lacks required session routes: {missing}")
    operation = operations["prompt"]
    schema = operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {})
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    if "text" not in properties or "text" not in required:
        raise DelegationBlocker("official prompt request schema did not require a text field")
    optional = [field for field in properties if field not in required]
    response_schema = operation.get("responses", {}).get("200", {}).get("content", {}).get("application/json", {}).get("schema", {})
    data_type = response_schema.get("properties", {}).get("data", {}).get("$ref", "queued message")
    wait_responses = operations["wait"].get("responses", {})
    event_content = operations["events"].get("responses", {}).get("200", {}).get("content", {})
    if "204" not in wait_responses or "text/event-stream" not in event_content:
        raise DelegationBlocker("official OpenAPI wait or event-stream response contract changed")
    schemas = spec.get("components", {}).get("schemas", {})
    completion_events = [name for name in (
        "session.execution.started", "session.execution.succeeded",
        "session.execution.failed", "session.execution.interrupted",
    ) if name in schemas]
    if len(completion_events) != 4:
        raise DelegationBlocker("official OpenAPI document did not identify all session.execution lifecycle events")
    normalized_auth = " ".join(auth_doc.split())
    if not all(term in normalized_auth for term in ("OPENCODE_PASSWORD", "Basic auth", "username is always")):
        raise DelegationBlocker("official OpenCode page did not confirm the current Basic Auth/password instructions")
    descriptions = {name: " ".join(str(operations[name].get("description", "")).split())
                    for name in ("prompt", "messages", "wait", "events")}
    return (
        "Canonical prompt route is POST /api/session/{sessionID}/prompt (not prompt_async); JSON requires "
        "{text: string}; optional fields: " + ", ".join(optional)
        + f". HTTP 200 returns {{data: {data_type.rsplit('/', 1)[-1]}}}. "
        + 'OpenAPI: "Returns once the message is queued, not when the agent finishes." '
        + "Recent session listing: GET /api/session. Message history: GET /api/session/{sessionID}/message; "
        + descriptions["messages"].rstrip(".")
        + ". Wait: POST /api/experimental/session/{sessionID}/wait (HTTP 204; experimental); "
        + descriptions["wait"].rstrip(".")
        + ". Completion: GET /api/event streams SSE; lifecycle events: " + ", ".join(completion_events) + ". "
        + descriptions["events"].rstrip(".")
        + ". Server HTTP clients use Basic Auth with username opencode; OPENCODE_PASSWORD sets a fixed password "
        "(otherwise the server uses its configured/generated password)."
    )


def _mailbox_token() -> str:
    try:
        info = MAILBOX_TOKEN_PATH.lstat()
    except OSError:
        raise DelegationBlocker("authorized mailbox token file is unavailable") from None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise DelegationBlocker("authorized mailbox token file failed owner/type/permission checks")
    token = MAILBOX_TOKEN_PATH.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise DelegationBlocker("authorized mailbox token is missing or invalid")
    return token


def _mailbox_request(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    if not path.startswith("/relay/") or path.startswith("//"):
        raise DelegationBlocker("mailbox path is outside the fixed relay API")
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        MAILBOX_BASE_URL + path, data=raw, method=method,
        headers={"Authorization": "Bearer " + _mailbox_token(), "Accept": "application/json",
                 "Content-Type": "application/json", "User-Agent": MAILBOX_USER_AGENT},
    )
    opener = urllib.request.build_opener(NoRedirectHandler())
    try:
        with opener.open(req, timeout=MAILBOX_TIMEOUT_SECONDS) as response:
            max_bytes = (MAILBOX_JOB_LIST_MAX_BYTES
                         if path.split("?", 1)[0] == "/relay/jobs" and method == "GET"
                         else 128_000)
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise DelegationBlocker("mailbox response exceeded the bounded size limit")
            data = json.loads(body.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise DelegationBlocker("mailbox returned an invalid JSON object")
            return response.status, data
    except urllib.error.HTTPError as exc:
        # Error bodies may contain implementation details; expose only status.
        return exc.code, {}
    except DelegationBlocker:
        raise
    except Exception as exc:
        raise DelegationBlocker(f"mailbox request failed ({type(exc).__name__})") from None


def handoff_spec(source_event_id: str, round_number: int) -> dict[str, Any]:
    round_state_key(source_event_id, round_number)  # validates the source; identity is semantic, not event-derived
    if round_number == 2:
        assignee = "local:opencode:general"
        title = "DELEGATE-OPENCODE ROUND2 session title/status"
        instruction = (
            "Round 2, read-only. "
            "Inspect only whether the existing recent OpenCode session in the antigravity_projects folder "
            "can be listed using an already-available OpenCode service/API or installed read-only session listing. "
            "Return the session title and status, or the exact blocker. Do not create a session, send a prompt, "
            "modify files, install software, use network access, elevate permissions, or disclose secrets. "
            "If the folder or service is unavailable, report that exact blocker."
        )
    elif round_number == 3:
        assignee = "muse:vm:manus"
        title = "DELEGATE-OPENCODE ROUND3 read-only project analysis"
        instruction = (
            "Round 3, read-only. "
            "Analyze the antigravity_projects folder only through an already-available, authenticated OpenCode "
            "API/service with an existing session and a verified local/free model. Do not edit files, run shell "
            "commands, install, use network access, auto-approve permissions, or expose secrets. If the folder, "
            "service, authentication/session, or local/free model cannot be verified, return the exact blocker "
            "and no analysis."
        )
    else:
        raise ValueError("only rounds 2 and 3 create mailbox handoffs")
    idempotency_key = handoff_idempotency_key(round_number, assignee, instruction)
    identity_suffix = idempotency_key[:32]
    return {
        "job_id": f"cue-delegate-opencode-{identity_suffix}-round{round_number}",
        "project_id": "agent-bus",
        "conversation_id": f"conv_deleg_{identity_suffix}_r{round_number}",
        "folder": "antigravity_projects",
        "session_mode": "new",
        "type": "task",
        "title": title,
        "instruction": instruction,
        "assignee_id": assignee,
        "allow_write": False,
        "allow_network": False,
        "approval_required": False,
        "create_folder": False,
        "limits": {"correspondence_rounds": 1, "tool_calls": 5 if round_number == 2 else 8,
                   "wall_clock_minutes": 3 if round_number == 2 else 5},
    }


def _job_round(job: dict[str, Any]) -> int | None:
    identity = " ".join(str(job.get(field, ""))
                        for field in ("job_id", "title", "instruction"))
    rounds = {int(value) for value in re.findall(r"\bround\s*([23])\b", identity, re.IGNORECASE)}
    return next(iter(rounds)) if len(rounds) == 1 else None


def _matches_semantic_handoff(job: Any, spec: dict[str, Any]) -> bool:
    if not isinstance(job, dict):
        return False
    return (
        _job_round(job) == _job_round(spec)
        and job.get("assignee_id") == spec["assignee_id"]
        and isinstance(job.get("instruction"), str)
        and normalize_task_content(job["instruction"]) == normalize_task_content(spec["instruction"])
    )


def _check_handoff(job: dict[str, Any], spec: dict[str, Any]) -> None:
    for field in ("job_id", "project_id", "conversation_id", "assignee_id", "title",
                  "folder", "session_mode", "type", "instruction", "create_folder"):
        if job.get(field) != spec[field]:
            raise DelegationBlocker("deterministic mailbox job ID exists with mismatched task scope")
    if job.get("allow_write") is not False or job.get("allow_network") is not False or job.get("approval_required") is not False:
        raise DelegationBlocker("mailbox job receipt did not preserve read-only/no-network scope")


def _check_semantic_handoff(job: dict[str, Any], spec: dict[str, Any]) -> None:
    if not _matches_semantic_handoff(job, spec):
        raise DelegationBlocker("mailbox semantic job match did not preserve task, assignee, and round")
    for field in ("project_id", "folder", "type", "session_mode"):
        if job.get(field) != spec[field]:
            raise DelegationBlocker("mailbox semantic job match did not preserve task scope")
    if (job.get("create_folder") is not False or job.get("allow_write") is not False
            or job.get("allow_network") is not False or job.get("approval_required") is not False):
        raise DelegationBlocker("mailbox semantic job match did not preserve read-only/no-network scope")


def result_reply_id(source_event_id: str, round_number: int, job_id: str, status: str) -> str:
    round_state_key(source_event_id, round_number)
    if round_number not in (2, 3) or not isinstance(job_id, str) or not job_id:
        raise ValueError("invalid result handoff identity")
    if status not in ("done", "input_required"):
        raise ValueError("unsupported result-notice status")
    material = f"result-notice-v1\0{source_event_id}\0{round_number}\0{job_id}\0{status}"
    return "cue-delegate-result-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def build_result_reply(source_event_id: str, round_number: int,
                       job: dict[str, Any]) -> dict[str, Any]:
    spec = handoff_spec(source_event_id, round_number)
    _check_handoff(job, spec)
    status = job.get("state")
    result = job.get("result")
    if status not in ("done", "input_required") or not isinstance(result, dict):
        raise DelegationBlocker("handoff has no supported completed result envelope")
    if result.get("status") != status:
        raise DelegationBlocker("handoff state and result status do not match")
    summary = result.get("final_text") if isinstance(result.get("final_text"), str) else ""
    summary, _ = secretscan.redact(summary)
    summary = " ".join("".join(char if char.isprintable() else " " for char in summary).split())
    summary = summary[:280] or "No concise result summary supplied."
    job_id = job["job_id"]
    return {
        "from": "cue:sandbox",
        "conversation_id": "tailnet-chat",
        "channel": "tailnet-browser",
        "message_id": result_reply_id(source_event_id, round_number, job_id, status),
        "reply_to": source_event_id,
        "text": (f"RESULT request={source_event_id} round={round_number} job_id={job_id} "
                 f"status={status} summary={summary}"),
    }


def _lookup_handoff_job(job_id: str) -> dict[str, Any] | None:
    path = "/relay/jobs/" + urllib.parse.quote(job_id, safe="")
    status, data = _mailbox_request("GET", path)
    if status == 404:
        return None
    if status != 200:
        raise DelegationBlocker(f"mailbox job result lookup failed (HTTP {status})")
    job = data.get("job", data)
    if not isinstance(job, dict):
        raise DelegationBlocker("mailbox returned an invalid job result")
    return job


def poll_handoff_results(state: dict[str, Any],
                         post_reply: Callable[[dict[str, Any]], dict[str, Any]],
                         save_state: Callable[[dict[str, Any]], None],
                         lookup_job: Callable[[str], dict[str, Any] | None] = _lookup_handoff_job
                         ) -> list[dict[str, Any]]:
    """Poll only locally recorded handoff IDs and emit deterministic plain-text notices."""
    rounds = state.setdefault("rounds", {})
    notices = state.setdefault("result_notices", {})
    grouped: dict[str, list[tuple[str, int]]] = {}
    for receipt in rounds.values():
        if not isinstance(receipt, dict):
            continue
        source_id, round_number, job_id = (receipt.get("event_id"), receipt.get("round"),
                                           receipt.get("job_id"))
        if (not isinstance(source_id, str) or not isinstance(round_number, int)
                or round_number not in (2, 3) or not isinstance(job_id, str) or not job_id):
            continue
        try:
            round_state_key(source_id, round_number)
        except ValueError:
            continue
        grouped.setdefault(job_id, []).append((source_id, round_number))

    receipts: list[dict[str, Any]] = []
    for job_id, sources in grouped.items():
        job = lookup_job(job_id)
        if job is None:
            continue
        # A pending/claimed/admitted handoff has no result envelope yet. Keep
        # polling it later instead of turning ordinary in-progress work into
        # a consumer poll_error.
        if job.get("state") not in ("done", "input_required"):
            continue
        for source_id, round_number in sources:
            reply = build_result_reply(source_id, round_number, job)
            message_id = reply["message_id"]
            if message_id in notices:
                continue
            posted = post_reply(reply)
            expected_id = "in:" + message_id
            if (posted.get("ok") is not True or posted.get("admitted") is not True
                    or posted.get("message_id") != expected_id):
                raise RuntimeError("daemon did not confirm the correlated result notice")
            receipt = {
                "event_id": source_id,
                "round": round_number,
                "job_id": job_id,
                "status": job.get("state"),
                "reply_event_id": expected_id,
            }
            notices[message_id] = receipt
            save_state(state)
            receipts.append({"status": "result_notified", **receipt})
    return receipts


def create_or_reuse_handoff(source_event_id: str, round_number: int) -> dict[str, Any]:
    spec = handoff_spec(source_event_id, round_number)
    path = "/relay/jobs/" + urllib.parse.quote(spec["job_id"], safe="")
    status, data = _mailbox_request("GET", path)
    if status == 200:
        job = data.get("job", data)
        _check_handoff(job, spec)
        return job
    if status != 404:
        raise DelegationBlocker(f"mailbox job lookup failed (HTTP {status})")
    status, data = _mailbox_request("GET", "/relay/jobs?project_id=agent-bus&limit=200")
    if status != 200:
        raise DelegationBlocker(f"mailbox semantic job scan failed (HTTP {status})")
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise DelegationBlocker("mailbox semantic job scan returned an invalid job list")
    if len(jobs) >= 200:
        raise DelegationBlocker("mailbox semantic job scan reached its 200-job limit; refusing duplicate creation")
    matches = [job for job in jobs if _matches_semantic_handoff(job, spec)]
    if matches:
        matches.sort(key=lambda job: (
            0 if job.get("state") == "pending" else 1,
            int(job.get("seq", 0)) if isinstance(job.get("seq", 0), int) else 0,
            str(job.get("job_id", "")),
        ))
        job = matches[0]
        _check_semantic_handoff(job, spec)
        return job
    raise DelegationBlocker(
        "no exact or semantic existing handoff matched; Worker POST /relay/jobs "
        "is admin-only, so the daemon credential cannot create a replacement job"
    )


def run_round(round_number: int, event: dict[str, Any], opener: Any) -> str | dict[str, Any]:
    source = event["event_id"]
    if round_number == 1:
        return fetch_opencode_prompt_summary(opener)
    job = create_or_reuse_handoff(source, round_number)
    return {
        "summary": (f"read-only mailbox handoff job: job_id={job['job_id']} "
                    f"assignee={job['assignee_id']} state={job.get('state', 'pending')}"),
        "job_id": job["job_id"],
        "status": job.get("state", "pending"),
    }


def process_delegation(event: dict[str, Any], state: dict[str, Any],
                       post_reply: Callable[[dict[str, Any]], dict[str, Any]],
                       opener: Any, save_state: Callable[[dict[str, Any]], None],
                       run_stage: Callable[[int, dict[str, Any], Any], Any] = run_round) -> list[dict[str, Any]]:
    """Run only the three fixed stages; state keys are source event + round."""
    text = event.get("body", {}).get("text") if isinstance(event.get("body"), dict) else None
    if parse_delegation_text(text) is None:
        raise DelegationBlocker("message body does not match the fixed OpenCode delegation protocol")
    state.setdefault("rounds", {})
    receipts: list[dict[str, Any]] = []
    round2_failed: str | None = None
    for round_number in (1, 2, 3):
        round_started = time.monotonic()
        key = round_state_key(event["event_id"], round_number)
        if key in state["rounds"]:
            continue
        job_id = None
        if round_number == 3 and round2_failed:
            result = f"not attempted because ROUND2 mailbox handoff failed: {round2_failed}"
        else:
            try:
                stage_result = run_stage(round_number, event, opener)
                if isinstance(stage_result, dict):
                    result = stage_result.get("summary")
                    job_id = stage_result.get("job_id")
                    if not isinstance(result, str) or not result.strip():
                        raise DelegationBlocker("stage returned an invalid summary")
                else:
                    result = stage_result
            except DelegationBlocker as exc:
                result = f"BLOCKED: {exc}"
                if round_number == 2:
                    round2_failed = str(exc)
            except TimeoutError:
                result = "BLOCKED: stage timed out; no unbounded retry was started"
                if round_number == 2:
                    round2_failed = "stage timed out"
            except Exception as exc:
                result = f"BLOCKED: bounded stage failed ({type(exc).__name__})"
                if round_number == 2:
                    round2_failed = f"bounded stage failed ({type(exc).__name__})"
        round_elapsed = time.monotonic() - round_started
        reply = build_round_reply(event, round_number, result, datetime.now(timezone.utc),
                                  round_elapsed)
        posted = post_reply(reply)
        expected_event_id = "in:" + reply["message_id"]
        if (posted.get("ok") is not True or posted.get("admitted") is not True
                or posted.get("message_id") != expected_event_id):
            raise RuntimeError(f"daemon did not confirm ROUND{round_number} for source {event['event_id']}")
        receipt = {"round": round_number, "seq": int(event["seq"]), "event_id": event["event_id"],
                   "reply_event_id": expected_event_id,
                   "elapsed_seconds": round(time.monotonic() - round_started, 3)}
        if isinstance(job_id, str) and job_id:
            receipt["job_id"] = job_id
        state["rounds"][key] = receipt
        save_state(state)
        receipts.append(receipt)
    return receipts
