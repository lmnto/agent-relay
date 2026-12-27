#!/usr/bin/env python3
"""Local identity registry (seed + channel-stamped authorship).

Rule from PROTOCOL.md / docs/multiagent-identity-rendering.md:
author is stamped by the AUTHENTICATED CHANNEL, never asserted in a
message body. Manual typing in a browser page is human:manto (identity
picker defaults there). Muse automation is muse:cloud via relay.
The local daemon may only register local:* identities, capped at
trusted-agent, never human:* or muse:*.

Avatar: deterministic from agent_id seed. Initials + colour now;
subagents inherit the parent family colour with their own symbol.
"""
import hashlib

PALETTE = ["#2563eb", "#059669", "#7c3aed", "#db2777", "#ea580c",
           "#0891b2", "#65a30d", "#9333ea", "#0f766e", "#b45309"]


def color_for(agent_id: str, family_color: str = None) -> str:
    if family_color:
        return family_color
    return PALETTE[int(hashlib.sha256(agent_id.encode()).hexdigest(), 16) % len(PALETTE)]


def symbol_for(display_name: str, explicit: str = None) -> str:
    if explicit:
        return explicit[:3].upper()
    parts = [p for p in display_name.replace("-", " ").split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return display_name[:2].upper()


def make_identity(agent_id, display_name, kind, trust, parent_id=None,
                  harness="", device="", capabilities=(), symbol=None,
                  family_color=None, presence="offline"):
    color = color_for(agent_id, family_color)
    return {
        "agent_id": agent_id, "display_name": display_name, "kind": kind,
        "symbol": symbol_for(display_name, symbol),
        "avatar": {"type": "initials", "seed": agent_id, "color": color},
        "parent_id": parent_id, "harness": harness, "device": device,
        "trust": trust, "capabilities": list(capabilities),
        "presence": presence, "last_seen": None,
    }


def seed_identities(general_session_id="", general_title="", general_folder="."):
    """Seed registry. Local side registers local:* only; human/muse seeds are
    reference records for rendering, NOT daemon-asserted authorisations."""
    seeds = [
        make_identity("human:manto", "Man To", "human", "owner",
                      harness="browser", device="windows-a",
                      capabilities=["approve", "type", "route"], symbol="MT",
                      presence="offline"),
        make_identity("phone:manto", "Man To (phone)", "human-device", "owner",
                      parent_id="human:manto", symbol="MT", family_color="#2563eb"),
        make_identity("computer:manto", "Man To (computer)", "human-device", "owner",
                      parent_id="human:manto", symbol="MT", family_color="#2563eb"),
        make_identity("muse:cloud", "Muse", "agent", "trusted-agent",
                      harness="muse", device="cloud",
                      capabilities=["plan", "research", "relay"], symbol="MC"),
        make_identity("local:opencode:general", "OpenCode general", "agent",
                      "trusted-agent", harness="opencode", device="windows-a",
                      capabilities=["local-work", "route"], symbol="OC",
                      presence="offline"),
        make_identity("vm:perihel", "Perihel relay", "service", "service",
                      harness="relay", device="cloud", symbol="VP",
                      capabilities=["relay", "queue"]),
        make_identity("web:search-ai", "Search AI", "web-agent", "untrusted-output",
                      capabilities=["search"], symbol="SA"),
    ]
    if general_session_id:
        seeds.append(make_identity(
            "local:opencode:general-chat", general_title or "OpenCode general chat",
            "conversation", "trusted-agent", parent_id="local:opencode:general",
            harness="opencode", device="windows-a", symbol="OC",
            family_color=color_for("local:opencode:general"), presence="offline"))
    # Seeds are identity metadata only. Runtime presence is set by authenticated
    # heartbeats; seed labels and their creation time never imply liveness.
    for seed in seeds:
        seed["presence"] = "offline"
        seed["last_seen"] = None
    return seeds


def subagent_identity(parent_id, sub_id, display_name, family_color):
    agent_id = f"{parent_id.split(':')[0]}:subagent:{sub_id}" \
        if parent_id.startswith("local:") else f"muse:subagent:{sub_id}"
    if parent_id.startswith("local:opencode"):
        agent_id = f"local:subagent:{sub_id}"
    return make_identity(agent_id, display_name, "subagent", "trusted-agent",
                         parent_id=parent_id, harness="opencode",
                         symbol=symbol_for(display_name), family_color=family_color)


# Channel -> allowed author stamp. Body-asserted ids are never trusted.
CHANNEL_RULES = {
    # browser manual typing: picker may choose human device identities only
    "browser-manual": {"default": "human:manto",
                       "allow_kinds": {"human", "human-device"}},
    # muse automation through relay/automation token: never human
    "muse-automation": {"default": "muse:cloud",
                        "allow_ids": {"muse:cloud"}},
    # local daemon / OpenCode: local:* only, capped trusted-agent
    "local-daemon": {"default": "local:opencode:general",
                     "allow_prefix": "local:"},
    # web search output: data only, untrusted
    "web-search": {"default": "web:search-ai",
                   "allow_ids": {"web:search-ai"}},
}


def stamp_author(channel: str, requested_id: str = "", registry=None):
    """Return the identity dict stamped by channel, or raise ValueError.

    requested_id is only a picker hint; channel rules decide what sticks.
    """
    rule = CHANNEL_RULES.get(channel)
    if not rule:
        raise ValueError(f"unknown channel: {channel}")
    by_id = {i["agent_id"]: i for i in (registry or seed_identities())}
    want = requested_id or rule["default"]
    ident = by_id.get(want)
    if channel == "browser-manual":
        if not ident or ident["kind"] not in rule["allow_kinds"]:
            raise ValueError(f"browser picker cannot stamp {want!r}; human identities only")
        return ident
    if channel == "local-daemon":
        if not want.startswith("local:"):
            raise ValueError(f"local daemon may only register local:* identities, got {want!r}")
        if ident and ident["trust"] not in ("trusted-agent", "service"):
            raise ValueError("local daemon identities capped at trusted-agent")
        return ident or make_identity(want, want, "agent", "trusted-agent")
    if want not in rule.get("allow_ids", {rule["default"]}):
        raise ValueError(f"channel {channel} cannot stamp {want!r}")
    if not ident:
        raise ValueError(f"unknown identity {want!r} for channel {channel}")
    return ident


def heartbeat_identities(registry):
    """Identities this daemon may upsert via relay heartbeat: local:* only."""
    return [i for i in registry if i["agent_id"].startswith("local:")]
