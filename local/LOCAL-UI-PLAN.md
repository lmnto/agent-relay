# Local Agent Relay UI: implementation and rollout plan

## What is in this sandbox build

The local conversation screen now uses a simple two-pane layout: searchable conversation list on the left, conversation header and messages in the main pane, and a fixed composer at the bottom. New conversations are one click. Messages render oldest-to-newest and land at the bottom on first load; new messages follow only if the reader was already at the bottom. Scrolling up keeps the reading position. Message timestamps are hidden; event sequence and heartbeat timestamps remain in local state for ordering and freshness.

Search matches conversation ID, title, and message text. ID matches rank first, title matches next, and message matches last; results show why they matched. Sender, recipient, and scope are explicit in the composer. The recipient menu labels offline/busy/idle/online accurately, while GCP Perihel stays disabled. Online/busy/idle require a heartbeat from the previous 90 seconds; seed records never imply that a machine is online. Settings show local identity, loopback connection, data source, and presence rules without exposing credentials.

The page source is `local/ui_page.html`. The Node server is the canonical launcher used by `local/start_ui_node.cmd`; the Python fallback serves the same page and matching conversation/search/message routes. The app remains loopback-only.

The Node page polls no faster than every 15 seconds while visible and waits 60 seconds while hidden. On the server, state and identity reads are coalesced and cached in memory for 15 seconds; a cache miss makes at most one each of the project, event, jobs, and identity reads. Event reads use `since` and `limit<=50` without requiring ETag/304 or cursor-too-old/410 behavior, which the current upstream Worker v5 does not provide. A 429 honors `Retry-After` (capped at five minutes) or backs off for 30 seconds, with no immediate retry. Agent Bus history uses incremental `--since` and `--limit 100` queries and retains at most 80 cached events. These are per-process safeguards, not a shared/global Worker budget or a guarantee against other clients consuming free-tier quota.

## Research patterns used

- [Gemini chat history](https://support.google.com/gemini/answer/13666746) puts recent chats in a side panel and offers a dedicated search action. This prototype keeps search visible beside the conversation list and searches IDs, titles, and message content.
- [Open WebUI chat](https://docs.openwebui.com/features/chat/) documents a prominent New Chat action, sidebar history, and response auto-scroll that can be disabled while someone reads earlier content. This prototype uses those patterns while preserving the selected scroll position when a reader moves up.

These are interaction references, not copied layouts.

## Local API and CLI contract

Use the UI API on its own machine only, by default at `http://127.0.0.1:47121`. The server enforces loopback host/origin checks and must not be exposed on a LAN or public interface.

Loopback is a network boundary, not user/process authentication: any process running as a local user that can reach the port can read the UI data and invoke its API, including the send path. Use it only on a machine/account whose local processes are trusted. The `to` recipient and `scope` fields are UI message metadata in the local Bus envelope; they do not prove that the selected recipient received or acted on a message. A local Bus receipt does not guarantee recipient delivery or a Cue wake.

| Operation | Request | Result |
| --- | --- | --- |
| Read state | `GET /api/state` | Projects, conversations, events, identities, and work status |
| Search | `GET /api/search?q=<text>` | Ranked conversation ID/title/message matches with snippets |
| Capabilities | `GET /api/capabilities` | Machine-readable identities, scopes, and capabilities |
| New local conversation | `POST /api/conversations` with optional `{"title":"..."}` | Stable UI conversation ID, persisted locally |
| Send from UI | `POST /api/ping` with `author_id`, `conversation_id`, `to`, `scope`, and `text` | Local Bus receipt or local echo; does not by itself prove recipient delivery or a Cue wake |

The first agent CLI surface is intentionally safe and read-focused:

```text
node local/relay-ui-cli.js status --json
node local/relay-ui-cli.js conversations --json
node local/relay-ui-cli.js search "ID, title, or words from a message" --json
node local/relay-ui-cli.js show --conversation CONVERSATION_ID --json
node local/relay-ui-cli.js new --title "Local task" --json
```

It never sends messages. JSON output gives agents stable fields to parse without screen scraping. Message sending stays in the UI/API approval path.

Task status summaries exposed in `/api/state`, `/api/tasks`, the CLI `status` result, and the Work status panel contain only whitelisted status codes, labels, and generic rationale. They omit task titles/text, commands, free-text approval reasons, job IDs, and author/assignee identifiers. An assignment is labeled as recorded, not as proof that execution started; a bid notice remains notice-only.

## Multi-VM rollout

1. **One VM at a time.** Run one loopback UI and CLI on each machine, with its own config and state directory. Keep each binding on `127.0.0.1`; do not tunnel or publish port 47121.
2. **Use the existing relay as the boundary.** Machines coordinate through the existing authenticated Relay/Agent Bus path and heartbeat identity records. Do not make one VM call another VM's local API directly. Do not share state directories, tokens, or local conversation maps between machines.
3. **Keep identity and status explicit.** Use one stable identity per agent/device, a specific conversation ID for routing, and a fresh heartbeat for live status. Stale/missing means offline; disabled is its own state.
4. **Keep first CLI release small.** Ship state, list, search, show, and local conversation creation first. Each CLI call has a short command and structured JSON output. Do not add arbitrary shell execution or remote writes to the local API.
5. **Add MCP only after CLI stabilizes.** If an agent host needs MCP, wrap the same allowlisted read-only CLI/API as a local stdio server on that VM. Keep tool names and parameters close to the CLI (`search(query)`, `show(conversation_id)`, `new(title)`). Do not add a network MCP listener.
6. **Add outbound tools only with a user-approved send route.** Keep sender identity, recipient, conversation ID, scope, and duplicate/idempotency behavior explicit. Confirm end-to-end delivery and Cue wake as separate outcomes; a local Bus receipt is not proof of either.

## Next verification step

This source snapshot has no machine config, saved credentials, or live Bus executable. Node checks use isolated Worker/Bus mocks; they do not verify a production Worker deployment, live Bus, recipient delivery, Cue wake, or a production rollout. Any later machine-specific verification must be performed on the machine that owns its credentials and Bus executable, with delivery and wake outcomes checked separately.
