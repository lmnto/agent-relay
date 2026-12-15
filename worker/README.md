# Cloudflare Worker mailbox relay, plan and code

Status: code prepared, tests pass, NOT deployed. No secrets in repo.
Deploy needs Man To approval and his Cloudflare account. Free plan only.

Why: Perihel GCP VM closed after HK$0.01 egress. Relay on Muse VM binds
loopback 127.0.0.1:47120, local Windows daemon cannot reach it. Worker
mailbox is reachable from both sides, no VM egress, no tunnel into Muse VM.

## Design choice: Worker + one SQLite Durable Object

- One DO named `mailbox-v1` holds all state, single writer. Claim, lease,
  dedupe, heartbeat are serialized by construction, same semantics as
  relay.py SQLite. No distributed lock needed.
- No KV: free KV writes cap 1,000/day, heartbeat every 30s alone is
  2,880 writes/day. KV is out.
- No D1: workable, but claim needs conditional UPDATE ... WHERE state=
  'pending' plus retry, and every poll is a query. DO is simpler and its
  free quotas match D1 rows anyway.
- State is one JSON value in DO storage, saved after each mutation.
  Mailbox scale is tens of jobs, thousands of events max. Events pruned
  at 20,000. If state ever passes a few MB, split jobs/events into DO
  SQLite tables, protocol unchanged.

## Free tier budget, checked 2026-12-15

Workers Free: 100,000 requests/day, 10ms CPU/invocation.
Durable Objects Free: 100,000 requests/day, 13,000 GB-s duration/day,
SQLite rows read 5M/day, written 100,000/day, 5GB stored.
Source: developers.cloudflare.com/workers/platform/pricing

Traffic estimate per daemon, tuned for quota:
- Heartbeat 60s (was 30s): 1,440/day. Fresh window stays 90s, so daemon
  must heartbeat at 60s or faster. Keep 30s if only local daemon:
  2,880/day, still fine.
- Claim short poll: wait_seconds clamped to 2 server-side. Daemon loops
  claim with 5s idle backoff: about 17,280/day worst case idle, less
  when jobs flow. Long poll 25s is banned: a held DO request burns
  duration, 25s x 3,456 polls x 0.125GB is about 10,800 GB-s, near the
  13,000 GB-s free cap. Short poll avoids it.
- Events poll since-cursor every 15s from UI/daemon: 5,760/day.
- Jobs, results, status: hundreds/day.
Total worst case about 30,000 requests/day for local daemon plus Muse VM
daemon, under one third of free cap. Self cap in code: 80,000/day, then
429 fail closed, resets 00:00 UTC. Nothing auto-upgrades, no card needed
for Workers Free.

CPU: each request is small JSON plus one state save. Well under 10ms.
Payload caps kept from relay v4: body 128KB, instruction 32KB, event
8KB, final_text 16KB. Artifact links for anything larger. Secret scan
on instruction, event body, final_text, exact_error.

## Protocol compatibility

Same paths and envelopes as PROTOCOL.md v5: health, pair, daemon
heartbeat/claim/rotate-token, jobs list/get, admitted/release/result,
bid, events, projects, identities, status. Daemon change is config only:
relay_base_url becomes https://agent-relay-mailbox.<account>.workers.dev
Claim response job envelope, routing hint, suggested_admission_id,
approval gate, assignee routing, dead letter alert event, author
stamping by channel namespace, all preserved and unit tested.

New admin surface, Muse side, replaces relayctl direct DB access:
- POST /relay/jobs, admin token, create job
- POST /relay/jobs/{id}/approve|cancel|assign, admin token
- POST /relay/admin/pair-code, admin token, returns single-use 30min code
- POST /relay/admin/import, admin token, one-time migration, refuses
  when mailbox non-empty
Admin token: Muse generates 32+ char token, stores hash only as Worker
secret ADMIN_TOKEN_HASH via wrangler secret put. Token itself lives in
Muse secure storage, never repo, never chat. Daemon tokens unchanged:
daemon generates, Worker stores SHA-256 hash only.

## Migration

1. Export: scripts/export-relay-db.py relay.db > import.json, chmod 600.
   Carries jobs, events, identities, daemon token hashes. Active leases
   reset to pending, admission id deterministic, no double inject.
2. Reality check: Muse VM relay.db is fresh, 3 jobs, 11 events, 1 token
   (muse:vm:opencode). Local daemon token hash lives in Perihel DB on
   stopped VM disk, unreachable. So local daemon re-pairs once with a
   new code, or import Perihel export later if disk is ever read.
   Re-pair is the clean path, 1 code, daemon config relay_base_url edit.
3. Import once, verify status counts, heartbeat from both daemons,
   proof job local and Muse VM, then retire loopback relay to standby.

## Deploy steps, after approval only

1. Man To Cloudflare account, Workers Free, no paid plan, no card link
   beyond what account already has. Confirm plan shows Free.
2. wrangler deploy from this folder. wrangler secret put ADMIN_TOKEN_HASH.
3. Import or fresh start, pair local daemon, update local config
   relay_base_url, restart daemon single instance.
4. Proof: health, heartbeat fresh, claim proof job, result done, events
   cursor, status usage_today small. Screenshot UI relay status green.
5. Rollback: point daemon relay_base_url back, Worker keeps state,
   nothing else touched. Perihel stays TERMINATED either way.

## Files

- src/core.js, pure mailbox state machine, no Cloudflare APIs
- src/index.js, Worker front door plus RelayMailbox Durable Object
- test/core.test.mjs, 9 tests: pairing, lifecycle, lease, dead letter,
  approval, events dedupe, guards, quota, import
- scripts/export-relay-db.py, relay.db to import JSON
- wrangler.toml, free plan, one SQLite DO binding

Run tests: node --test test/core.test.mjs
