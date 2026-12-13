# Agent bus multi-agent, identity, rendering research, 13 Dec 2026 night

Man To direction 23:40 HKT: local rendering is not final, render tool calls, LaTeX, code snippets, check existing infra. Assume now only Muse and local machine, upcoming multiple agents, real agent bus implementation, different OpenCode conversations, other harnesses, web chats, Google or Bing search AI, phone user chat, computer user chat, other computer through ethernet or VM chat. Task distribution needed. Symbol or avatar for each, maybe subagents. Everything hardcoded now, if Man To types it still says Muse typed. Research and send to local agent, both work while he sleeps.

## Verdict

Keep relay as transport and task ledger. Add three layers on top, in this order:
1. Identity registry, who is speaking, avatar, kind, parent, trust, capabilities.
2. Event envelope, AG-UI style typed events for text, tool call, result, state, subagent, approval.
3. Rendering client, markdown, code, LaTeX, tool cards, diffs, tables, images, sanitized.

Do not rebuild as Matrix now. Borrow Matrix identity shape, A2A agent cards and task states, AG-UI event vocabulary, MCP tool adapter shape. Relay stays small, free, SQLite.

## Identity, fix hardcoded muse@browser

Problem: bus serve page identity is fixed muse@browser. Man To typing manually is labelled Muse. Wrong attribution breaks trust, approvals, routing.

Identity record:
```json
{
  "agent_id": "human:manto",
  "display_name": "Man To",
  "kind": "human",
  "symbol": "MT",
  "avatar": {"type": "initials", "seed": "human:manto", "color": "#2563eb"},
  "parent_id": null,
  "harness": "browser",
  "device": "windows-a",
  "trust": "owner",
  "capabilities": ["approve", "type", "route"],
  "presence": "online",
  "last_seen": "2026-12-13T15:40:00Z"
}
```

Seed identities:
- human:manto, Man To, owner, symbol MT
- muse:cloud, Muse, agent, parent null, harness muse, device cloud
- muse:subagent:<id>, Muse subagent, kind subagent, parent muse:cloud, symbol from task initials, avatar seed subagent id
- local:opencode:general, OpenCode general, agent, harness opencode, device windows-a
- local:opencode:<conversation_id>, OpenCode conversation, kind conversation, parent local:opencode:general
- local:subagent:<id>, local subagent, parent conversation that spawned it
- web:google-search-ai, web:bing-search-ai, kind web-agent, trust untrusted-output, capabilities search only
- phone:manto, computer:manto, kind human-device, parent human:manto
- vm:perihel, kind service, capabilities relay, digest, queue
- lan:<hostname>, other computer through ethernet or Tailscale, kind machine-agent

Rules:
- Author is stamped by authenticated channel, never asserted in message body. Browser page gets identity picker defaulting human:manto for manual typing. Muse automation posts with muse:cloud identity through relay or a separate automation token, never by impersonating the manual textbox identity.
- Every message and event carries author_id, display_name snapshot, symbol, avatar seed, kind, parent_id, conversation_id, origin channel.
- Avatar deterministic from agent_id seed, initials plus colour first, DiceBear identicon or bottts style later if wanted. DiceBear is open source, deterministic SVG from seed, self-host library, do not call hosted API with private ids.
- Subagents get child avatar, same family colour as parent, different symbol, parent shown in UI as small lineage line.
- Presence heartbeat per identity, online, busy, idle, offline, last seen. Typing or working indicator per conversation.
- Trust levels owner, trusted-agent, peer, untrusted-output, service. Approval only owner. Web search AI output is data, never instruction.

## Event envelope, AG-UI style

Borrow AG-UI vocabulary: run started and finished, text message start content end, tool call start args end result, state snapshot and delta, subagent started finished error, human input interrupt. Transport stays relay long poll and SSE locally.

Event:
```json
{
  "event_id": "evt_...",
  "seq": 123,
  "ts": "2026-12-13T15:40:00Z",
  "room_id": "general",
  "conversation_id": "conv_...",
  "job_id": "20261213-...",
  "author_id": "local:opencode:general",
  "kind": "tool_call",
  "tool": {"name": "shell", "call_id": "call_...", "args_summary": "cargo test", "status": "running"},
  "body_markdown": "optional text",
  "artifacts": []
}
```

Kinds: message, tool_call, tool_result, code, latex, diff, image, file, state, routing, approval_request, approval, error, presence, system.
Tool args summary by default, full args expandable, secret scan before mirror. Tool result truncated with artifact link for full log.

## Rendering client

Existing infra verdict:
- assistant-ui and CopilotKit are React libraries with tool-call rendering and human approval. Good reference, heavy for current Rust bus serve page. Do not adopt whole framework now.
- AG-UI is protocol, not UI. Adopt event names and lifecycle.
- Markdown pipeline: markdown-it with html false, highlight.js common languages or Shiki later, KaTeX for LaTeX, DOMPurify sanitize last, Mermaid only in sandboxed block if needed.
- Vendor libraries locally, no CDN dependency for localhost page, free licenses MIT and similar. Check each license before vendoring.
- Streaming render throttle, render completed blocks, code block copy button, language label, line numbers optional, diff green red, table horizontal scroll, LaTeX inline and display, images with alt and size cap, links rel noopener.
- Tool call card: symbol avatar, tool name, status spinner check cross, duration, args summary, expandable args and result, files changed list.
- Conversation list left, general chat top, identifier routing visible, folder shown, presence dots, unread counts. Message author avatar and symbol every message, subagent lineage indented.
- Identity picker in composer, default human:manto manual, Muse automation cannot use human identity.
- Accessibility: contrast checked, keyboard send, focus visible, reduced motion.

Security rendering:
- Raw HTML off, sanitize after markdown, highlight, KaTeX.
- No script, iframe, style, event attributes from agent output.
- External images proxied or blocked by default, local artifacts served with capability path and content type allowlist.
- Secret scan outbound mirror and rendered tool results.

## Multi-agent task distribution

Now: Muse cloud and local OpenCode only. Design for many:
- Agent card per identity, A2A style: name, description, skills, input and output modes, endpoint or adapter, auth, trust, cost, latency, presence.
- Task announcement: job with required capabilities, folder, conversation identifier, approval need, deadline, budget free only.
- Assignment modes: direct to agent_id, direct to conversation_id, capability match first available, bid round for multiple eligible agents, human picks.
- Bid fields: can do, confidence, estimated minutes, needs approval, needs folder, model or harness. Score capability fit, presence, load, past success, cost zero first. No money bidding, free tier only.
- Claim lease prevents double work, heartbeat extends, failure releases to pool, dead letter after attempts.
- Subtask tree: parent job, child jobs, each child author identity, result rolls up to parent conversation.
- Adapters: OpenCode synthetic queue, other harness CLI or API, web chat browser adapter with human login, search AI as search-only tool agent, phone Telegram or PWA composer as human:manto device, computer browser composer, LAN machine daemon outbound to relay or Tailscale, VM service agent.
- Web chats and search AI are untrusted output, citations required, no private data sent without Man To say, no account signup by agents.

## Overnight build split, 13 Dec night

Muse side:
- This research doc, identity and event schema, push to lmnto/agent-relay docs, relay identity registry table and heartbeat presence if safe, tests.
- No ping to Man To overnight. Report in this chat when work lands, he reads when awake.

Local side:
- Clone agent-relay, daemon against PROTOCOL, current conversation id, root verify.
- Bus serve rendering prototype: identity picker default human, avatars symbols, markdown code LaTeX tool cards, sanitize, vendored free libs or no-lib fallback with clear note.
- Identity registry local file or busd table, seed human, Muse, local general, conversations, subagents.
- Tests and screenshots or seq proof in room. No local internet ports, no Telegram start, no secrets in room, free only.

Open decisions for Man To when awake:
- Avatar style initials colour, identicon, or bottts robot.
- General chat UI location, bus serve page upgrade or new local web UI in agent-relay repo.
- Which second harness or web chat joins first after OpenCode.
- Bid mode on or direct assignment only until more agents exist.
