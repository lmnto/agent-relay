#!/usr/bin/env python3
"""Baton context packet (Muse cloud -> local -> Perihel -> Muse VM).

One JSON packet carried in the job instruction / output event body.
Authorship is always relay-stamped from the sender's daemon token;
packet-internal from_agent is advisory and must match the stamp.
Pure functions; no I/O beyond secretscan.
"""
import hashlib, json, re, time

try:
    import secretscan as secs
except ImportError:
    from . import secretscan as secs

MAX_HOPS = 8
TTL_S = 1800
MARKER_RE = re.compile(r"^BATON-R(\d+)-([A-Z0-9][A-Z0-9_-]*)-OK$")


def agent_token(agent_id):
    return re.sub(r"[^A-Z0-9]+", "-", str(agent_id).upper()).strip("-")


def marker_for(round_no, agent_id):
    return f"BATON-R{round_no}-{agent_token(agent_id)}-OK"


def packet_id(round_no, from_agent, job_id):
    return hashlib.sha256(f"{round_no}|{from_agent}|{job_id}".encode()).hexdigest()[:12]


def make_packet(*, round_no, from_agent, to_agent, conversation_id, job_id,
                parent_job_id=None, relay_seq_head=0, session_ids=None,
                summary="", artifacts=None, files_changed=None, tests_run=None,
                next_step=None, model_id=None, hop_count=1, now=None):
    now = time.time() if now is None else now
    return {
        "packet_id": packet_id(round_no, from_agent, job_id),
        "round": round_no, "kind": "baton",
        "from_agent": from_agent, "to_agent": to_agent,
        "conversation_id": conversation_id, "job_id": job_id,
        "parent_job_id": parent_job_id, "relay_seq_head": relay_seq_head,
        "session_ids": dict(session_ids or {}),
        "markers": [marker_for(round_no, from_agent)],
        "summary": str(summary)[:500],
        "artifacts": list(artifacts or [])[:20],
        "files_changed": list(files_changed or [])[:50],
        "tests_run": list(tests_run or []),
        "next_step": next_step, "model_id": model_id,
        "hop_count": int(hop_count),
        "expires_at": now + TTL_S,
    }


def complete_hop(packet, agent_id, session_id=None, summary=None, next_step=None):
    """Return the next packet copy after `agent_id` completes its hop."""
    nxt = json.loads(json.dumps(packet))
    new_round = int(packet.get("round") or 0) + 1
    nxt["round"] = new_round
    nxt["from_agent"] = agent_id
    # packet_id is deterministic over round|from|job: recompute for the new hop
    # so the completed packet still validates (id changes with round/from).
    nxt["packet_id"] = packet_id(new_round, agent_id, packet.get("job_id"))
    nxt["hop_count"] = int(packet.get("hop_count") or 1) + 1
    if session_id:
        nxt.setdefault("session_ids", {})[agent_id] = session_id
    marker = marker_for(new_round, agent_id)
    nxt["markers"] = list(packet.get("markers") or []) + [marker]
    if summary is not None:
        nxt["summary"] = str(summary)[:500]
    if next_step is not None:
        nxt["next_step"] = next_step
    return nxt


def validate(packet, seen_ids=None, now=None):
    """-> (status, errors). status: ok | duplicate | stop | invalid.

    duplicate = packet_id already seen (idempotent no-op, not an error).
    stop = expired or hop cap exceeded (park, do not forward).
    """
    now = time.time() if now is None else now
    if not isinstance(packet, dict) or packet.get("kind") != "baton":
        return "invalid", ["not a baton packet"]
    errors = []
    for field in ("packet_id", "round", "from_agent", "to_agent",
                  "conversation_id", "job_id", "expires_at"):
        if packet.get(field) in (None, ""):
            errors.append(f"missing field: {field}")
    # Type guards (bool is not int): never raise on malformed packets.
    if type(packet.get("round")) is not int and packet.get("round") is not None:
        errors.append("round must be int")
    if not isinstance(packet.get("expires_at"), (int, float)) or isinstance(packet.get("expires_at"), bool):
        if packet.get("expires_at") is not None:
            errors.append("expires_at must be a number")
    if type(packet.get("hop_count")) is not int and packet.get("hop_count") is not None:
        errors.append("hop_count must be int")
    if len(str(packet.get("summary") or "")) > 500:
        errors.append("summary exceeds 500 chars")
    if len(str(packet.get("next_step") or "")) > 500:
        errors.append("next_step exceeds 500 chars")
    tests_run = packet.get("tests_run") or []
    if not isinstance(tests_run, list) or len(tests_run) > 50:
        errors.append("tests_run exceeds 50 entries")
    elif any(len(str(t)) > 200 for t in tests_run):
        errors.append("tests_run entry exceeds 200 chars")
    markers = packet.get("markers") or []
    for m in markers:
        if not MARKER_RE.match(str(m)):
            errors.append(f"bad marker format: {m}")
    expected_marker = marker_for(packet.get("round") or 0, packet.get("from_agent") or "")
    if expected_marker not in markers:
        errors.append(f"missing marker for round/from: {expected_marker}")
    for a in packet.get("artifacts") or []:
        if isinstance(a, dict):
            if "content" in a or "blob" in a:
                errors.append("artifact carries blob content; refs only (path/url/sha/size)")
            if not any(k in a for k in ("path", "url", "sha")):
                errors.append("artifact ref lacks path/url/sha")
    blob = json.dumps(packet, ensure_ascii=False)
    findings = secs.scan(blob)
    if findings:
        errors.append(f"secret scan hit: {[k for k, _s, _e in findings]}")
    expected = packet_id(packet.get("round"), packet.get("from_agent"), packet.get("job_id"))
    if packet.get("packet_id") and packet.get("packet_id") != expected:
        errors.append("packet_id mismatch (not deterministic for round|from|job)")
    if seen_ids is not None and packet.get("packet_id") in seen_ids:
        return "duplicate", errors
    if errors:
        return "invalid", errors
    if now > float(packet.get("expires_at") or 0):
        return "stop", ["packet expired"]
    if int(packet.get("hop_count") or 0) > MAX_HOPS:
        return "stop", [f"hop_count {packet.get('hop_count')} exceeds cap {MAX_HOPS}"]
    return "ok", []
