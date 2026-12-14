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
except ImportError:
    from . import daemon as dm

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
    return (f"{RELAY_PREFIX} seq={ev.get('seq')} author={ev.get('author_id')} "
            f"kind={ev.get('kind')} job={ev.get('job_id') or '-'}\n{body}")


def bus_msg_to_relay_body(msg, room):
    """Bus message -> relay event body dict, or None to skip (loop guard)."""
    if msg.get("author_id", "").startswith("relaybridge@"):
        return None
    body = msg.get("body") or ""
    if body.startswith(RELAY_PREFIX):
        return None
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
        self.state_path = os.path.join(cfg["state_dir"], "bus-relay-bridge.json")
        self.state = {"relay_since": 0, "bus_seq": 0}
        if os.path.exists(self.state_path):
            try:
                self.state.update(json.load(open(self.state_path, encoding="utf-8")))
                seed = False
            except Exception:
                pass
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
                     ("join", "--room", self.room)):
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

    def poll_bus_to_relay(self):
        msgs = parse_bus_history(self.bus_run("history", "--room", self.room))
        sent = 0
        for msg in msgs:
            if msg["seq"] <= self.state["bus_seq"]:
                continue
            self.state["bus_seq"] = msg["seq"]
            body = bus_msg_to_relay_body(msg, self.room)
            if body is None:
                continue
            self.relay._call("POST", "/relay/events", body, timeout=20)
            sent += 1
        if sent:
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
