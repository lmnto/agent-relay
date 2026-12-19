# Free-tier setup notes (Cloudflare, researched 15 Dec 2026)

For the Muse VM Worker mailbox. Numbers are daily unless noted;
all reset 00:00 UTC and fail closed (error, never a surprise bill) on
Workers Free. No credit card required for Free.

## Quotas that matter for this mailbox

| Product | Free allowance | Watch-out |
|---|---|---|
| Workers requests | 100,000/day (all Workers on account) | Claim long-poll (25s) + heartbeat ≈ 3.5k/day/daemon — fine. UI polls back off to 60s. |
| Workers CPU | 10 ms/request, 128 MB RAM | Keep handlers thin: parse, one D1 query, serialize. No heavy JSON scans per request. |
| D1 rows read | 5,000,000/day | Index `events.seq`, `jobs.state`; `since` queries must not full-scan. |
| D1 rows written | 100,000/day | 1 write per event/result/claim — orders of magnitude under cap. |
| D1 storage | 5 GB total, 500 MB/database | Jobs/events are small (≤8 KB events); prune done jobs after archival if ever needed. |
| Durable Objects (SQLite) | 100,000 requests/day, 5 GB stored total | One DO per project for seq/lease coordination fits; don't fan out per-request DO calls. |
| Workers KV | 100k reads/day, **1,000 writes/day**, 1 GB | Writes are the trap — do NOT store per-event state in KV. |
| R2 | 10 GB stored, 1M writes + 10M reads/month, zero egress | Artifact blobs if ever needed; refs only in events. Not needed for v1. |
| Queues | 10,000 ops/day | Not needed; claim-long-poll model already works. |

Cloudflare charges nothing for bandwidth/egress on Workers at any plan —
the old 800 MB budget discipline still applies to *request counts* and
payload sizes, not transfer bytes.

## Setup checklist for the Muse VM agent

1. Worker (single, thin handlers) + D1 database `agent-relay`:
   tables `jobs(job_id PK, state, lease_expires, attempts, payload_json, result_json)`,
   `events(seq INTEGER PK AUTOINCREMENT, kind, job_id, author_id, body, mentions_json, created_at)`,
   `identities(agent_id PK, json, last_seen)`, `daemons(agent_id PK, machine, token_hash, last_heartbeat)`.
2. Indexes: `events(seq)`, `jobs(state, lease_expires)`.
3. ETag on `GET /relay/events`: `"<max_seq>"`; 304 when `since == max_seq`.
   Gzip when `Accept-Encoding: gzip`. 410 when `since` < retained window.
4. Claim: `wait_seconds<=30` server-side cap; lease 120s; heartbeat renews.
   Jobs in `claimed` past `lease_expires` return to pending on read.
5. Secret scan on every POST body (same patterns as local
   `secretscan.py`); reject 400 with kind names only.
6. Egress guard mirrors v5: warn 70% / block 90% of a *request-count*
   budget for nonessential routes (events POST, jobs list); claim/
   heartbeat/result/health never blocked.
7. Pairing: one-time codes hashed at rest; daemon tokens stored as
   sha256 only. Per-daemon tokens (local, Perihel, Muse VM separate).
8. Verify with the local mock-contract suite shapes in
   `test_worker_contract.py` (same requests/responses), then point the
   local daemon at the Worker URL via `RELAY_BASE_URL` and pair.

## Alternatives considered

- Tunnel (cloudflared) to Muse VM: exposes the VM, needs a standing
  process; rejected by Man To decision (Worker mailbox instead).
- Keep relay on Muse VM public port: loopback-only by policy; no.
- Workers Paid ($5/mo): unnecessary at our request volumes (~5k/day).
