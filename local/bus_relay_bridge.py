#!/usr/bin/env python3
"""agent-bus <-> relay federation bridge.

busd stays the local source of truth (rooms, presence, claims, ordered
history). The relay is the cloud ledger (jobs, identities, events).
This bridge federates the two without merging them:

  relay events -> bus room   origin-stamped, never body-trusted authorship
  bus room     -> relay events  origin-stamped with the bus sender

Loop guards (both directions):
  relay->bus skips events authored by the daemon token identity
  (local:opencode:general) — those originated here.
  bus->relay skips this bridge's own bus agent and relay-prefixed text.

Cursors persist in <state_dir>/bus-relay-bridge.json. First run seeds
cursors to the current head (no replay storm) unless --replay is given.
Bus down / relay down: log and retry, never crash.

Run:
  python3 local/bus_relay_bridge.py --config local/config.json \
      [--room '#muse:verify'] [--bus-agent relaybridge@bus] [--once]
"""
import argparse, json, os, random, re, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import daemon as dm
    import claims as clm
    import secretscan as secs
except ImportError:
    from . import daemon as dm
    from . import claims as clm
    from . import secretscan as secs

PROJECT_ROOM = "#project:agent-bus"
CLAIM_RE = re.compile(r"^\[(claim|release)\]\s+scope=(\S+)")

RELAY_PREFIX = "[relay->bus]"
BUS_PREFIX = "[bus->relay]"
LOCAL_AUTHOR = "local:opencode:general"
HISTORY_RE = re.compile(r"\[(\d+)\]\s+(\S+)\s+(\S+)\s+\(([^)]+)\):\s?(.*)")
HISTORY_RE_ALT = re.compile(r"\[(\d+)\]\s+(\S+)\s+\(([^)]+)\):\s?(.*)")


def log(m):
    print(f"bus-relay-bridge: {m}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- pure bits
def parse_bus_history(text):
    """`bus history` lines -> [{seq, author_id, kind, body}].

    Live format: `[196] chat human@telegram (#muse:verify): text`
    (seq, kind, author, room). Older/alt format `[12] author (kind): text`
    is also accepted — told apart by which token carries the `@`.
    """
    out = []
    for line in text.splitlines():
        m = HISTORY_RE.match(line)
        if m and "@" in m.group(3):   # [seq] kind author (room):
            out.append({"seq": int(m.group(1)), "author_id": m.group(3),
                        "kind": m.group(2), "body": m.group(5)})
            continue
        m = HISTORY_RE_ALT.match(line)  # [seq] author (kind):
        if m:
            out.append({"seq": int(m.group(1)), "author_id": m.group(2),
                        "kind": m.group(3), "body": m.group(4)})
    return out


def relay_event_to_bus_text(ev):
    """Relay event -> bus message text, or None to skip (loop guard)."""
    if (ev.get("author_id") or "") == LOCAL_AUTHOR:
        return None  # originated here; already on the bus via other paths
    body = ev.get("body") or ""
    if isinstance(body, str) and body.startswith(RELAY_PREFIX):
        return None
    if isinstance(body, str):
        body, _kinds = secs.redact(body)  # scan before bus emit
    return (f"{RELAY_PREFIX} seq={ev.get('seq')} author={ev.get('author_id')} "
            f"kind={ev.get('kind')} job={ev.get('job_id') or '-'}\n{body}")


def bus_msg_to_relay_body(msg, room):
    """Bus message -> relay event body dict, or None to skip (loop guard)."""
    if msg.get("author_id", "").startswith("relaybridge@"):
        return None
    body = msg.get("body") or ""
    if body.startswith(RELAY_PREFIX):
        return None
    body, _kinds = secs.redact(body)  # scan before relay emit
    return {
        "project_id": "agent-bus",
        "kind": "message",
        "visibility": "project",
        "mentions": [],
        "body": (f"{BUS_PREFIX} room={room} seq={msg.get('seq')} "
                 f"from={msg.get('author_id')} kind={msg.get('kind')}\n{body}"),
    }


# ---------------------------------------------------------------- runners
def bus_bin_default(cfg):
    cands = [
        os.path.join(cfg.get("root", dm.ROOT_DEFAULT), "doing-projects",
                     "agent-bus", "target", "debug", "bus.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "agent-bus", "bin", "bus.exe"),
    ]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return "bus.exe"


def make_bus_runner(bus_bin, agent):
    def run(*args):
        env = dict(os.environ, AGENT_ID=agent)
        r = subprocess.run([bus_bin, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"bus {' '.join(args[:1])} failed rc={r.returncode}: "
                               f"{(r.stderr or r.stdout)[:300]}")
        return r.stdout
    return run


class Bridge:
    def __init__(self, cfg, relay, bus_run, room="#muse:verify", agent="relaybridge@bus",
                 seed=True):
        self.cfg = cfg
        self.relay = relay
        self.bus_run = bus_run
        self.room = room
        self.agent = agent
        self.project_room = PROJECT_ROOM
        self.claims = clm.ClaimStore(cfg["state_dir"])
        self._last_jobs_poll = 0.0
        self.state_path = os.path.join(cfg["state_dir"], "bus-relay-bridge.json")
        self.state = {"relay_since": 0, "bus_seq": 0, "bus_seq_project": None,
                      "seen_jobs": {}, "handoff_done": []}
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    self.state.update(json.load(f))
                seed = False
            except Exception:
                pass
        self.state.setdefault("seen_jobs", {})
        self.state.setdefault("handoff_done", [])
        self.state.setdefault("bus_seq_project", None)
        if seed:
            self._seed()

    def save(self):
        os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(self.state, f)

    def _ensure_bus_identity(self):
        """Register + join so history/send work as the bridge agent.

        An unregistered agent id reads empty history (proven live), so the
        bridge must identify itself properly before seeding or polling.
        """
        for args in (("register", "--agent", self.agent, "--harness", "relay-bridge"),
                     ("join", "--room", self.room),
                     ("join", "--room", getattr(self, "project_room", PROJECT_ROOM))):
            try:
                self.bus_run(*args)
            except Exception as e:
                log(f"bus {' '.join(args[:1])} failed (busd down?): {str(e)[:160]}")

    def _seed(self):
        """First run: jump cursors to current heads; bridge only new traffic."""
        self._ensure_bus_identity()
        try:
            cursor = 0
            for _ in range(20):  # page 50 at a time to the real head
                evs = self.relay.list_events(since=cursor, limit=50) or []
                if not evs:
                    break
                cursor = max(e.get("seq", 0) for e in evs)
                if len(evs) < 50:
                    break
            self.state["relay_since"] = cursor
        except Exception as e:
            log(f"seed relay cursor failed: {e}")
        try:
            msgs = parse_bus_history(self.bus_run("history", "--room", self.room))
            if msgs:
                self.state["bus_seq"] = max(m["seq"] for m in msgs)
        except Exception as e:
            log(f"seed bus cursor failed (busd down?): {e}")
        self.save()
        log(f"seeded cursors relay_since={self.state['relay_since']} bus_seq={self.state['bus_seq']}")

    def poll_relay_to_bus(self):
        sent = 0
        before = self.state["relay_since"]
        try:
            evs = self.relay.list_events(since=before, limit=50) or []
        except dm.CursorTooOld:
            self.state["relay_since"] = 0  # rare explicit resync; next poll pages from 0
            self.save()
            log("relay cursor too old (410): reset to 0 for resync")
            return 0
        for ev in evs:
            self.state["relay_since"] = max(self.state["relay_since"], ev.get("seq", 0))
            text = relay_event_to_bus_text(ev)
            if text is None:
                continue
            self.bus_run("send", "--room", self.room, "--kind", "chat", "--text", text[:4000])
            sent += 1
        if self.state["relay_since"] != before:
            self.save()  # persist even when everything was skipped (loop guard)
        return sent

    def _claims(self):
        if getattr(self, "claims", None) is None:
            self.claims = clm.ClaimStore(self.cfg["state_dir"])
        return self.claims

    def _handle_claim_command(self, msg, room):
        """[claim]/[release] scope=X in a bus room. True if consumed."""
        m = CLAIM_RE.match((msg.get("body") or "").strip())
        if not m:
            return False
        cmd, scope = m.group(1), m.group(2)
        sender = msg.get("author_id")
        store = self._claims()
        if cmd == "claim":
            ok, detail = store.acquire(scope, sender)
            if ok:
                reply = f"[claim] granted scope={clm.normalize_scope(scope)} holder={sender}"
            else:
                reply = f"[claim] conflict scope={clm.normalize_scope(scope)}: {detail}"
                try:  # conflict also visible in relay/project view
                    self.relay._call("POST", "/relay/events", {
                        "project_id": "agent-bus", "kind": "message",
                        "visibility": "project", "mentions": [],
                        "body": f"[claim] room={room} {detail}"}, timeout=20)
                except Exception:
                    pass
        else:
            reply = (f"[claim] released scope={clm.normalize_scope(scope)} by={sender}"
                     if store.release(scope, sender) else
                     f"[claim] release denied scope={clm.normalize_scope(scope)} (not holder)")
        self.bus_run("send", "--room", room, "--kind", "chat", "--text", reply[:2000])
        return True

    def _poll_bus_room(self, room, cursor_key, relay_kind):
        cursor = self.state.get(cursor_key)
        if isinstance(cursor, int):
            # Incremental: only new messages since cursor (local bus, cheap).
            msgs = parse_bus_history(self.bus_run(
                "history", "--room", room, "--since", str(cursor), "--limit", "100"))
        else:  # first sight: seed from full recent history below
            msgs = parse_bus_history(self.bus_run("history", "--room", room))
        if cursor is None:  # first sight: seed to head, forward nothing old
            self.state[cursor_key] = max([m["seq"] for m in msgs], default=0)
            self.save()
            return 0
        if cursor and not msgs:
            # Possible room reset (busd DB recreated, seq restarted at 1):
            # probe the head; if head < cursor the cursor is unrecoverable.
            probe = parse_bus_history(self.bus_run("history", "--room", room))
            head = max([m["seq"] for m in probe], default=0)
            if head and head < cursor:
                log(f"bus room {room} reset detected (head {head} < cursor {cursor}); resync")
                self.state[cursor_key] = head
                self.save()
                return 0
        sent = 0
        for msg in msgs:
            if msg["seq"] <= cursor:
                continue
            if self._handle_claim_command(msg, room):
                self.state[cursor_key] = msg["seq"]
                cursor = msg["seq"]
                continue
            body = bus_msg_to_relay_body(msg, room)
            if body is None:
                self.state[cursor_key] = msg["seq"]
                cursor = msg["seq"]
                continue
            body["kind"] = relay_kind
            if relay_kind == "ping":
                body["mentions"] = ["muse:cloud"]  # relay v4: ping requires a mention
            try:
                self.relay._call("POST", "/relay/events", body, timeout=20)
            except Exception:
                self.state[cursor_key] = cursor  # advance only after success
                self.save()
                raise
            self.state[cursor_key] = msg["seq"]
            cursor = msg["seq"]
            sent += 1
        self.save()
        return sent

    def poll_bus_to_relay(self):
        sent = self._poll_bus_room(self.room, "bus_seq", "message")
        sent += self._poll_bus_room(getattr(self, "project_room", PROJECT_ROOM),
                                      "bus_seq_project", "ping")
        return sent

    @staticmethod
    def build_handoff(job):
        """Handoff packet: job, conversation, author, files, tests, artifacts,
        next_step, claim state. Refs only (path/url), never blobs."""
        res = job.get("result") or {}
        return {
            "job_id": job.get("job_id"), "conversation_id": job.get("conversation_id"),
            "state": job.get("state"), "title": job.get("title"),
            "author_id": res.get("author_id"), "status": res.get("status"),
            "final_text": (res.get("final_text") or "")[:2000],
            "files_changed": (res.get("files_changed") or [])[:50],
            "tests_run": res.get("tests_run") or [],
            "artifact_links": (res.get("artifact_links") or [])[:20],
            "next_step": res.get("next_step"),
            "claim_state": "checked-before-write (claims.json, bridge-owned leases)",
        }

    def poll_jobs_to_bus(self, min_interval_s=30):
        """Announce new relay jobs in the project room (deduped, persisted).

        Jobs endpoint is newest-first with no working since (probed live), so
        poll limit=5 at most every min_interval_s and dedupe by job_id/state.
        """
        now = time.time()
        if now - getattr(self, "_last_jobs_poll", 0) < min_interval_s:
            return 0
        self._last_jobs_poll = now
        seen = self.state.setdefault("seen_jobs", {})
        done_handoffs = self.state.setdefault("handoff_done", [])
        jobs = self.relay.list_jobs(limit=5) or []
        sent = 0
        for job in reversed(jobs):
            jid, state = job.get("job_id"), job.get("state")
            if not jid:
                continue
            if jid not in seen:
                text = (f"[relay->bus] job={jid} conversation={job.get('conversation_id')} "
                        f"state={state} type={job.get('type')} title={job.get('title')}")
                self.bus_run("send", "--room", getattr(self, "project_room", PROJECT_ROOM),
                             "--kind", "chat", "--text", text[:2000])
                sent += 1
            seen[jid] = state
            if state in ("done", "failed", "dead") and jid not in done_handoffs:
                packet = json.dumps(self.build_handoff(job), ensure_ascii=False)[:3500]
                self.bus_run("send", "--room", getattr(self, "project_room", PROJECT_ROOM),
                             "--kind", "chat", "--text", f"[handoff] job={jid}\n{packet}")
                done_handoffs.append(jid)
                sent += 1
        # cap persisted dedupe sets
        if len(seen) > 200:
            for k in list(seen)[:100]:
                del seen[k]
        self.state["handoff_done"] = done_handoffs[-200:]
        self.save()
        return sent

    TIERS = (3, 10, 30, 60)

    def run_forever(self, poll_seconds=3, max_polls=None):
        self._ensure_bus_identity()
        polls = 0
        tier = 0
        while max_polls is None or polls < max_polls:
            polls += 1
            activity = 0
            for name, fn in (("relay->bus", self.poll_relay_to_bus),
                             ("jobs->bus", self.poll_jobs_to_bus),
                             ("bus->relay", self.poll_bus_to_relay)):
                try:
                    n = fn()
                    activity += n
                    if n:
                        log(f"{name} forwarded {n}")
                except Exception as e:
                    log(f"{name} error (retrying): {str(e)[:200]}")
            tier = 0 if activity else min(tier + 1, len(self.TIERS) - 1)
            if max_polls is None or polls < max_polls:
                # poll_seconds kept for CLI compat; schedule is adaptive tiers.
                time.sleep(self.TIERS[tier] + random.uniform(0, 1))  # jitter
        return polls


def main(argv=None):
    ap = argparse.ArgumentParser(description="agent-bus <-> relay federation bridge")
    ap.add_argument("--config", default="local/config.json")
    ap.add_argument("--room", default="#muse:verify")
    ap.add_argument("--bus-agent", default="relaybridge@bus")
    ap.add_argument("--bus-bin")
    ap.add_argument("--poll-seconds", type=float, default=3)
    ap.add_argument("--once", action="store_true", help="one poll cycle then exit")
    ap.add_argument("--replay", action="store_true", help="start from cursor 0 (replay all)")
    a = ap.parse_args(argv)
    cfg = dm.load_config(a.config)
    token = dm.ensure_token(cfg["state_dir"])
    relay = dm.RelayClient(cfg["relay_base_url"], token)
    bridge = Bridge(cfg, relay, make_bus_runner(a.bus_bin or bus_bin_default(cfg), a.bus_agent),
                    room=a.room, agent=a.bus_agent, seed=not a.replay)
    log(f"running room={a.room} agent={a.bus_agent} once={a.once}")
    bridge.run_forever(poll_seconds=a.poll_seconds, max_polls=1 if a.once else None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
