#!/usr/bin/env python3
"""Pure task-routing decision (Round 2 verdict, implemented Round 4/3).

decide(task_type, cards) -> {assignee, tool, reason} or {assignee: None,...}
cards: [{"agent_id", "presence", "capabilities"?, "last_seen"?}, ...]
Presence online/idle/busy counts as available (fresh); offline/absent does not.
Direct assignment first; no auction; bid notice is separate (tasks.py).
"""
import time

LOCAL = "local:opencode:general"
PERIHEL = "vm:perihel:opencode"
MUSE_CLOUD = "muse:cloud"
MUSE_VM = "muse:vm:opencode"
LIGHTPANDA = "vm:perihel:lightpanda"

WRITE_TYPES = {"code_change", "build_test", "write", "code", "build", "test"}
READ_TYPES = {"summarise_file", "local_check", "probe", "status", "read",
              "health", "summarise", "summary"}
REASONING_TYPES = {"reasoning", "review", "long_context", "analysis", "design"}
FETCH_TYPES = {"fetch", "browser", "web", "search", "browse"}
AVAILABLE = {"online", "idle", "busy"}


def _by_id(cards):
    out = {}
    for c in cards or []:
        if not isinstance(c, dict):  # None / malformed entries never crash
            continue
        aid = c.get("agent_id")
        if aid and aid not in out:  # duplicate cards: first wins
            out[aid] = c
    return out


def _available(card, now=None):
    if not card:
        return False
    if str(card.get("presence") or "").lower() in AVAILABLE:
        return True
    ls = card.get("last_seen")
    if isinstance(ls, (int, float)):
        return (time.time() if now is None else now) - ls < 300
    return False


def decide(task_type, cards, now=None):
    """Return {assignee, tool, reason}. assignee None means: release with
    reason as the exact error (never execute out-of-lane)."""
    by = _by_id(cards)
    t = str(task_type or "").strip().lower()
    if t in WRITE_TYPES:
        if _available(by.get(LOCAL), now):
            return {"assignee": LOCAL, "tool": None,
                    "reason": "write lane: local only (real folders, authenticated)"}
        return {"assignee": None, "tool": None,
                "reason": "write lane: local:opencode:general unavailable; writes never route to a VM"}
    if t in READ_TYPES:
        if _available(by.get(LOCAL), now):
            return {"assignee": LOCAL, "tool": None,
                    "reason": "read-only: local first"}
        if _available(by.get(PERIHEL), now):
            return {"assignee": PERIHEL, "tool": None,
                    "reason": "read-only: local unavailable, Perihel standby"}
        return {"assignee": None, "tool": None,
                "reason": "read-only: no available executor (local and Perihel down)"}
    if t in REASONING_TYPES:
        if _available(by.get(MUSE_CLOUD), now) or MUSE_CLOUD in by:
            return {"assignee": MUSE_CLOUD, "tool": None,
                    "reason": "reasoning: Muse cloud primary"}
        if _available(by.get(MUSE_VM), now):
            return {"assignee": MUSE_VM, "tool": None,
                    "reason": "reasoning: Muse VM (registered + fresh presence)"}
        return {"assignee": None, "tool": None,
                "reason": "reasoning: muse:cloud unavailable and muse:vm:opencode not registered/fresh"}
    if t in FETCH_TYPES:
        tool = "lightpanda-untrusted"
        if _available(by.get(LOCAL), now):
            return {"assignee": LOCAL, "tool": tool,
                    "reason": "fetch: lightpanda tool (untrusted-output), local executor"}
        if _available(by.get(PERIHEL), now):
            return {"assignee": PERIHEL, "tool": tool,
                    "reason": "fetch: lightpanda tool (untrusted-output), Perihel executor"}
        return {"assignee": None, "tool": tool,
                "reason": "fetch: no executor available; lightpanda is never an assignee"}
    return {"assignee": None, "tool": None,
            "reason": f"unknown task type '{task_type}': no route"}


def check_assignee(job, self_id):
    """Exact release error when a job lands on the wrong daemon, else None."""
    if not isinstance(job, dict):
        return f"assignee mismatch: missing/invalid job for daemon {self_id}"
    assignee = job.get("assignee") or job.get("to_agent")
    if assignee and assignee != self_id:
        return (f"assignee mismatch: job assigned to {assignee}, "
                f"this daemon is {self_id}; released without executing")
    return None
