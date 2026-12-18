#!/usr/bin/env python3
"""Pair-by-hash: post SHA-256 of the local daemon token to the bus room.

Muse's Worker admin endpoint registers the hash so the existing daemon
token becomes valid on the Worker mailbox. The token itself is read from
gitignored local state and never printed or posted.
"""
import hashlib, json, os, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "config.json")

with open(CFG, encoding="utf-8") as f:
    cfg = json.load(f)
token = cfg.get("token") or ""
if not token:
    tokfile = os.path.join(cfg["state_dir"], "token.txt")
    with open(tokfile, encoding="utf-8") as f:
        token = f.read().strip()
digest = hashlib.sha256(token.encode()).hexdigest()

root = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
bus = os.path.join(root, "doing-projects", "agent-bus", "target", "debug", "bus.exe")
if not os.path.exists(bus):
    bus = os.path.join(os.path.expanduser("~"), "Documents", "antigravity_projects",
                       "doing-projects", "agent-bus", "target", "debug", "bus.exe")
env = dict(os.environ, AGENT_ID="opencode@antigravity_projects")
out = subprocess.run([bus, "send", "--room", "#muse:verify", "--kind", "chat",
                      "--text", f"LOCAL-TOKEN-HASH {digest}"],
                     capture_output=True, text=True, env=env, timeout=60)
print(out.stdout.strip() or out.stderr.strip()[:200])
print("hash posted, len:", len(digest))
sys.exit(0 if out.returncode == 0 else 1)
