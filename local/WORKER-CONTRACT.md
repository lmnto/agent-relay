# Worker mailbox contract (local adapter side)

The Cloudflare Worker (Muse builds it) mirrors the v5 relay surface.
The local daemon only needs these endpoints; paths/shapes are identical to
the Perihel relay so the adapter is a config change, not a rewrite.

## Config (local)

- `relay_base_url` in gitignored `local/config.json`; alias
  `worker_base_url` accepted; env `RELAY_BASE_URL` overrides both.
- Read once at process start — restart daemon to switch mailbox.
- Bearer token: `state_dir/token.txt` (gitignored, never logged).
  Pairing: daemon generates token locally, one-time code typed into
  config, `POST /relay/pair {code, token, machine}` once; mailbox stores
  only `sha256(token)`. Rotation = pair a fresh token/code.

## Endpoints (daemon token auth unless noted)

| Endpoint | Request | Response |
|---|---|---|
| `GET /relay/health` | — | `{ok, service, version}` |
| `POST /relay/pair` | `{code, token, machine}` | `{paired, machine}` |
| `POST /relay/daemon/heartbeat` | `{general_session_id, busy, known_conversations[], identities[], ...}` | `{ok, pending, lease_seconds, identities_upserted[], identities_rejected[]}` |
| `POST /relay/daemon/claim` | `{wait_seconds<=30}` | `{job\|null}` — claim IS the long poll; lease 120s starts server-side |
| `POST /relay/jobs/{id}/admitted` | `{admission_id}` | ack after synthetic queue admission only |
| `POST /relay/jobs/{id}/release` | `{exact_error}` | job back to pending, attempts++ |
| `POST /relay/jobs/{id}/result` | result envelope | done |
| `GET /relay/events?since&limit<=50` | ETag/If-None-Match, gzip | `{events[], next_since}`; 304 no-change; 410 cursor-too-old |
| `POST /relay/events` | `{kind, body, job_id?, mentions?}` ping requires ≥1 mention | `{seq, event_id}` |
| `GET /relay/jobs?limit`, `/relay/projects`, `/relay/identities`, `/relay/status` | status only | dashboards |

## Semantics the adapter relies on

- Lease: 120s from claim; heartbeat renews; expiry → redeliverable.
- Dedupe: deterministic admission id `msg_+sha256(job:conv:session)[:26]`
  makes re-admission idempotent; events consumed by monotonic `since`
  cursor persisted by consumer; result keyed by job_id.
- Caps: body 131072, instruction 32768, event 8192, final 16384;
  secret scan rejects secret-shaped payloads server-side too.
- Egress fail-closed warn 70% / block 90% of budget, essential paths
  (claim/heartbeat/result/health) never blocked.
- Errors: 401 bad token, 404 unknown route/job, 410 cursor too old,
  400 validation (incl. ping-without-mention).
- Offline: daemon catches transport errors, sleeps 5s, retries forever
  with jitter; release backoff 10/20/40/80/160/300s for deterministic
  routing errors; max 5 attempts → dead letter.

`test_worker_contract.py` implements this contract as a loopback mock
Worker and proves claim→ack→explicit-result, lease-expiry redelivery
with dedupe, ETag 304, auth failure, and offline behaviour against the
real daemon code.

## MCP facade (same Worker, `/mcp`)

Streamable-HTTP JSON-RPC, static Bearer auth (per-agent token issued at
pairing). Reference implementation: `local/mcp_facade.py` (loopback,
on-demand). Tools:

- `list_recent_events {since, limit<=50}` → `{events, since, next_since}`
- `post_event {body, kind=message, mentions[]}` → `{seq, event_id, redacted[]}`
  (ping requires ≥1 mention; secret scan redacts before emit)
- `get_status {}` → relay status object

This is what Claude/ChatGPT/Gemini custom connectors attach to (public
HTTPS on the Worker; Claude requires port 443 URL + OAuth or static
header; ChatGPT Business/Enterprise; Gemini US personal).

## A2A agent card

`/.well-known/agent-card.json` (also `/agent-card.json`): see
`local/agent-card.json` — name/description/url/version, capabilities
(streaming/pushNotifications false for now), bearer authentication,
skills chat/local-work/status. Serve the same JSON from the Worker so
A2A frameworks (LangGraph/CrewAI/Azure-AWS agents) can discover us.
Task execution stays on the relay claim path; A2A is discovery +
message delegation, not a second job engine.

Free-tier discipline: all three layers share the one Worker request
budget (100k/day); MCP/A2A are request-driven only, no polling loops,
no egress beyond explicit calls.
