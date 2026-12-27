#!/usr/bin/env python3
"""Consume fresh verified Muse messages; PONG ordinary messages and handle one fixed delegation protocol.

Polls the existing daemon at 100.65.29.63:47130 every two seconds. Message
bodies are untrusted data: they are schema-checked but never interpreted,
forwarded to a model, or executed. Historical events through seq 68 are
permanently outside the processing window; deterministic reply IDs and a
private persistent ledger make retries idempotent.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from socket import gethostname
from typing import Any

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import opencode_delegation

BASE_URL = "http://100.65.29.63:47130"
EXPECTED_AGENT = "muse:vm:manus"
EXPECTED_TAILSCALE_IP = "100.65.29.63"
EXPECTED_SENDER = "muse.tail764ba.ts.net"
EXPECTED_CONVERSATION = "tailnet-chat"
EXPECTED_CHANNEL = "tailnet-browser"
POLL_SECONDS = 2.0
RESULT_POLL_SECONDS = 30.0
INITIAL_CURSOR = 68
MAX_EVENT_AGE_SECONDS = 30
EVENT_ID_RE = re.compile(r"^in:[0-9a-f]{32}$")
BODY_FIELDS = {"from", "conversation_id", "text", "reply_to", "job_id", "received_at", "channel"}
CREDENTIALS_PATH = Path.home() / ".local/state/manus-agent-bus-daemon/credentials.json"
STATE_DIR = Path.home() / ".local/state/manus-agent-bus-daemon/cue-wake-consumer"
STATE_PATH = STATE_DIR / "state.json"


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_port_secret(path: Path = CREDENTIALS_PATH) -> str:
    """Read the daemon's existing local credential without displaying it."""
    if path.is_symlink():
        raise RuntimeError("credential file must not be a symlink")
    st = path.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise RuntimeError("credential file owner or permissions are unsafe")
    data = json.loads(path.read_text(encoding="utf-8"))
    secret = data.get("port_secret") if isinstance(data, dict) else None
    if not isinstance(secret, str) or len(secret) < 32:
        raise RuntimeError("authorized daemon credential is missing or invalid")
    return secret


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def verified_muse_event(event: dict[str, Any], *, now: datetime | None = None) -> tuple[bool, str]:
    """Strictly validate a fresh, new Muse browser message; never inspect its intent."""
    try:
        seq = int(event.get("seq"))
    except (TypeError, ValueError):
        return False, "invalid_sequence"
    if seq <= INITIAL_CURSOR:
        return False, "historical_sequence"
    if event.get("kind") != "browser_message":
        return False, "wrong_event_kind"
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id):
        return False, "invalid_event_id"
    body = event.get("body")
    if not isinstance(body, dict) or set(body) != BODY_FIELDS:
        return False, "invalid_body_schema"
    if (body.get("from") != EXPECTED_SENDER
            or body.get("conversation_id") != EXPECTED_CONVERSATION
            or body.get("channel") != EXPECTED_CHANNEL):
        return False, "unverified_sender_or_room"
    if body.get("reply_to") is not None or body.get("job_id") is not None:
        return False, "not_a_root_message"
    text = body.get("text")
    if not isinstance(text, str) or not text or len(text) > 16_000:
        return False, "invalid_text_field"
    received_at = _parse_utc(body.get("received_at"))
    created_at = _parse_utc(event.get("created_at"))
    if received_at is None or created_at is None:
        return False, "invalid_timestamp"
    if abs((created_at - received_at).total_seconds()) > 5:
        return False, "timestamp_mismatch"
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = (current - received_at).total_seconds()
    if age < -5 or age > MAX_EVENT_AGE_SECONDS:
        return False, "stale_or_future_event"
    return True, "verified"


def make_reply_id(event_id: str) -> str:
    if not EVENT_ID_RE.fullmatch(event_id):
        raise ValueError("invalid source event id")
    return "cue-wake-pong30s-" + event_id.removeprefix("in:")


def build_reply(event: dict[str, Any], hostname: str, now: datetime) -> dict[str, Any]:
    ok, reason = verified_muse_event(event, now=now)
    if not ok:
        raise ValueError(reason)
    seq = int(event["seq"])
    event_id = event["event_id"]
    utc = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "from": "cue:sandbox",
        "conversation_id": EXPECTED_CONVERSATION,
        "channel": EXPECTED_CHANNEL,
        "message_id": make_reply_id(event_id),
        "reply_to": event_id,
        "text": f"PONG-30S hostname={hostname} UTC={utc} event=seq:{seq} id={event_id}",
    }


def _write_state(state: dict[str, Any], path: Path) -> None:
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        payload = json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, path)
    os.chmod(path, 0o600)


def _load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"cursor": INITIAL_CURSOR, "claimed": {}, "replied": {}, "rejected": {},
                "rounds": {}, "result_notices": {}}
    if path.is_symlink():
        raise RuntimeError("consumer state file must not be a symlink")
    st = path.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise RuntimeError("consumer state owner or permissions are unsafe")
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("cursor"), int):
        raise RuntimeError("consumer state is invalid")
    state["cursor"] = max(INITIAL_CURSOR, state["cursor"])
    for key in ("claimed", "replied", "rejected", "rounds", "result_notices"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def already_processed(event_id: str, state: dict[str, Any]) -> bool:
    return event_id in state["replied"] or event_id in state["rejected"]


class QueueConsumer:
    def __init__(self, *, credentials_path: Path = CREDENTIALS_PATH,
                 state_path: Path = STATE_PATH, poll_seconds: float = POLL_SECONDS,
                 result_poll_seconds: float = RESULT_POLL_SECONDS):
        self.token = load_port_secret(credentials_path)
        self.state_path = state_path
        self.poll_seconds = poll_seconds
        self.result_poll_seconds = max(1.0, float(result_poll_seconds))
        self._last_result_poll = 0.0
        self.hostname = gethostname()
        self.opener = urllib.request.build_opener(NoRedirectHandler())
        self.state = _load_state(state_path)

    def _request_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json", "User-Agent": "agent-relay/5"}
        if raw is not None:
            headers["Content-Type"] = "application/json"
        if path != "/health":
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(BASE_URL + path, data=raw, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=4) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError(f"daemon returned HTTP {response.status}")
                decoded = json.loads(response.read(256_000).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"daemon returned HTTP {exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"daemon request failed ({type(exc).__name__})") from None
        if not isinstance(decoded, dict):
            raise RuntimeError("daemon returned an invalid JSON object")
        return decoded

    def verify_endpoint(self) -> None:
        health = self._request_json("GET", "/health")
        if (health.get("ok") is not True
                or health.get("agent_id") != EXPECTED_AGENT
                or health.get("tailscale_ip") != EXPECTED_TAILSCALE_IP):
            raise RuntimeError("the configured tailnet endpoint identity did not match")

    def _post_round_reply(self, reply: dict[str, Any]) -> dict[str, Any]:
        result = self._request_json("POST", "/message", reply)
        expected = "in:" + reply["message_id"]
        if (result.get("ok") is not True or result.get("admitted") is not True
                or result.get("message_id") != expected):
            raise RuntimeError("daemon did not confirm the correlated reply")
        return result

    def _process_delegation(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        return opencode_delegation.process_delegation(
            event, self.state, self._post_round_reply, self.opener,
            lambda state: _write_state(state, self.state_path))

    def _lookup_handoff_job(self, job_id: str) -> dict[str, Any] | None:
        path = "/relay/jobs/" + urllib.parse.quote(job_id, safe="")
        status, data = opencode_delegation._mailbox_request("GET", path)
        if status == 404:
            return None
        if status != 200:
            raise opencode_delegation.DelegationBlocker(
                f"mailbox job result lookup failed (HTTP {status})")
        job = data.get("job", data)
        if not isinstance(job, dict):
            raise opencode_delegation.DelegationBlocker("mailbox returned an invalid job result")
        return job

    def poll_handoff_results_once(self, *, force: bool = False) -> list[dict[str, Any]]:
        rounds = self.state.get("rounds", {})
        has_handoff = any(
            isinstance(receipt, dict) and receipt.get("round") in (2, 3)
            and isinstance(receipt.get("job_id"), str) and receipt.get("job_id")
            for receipt in rounds.values())
        if not has_handoff:
            return []
        now = time.monotonic()
        if not force and now - self._last_result_poll < self.result_poll_seconds:
            return []
        self._last_result_poll = now
        return opencode_delegation.poll_handoff_results(
            self.state, self._post_round_reply,
            lambda state: _write_state(state, self.state_path), self._lookup_handoff_job)

    def resume_acked_delegation(self, event_id: str) -> list[dict[str, Any]]:
        """Resume only a previously fresh event already PONG-acked by this consumer."""
        receipt = self.state.get("replied", {}).get(event_id)
        if not isinstance(receipt, dict) or not EVENT_ID_RE.fullmatch(event_id):
            raise RuntimeError("no prior authenticated PONG receipt exists for this source event")
        if (receipt.get("post_seconds", MAX_EVENT_AGE_SECONDS + 1) > MAX_EVENT_AGE_SECONDS
                or receipt.get("observation_to_reply_seconds", MAX_EVENT_AGE_SECONDS + 1) > MAX_EVENT_AGE_SECONDS):
            raise RuntimeError("the recorded PONG receipt is outside the original freshness window")
        try:
            seq = int(receipt["seq"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError("the prior PONG receipt has no valid source sequence") from None
        page = self._request_json("GET", "/events?" + urllib.parse.urlencode({"since": max(0, seq - 1), "limit": 50}))
        events = page.get("events")
        if not isinstance(events, list):
            raise RuntimeError("daemon events response is invalid")
        source = next((e for e in events if isinstance(e, dict) and e.get("event_id") == event_id and e.get("seq") == seq), None)
        reply = next((e for e in events if isinstance(e, dict) and e.get("event_id") == receipt.get("reply_event_id")), None)
        if not source or not reply:
            raise RuntimeError("the original source or its correlated PONG event is unavailable")
        reply_body = reply.get("body") if isinstance(reply.get("body"), dict) else {}
        if (reply.get("kind") != "browser_reply" or reply_body.get("from") != "cue:sandbox"
                or reply_body.get("reply_to") != event_id
                or not str(reply_body.get("text") or "").startswith("PONG-30S ")):
            raise RuntimeError("the previous reply does not prove a correlated consumer acknowledgement")
        proof_time = _parse_utc(reply.get("created_at"))
        if proof_time is None:
            raise RuntimeError("the correlated PONG event has no valid timestamp")
        ok, reason = verified_muse_event(source, now=proof_time)
        if not ok:
            raise RuntimeError(f"the source was not fresh and verified when previously acknowledged: {reason}")
        body = source.get("body") if isinstance(source.get("body"), dict) else {}
        if opencode_delegation.parse_delegation_text(body.get("text")) is None:
            raise RuntimeError("the acknowledged source does not match the fixed delegation protocol")
        return self._process_delegation(source)

    def poll_once(self) -> list[dict[str, Any]]:
        cycle_started = time.monotonic()
        cursor = int(self.state["cursor"])
        path = "/events?" + urllib.parse.urlencode({"since": cursor})
        page = self._request_json("GET", path)
        events = page.get("events")
        if not isinstance(events, list):
            raise RuntimeError("daemon events response is invalid")
        receipts: list[dict[str, Any]] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            try:
                seq = int(event.get("seq"))
            except (TypeError, ValueError):
                continue
            if seq <= int(self.state["cursor"]):
                continue
            event_id = event.get("event_id")
            if not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id):
                key = f"seq:{seq}"
                self.state["rejected"][key] = {"seq": seq, "reason": "invalid_event_id"}
                self.state["cursor"] = seq
                _write_state(self.state, self.state_path)
                receipts.append({"seq": seq, "status": "rejected", "reason": "invalid_event_id"})
                continue
            if already_processed(event_id, self.state):
                self.state["cursor"] = seq
                _write_state(self.state, self.state_path)
                continue
            ok, reason = verified_muse_event(event)
            if not ok:
                self.state["rejected"][event_id] = {"seq": seq, "reason": reason}
                self.state["cursor"] = seq
                _write_state(self.state, self.state_path)
                receipts.append({"seq": seq, "event_id": event_id, "status": "rejected", "reason": reason})
                continue
            # Claim locally before POST. Retries reuse the stable event-derived ID.
            self.state["claimed"].setdefault(event_id, {"seq": seq})
            _write_state(self.state, self.state_path)
            if opencode_delegation.parse_delegation_text(event["body"].get("text")) is not None:
                round_receipts = self._process_delegation(event)
                receipt = {"seq": seq, "event_id": event_id, "status": "delegated",
                           "rounds": round_receipts,
                           "observation_to_reply_seconds": round(time.monotonic() - cycle_started, 3)}
                self.state["replied"][event_id] = receipt
                self.state["cursor"] = seq
                _write_state(self.state, self.state_path)
                receipts.append(receipt)
                continue
            post_started = time.monotonic()
            reply = build_reply(event, self.hostname, datetime.now(timezone.utc))
            result = self._request_json("POST", "/message", reply)
            reply_id = "in:" + reply["message_id"]
            if (result.get("ok") is not True or result.get("admitted") is not True
                    or result.get("message_id") != reply_id):
                raise RuntimeError(f"daemon did not confirm the reply for sequence {seq}")
            receipt = {
                "seq": seq,
                "event_id": event_id,
                "reply_event_id": reply_id,
                "post_seconds": round(time.monotonic() - post_started, 3),
                "observation_to_reply_seconds": round(time.monotonic() - cycle_started, 3),
                "cue_wake_dispatched": result.get("cue_wake_dispatched"),
            }
            self.state["replied"][event_id] = receipt
            self.state["cursor"] = seq
            _write_state(self.state, self.state_path)
            receipts.append({"status": "replied", **receipt})
        next_since = page.get("next_since")
        if isinstance(next_since, int) and next_since > self.state["cursor"]:
            self.state["cursor"] = next_since
            _write_state(self.state, self.state_path)
        receipts.extend(self.poll_handoff_results_once())
        return receipts

    def run(self, *, once: bool = False) -> None:
        self.verify_endpoint()
        print(json.dumps({"service": "cue-tailnet-queue-consumer", "status": "started",
                          "poll_seconds": self.poll_seconds, "historical_cutoff": INITIAL_CURSOR}), flush=True)
        while True:
            cycle_started = time.monotonic()
            try:
                for receipt in self.poll_once():
                    print(json.dumps(receipt, separators=(",", ":")), flush=True)
            except Exception as exc:
                # Deliberately omit event bodies, credentials, and response bodies.
                print(json.dumps({"status": "poll_error", "error": str(exc)[:180]}), file=sys.stderr, flush=True)
            if once:
                return
            time.sleep(max(0.0, self.poll_seconds - (time.monotonic() - cycle_started)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="verify endpoint and perform one poll, then exit")
    parser.add_argument("--resume-acked-event-id", help="resume fixed delegation rounds only for a previously verified and PONG-acked event")
    args = parser.parse_args()
    try:
        consumer = QueueConsumer()
        if args.resume_acked_event_id:
            consumer.verify_endpoint()
            receipts = consumer.resume_acked_delegation(args.resume_acked_event_id)
            print(json.dumps({"status": "resumed_delegation", "rounds": receipts}, separators=(",", ":")), flush=True)
        else:
            consumer.run(once=args.once)
    except Exception as exc:
        print(json.dumps({"status": "fatal", "error": str(exc)[:180]}), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
