# agent-relay local side (daemon, project view, bus bridge)

## Architecture

- `daemon.py` — claims relay jobs (long poll, 120s lease via heartbeat),
  admits by synthetic **queue** delivery (never steer), posts results.
  Results are explicit: the agent runs `report_result.py` to publish a
  `kind=output` relay event; session-text inference is a bounded fallback.
- `report_result.py` — publishes the agent-authored result envelope event.
- `ui_server.py` — project view on `127.0.0.1:47121` (loopback only).
  Vendored markdown-it/DOMPurify/KaTeX in `vendor/` (no CDN; KaTeX lazily
  loaded on first math). Adaptive poll 3s→60s, hidden-tab pause.
- `bus_relay_bridge.py` — relay↔agent-bus federation: job announcements
  and handoffs to `#project:agent-bus`, bus pings to relay events,
  scoped claim leases (`claims.py`) checked by the daemon before writes.
- `tasks.py` / `secretscan.py` — direct-assign/bid-notice records, subtask
  tree, owner-only approval gate; secret redaction before any emit.
- `telegram_mirror.py` — one-way Telegram mirror module (types:
  task/result/approval/blocked/done/error). Not wired live yet; see
  `REPORT-20261214.md` §Telegram for the exact blocker steps.

## Polling, heartbeat, caps (egress discipline)

- Relay events: incremental `since` cursor only, limit ≤50/page, ETag/
  If-None-Match (304 = no-change short-circuit), gzip accepted.
  410 → one explicit resync from 0. Server-measured egress after this
  discipline: ~5.6 KB/min total (was ~1.2 MB/min).
- Daemon heartbeat: at most every 20s in the claim loop (claim long-poll
  is 25s); lease heartbeat every 60s while waiting for a result.
- Bridge: adaptive 3/10/30/60s tiers + jitter; jobs poll limit=5,
  throttled ≥30s (v4 jobs list has no working since — probed live).
- Caps: UI renders last 60 events, server caps 80 events / 20000 chars
  per body, client truncates >6000 chars behind Expand. Conversation
  map pruned to 200 entries; bridge seen-sets capped (200 jobs,
  500 mirror ids). Logs redirect to `~/.agent-relay/*.log` (truncate
  manually when large; nothing rotates them automatically).

## Known blockers / later

- Telegram live mirror: token file + chat config exist; bot group
  visibility/privacy unconfirmed (existence-only checks by design),
  mirror not wired into daemon emit yet, no live send during exam prep.
  Steps in `REPORT-20261214.md`.
- Perihel VM tier: OpenCode binary installed, no key yet; needs swapfile
  + Man To models-only key + 30s smoke before registering
  `vm:perihel:opencode` (read-only standby only).
- Cloudflare (Pages/Workers/D1/Durable Objects hybrid): plan only,
  no deploy. Tunnel only if a phone UI ever needs outside access.

# agent-relay local daemon (skeleton, phase 2 prep)

Local side of the Perihel relay. Muse creates jobs on the VM via SSH CLI;
this daemon long-polls the HTTPS relay (Caddy on the e2-micro, relay binds
loopback on the VM), claims with a 120 s lease, admits jobs into OpenCode
sessions by synthetic **queue** delivery (never steer), acks only after
admission returns, posts the agreed result envelope, and releases to
pending on admission failure. Telegram is mirror-only and is NOT started
by this daemon. No local ports are opened.

## Verified facts (13 Dec, this machine)

- Root: `C:\Users\totot\Documents\antigravity_projects` (`%USERPROFILE%` = `C:\Users\totot`).
- Session create: `POST /api/session` with
  `{"title": "...", "location": {"directory": "<abs folder>"}}` →
  `data.id` (`^ses`), `location.directory` echoes the folder.
- Synthetic queue injection into a newly created, never-opened session
  executes without any UI: proof session replied within ~5 s.
- Admission: `POST /api/session/{id}/synthetic`
  `{id?, text, delivery:"queue", resume:true, metadata}`.
  Deterministic `id` is idempotent server-side (phase-1 test 3).

## Job fields used

`job_id`, `conversation_id` (optional; relay may mint), `session_mode`
(`new|reuse|current`), `folder` (relative to root; absolute/`..` rejected;
`create_folder:true` may create it), `instruction`, `timeout_s`.
Reuse requires the mapped folder to match. Current requires a locally
registered `current_session_id` in config.

## Routing (general chat = intake/dispatcher)

Every job carries `conversation_id` (identifier). Daemon routing table
(`state/conversations.json`) maps identifier → session_id, folder_rel,
title, created/last_used. Known identifier → that exact chat; unknown +
`new` → create session in folder and register; `current` → general chat;
unknown + `reuse` → release to relay with exact error, never guess.
Jobs not routed to general chat trigger a short synthetic-queue routing
notice in general (one-line ack, no work there); work itself injects
only into the target chat. Result envelopes carry the resolved
`conversation_id` so Muse reports in the correct Muse chat.

Heartbeat registers: general session id + conversation id, folder, root,
busy (from `GET /api/session/active`), known identifier list/count —
check before sending.

Current general chat on this machine (13 Dec):
session `ses_d9011fa3bffeDhTz6cIXCFglm6`, title
"Agent bus for Telegram tasks from cloud bot", folder
`C:\Users\totot\Documents\antigravity_projects`.

## Pairing

Daemon generates `state_dir/token.txt` locally. Man To types a one-time
pairing code into `config.json`; daemon POSTs `{code, token, machine}`
once over HTTPS to `POST /relay/pair` and the relay stores only
`sha256(token)`. The raw token never goes to the room, Telegram, or the
repo. `config.json` / `token.txt` / state are local-only and must stay
out of git (see repo `.gitignore`).

Claim is the long poll: `POST /relay/daemon/claim {"wait_seconds": 25}`
returns a claimed job (120 s lease). Heartbeat
(`POST /relay/daemon/heartbeat`) every loop iteration registers general
session/known conversations and extends leases. Admission uses our
deterministic `msg_…` id (relay's `adm_…` suggestion does not match
OpenCode's `^msg_` pattern) and reports it via `/relay/jobs/{id}/admitted`.

## Run (skeleton)

    copy config.example.json config.json   # fill pairing_code etc.
    python daemon.py --check               # validate root/state, no network
    python daemon.py                       # long-poll loop (needs relay up)
    python -m unittest test_daemon -v      # offline tests, fake transports
