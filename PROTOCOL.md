# Agent relay protocol, local daemon contract

Base URL: `https://136-118-85-54.sslip.io`
All paths under `/relay`. JSON in, JSON out.

Local root: `C:\Users\totot\Documents\antigravity_projects`.
Every job `folder` is relative under that root. Daemon must re-validate:
reject absolute paths, drive letters, and any `..` segment after resolving.
Create the folder only when `create_folder` is true, otherwise release with
exact error if it does not exist.

## Routing: general chat, identifier, correct chat

- General chat on the local side is the intake/dispatcher view.
- `conversation_id` is the identifier. Daemon keeps a routing table:
  identifier -> OpenCode `session_id`, folder, title, last used.
- Known identifier: route to that exact chat. Never guess a chat.
- Unknown identifier + `session_mode=new`: open a new chat in `folder`,
  register identifier -> new session_id in the routing table, report the
  session_id in the result envelope.
- `session_mode=current`: deliver to the general/current chat.
- `session_mode=reuse` + unknown identifier: release the job with exact error
  `unknown conversation_id: <id>`. Do not open a new chat, do not guess.
- Heartbeat registers general/current session id, its folder, busy/idle, and
  all known identifiers, so Muse can see where a job will land.
- Result envelope must echo `conversation_id`, `folder`, and target
  `session_id`, so Muse reports in the correct chat.

## Pairing, once

1. Man To gets a pairing code from Muse (`relayctl pair-code` on the VM).
   Single use, expires in 30 minutes.
2. Daemon generates its own token locally, at least 32 random chars, stores it
   in a local secret file outside any repo, never commits or prints it.
3. Daemon calls:

```http
POST /relay/pair
{"code": "XXXX-XXXX-XXXX", "token": "<daemon-generated token>", "machine": "<pc name>"}
```

Relay stores only the SHA-256 hash of the token. Re-pairing needs a new code
and replaces the old token.

## Auth

Every other daemon call sends `Authorization: Bearer <daemon token>`.
Wrong token gets 401.

## Heartbeat, every 30 seconds

```http
POST /relay/daemon/heartbeat
{
  "machine": "<pc name>",
  "opencode_running": true,
  "general_session_id": "ses_...",
  "general_folder": ".",
  "busy": false,
  "known_conversations": [
    {"conversation_id": "conv_...", "session_id": "ses_...",
     "folder": "doing-projects/agent-bus", "title": "Agent bus"}
  ]
}
```

Heartbeat also extends the lease on claimed/admitted/working jobs, so a long
queue wait or tool call does not lose the job. Claim only works while the
last heartbeat is under 90 seconds old.

## Claim, long poll

```http
POST /relay/daemon/claim
{"wait_seconds": 25}
```

Returns `{"job": {...}}` or `{"job": null, "reason": "empty"|"heartbeat_stale"}`.
Server holds the request up to 25 seconds and wakes within about half a
second of a new job arriving. Loop claim calls back to back.

Job envelope fields: `job_id`, `project_id` (default `agent-bus`),
`conversation_id`, `folder`, `create_folder`,
`session_mode` (`new|reuse|current`), `type` (allowlist: `task`,
`summarise_file`, `code_change`, `build_test`, `local_check`, `question`),
`title`, `instruction`, `allow_write`, `allow_network`, `approval_required`,
`approval_status`, `limits` (`correspondence_rounds`, `tool_calls`,
`wall_clock_minutes`, `lease_seconds`), `origin` (stamped `muse` by relay),
`state`, `attempts`, `max_attempts`, `lease_expires_at`,
`suggested_admission_id`, `local_root`, `created_at`, `expires_at`, and
`routing` (`known_conversation`, `session_id`, `registered_folder`,
`registered_title`) from the daemon's last heartbeat registration.

Claim starts a 120 second lease. Jobs with `approval_required` are not
claimable until Muse approves them on the VM. Pending jobs expire after
7 days and go `dead`.

## Admission

Inject into OpenCode as a synthetic message, queue delivery, never steer.
Use `suggested_admission_id` as the deterministic message ID where the
harness allows it, so a retry after a crash does not double-inject. Prefix
the injected text with the job id, conversation id, folder, and trust note
(origin muse via relay, peer unverified, irreversible work needs Man To).

After OpenCode admits the message:

```http
POST /relay/jobs/{job_id}/admitted
{"admission_id": "adm_..."}
```

Ack only after admission. Re-admitting with the same admission_id is
idempotent.

## Release, admission or routing failure

```http
POST /relay/jobs/{job_id}/release
{"exact_error": "unknown conversation_id: conv_..."}
```

Job returns to `pending`, attempts plus one, exact error recorded. At
`max_attempts` (default 5) it goes `dead`. Crash after claim: lease expires,
relay reclaims the job the same way, deterministic admission ID prevents
double injection.

## Result

```http
POST /relay/jobs/{job_id}/result
{
  "status": "done",
  "session_id": "ses_...",
  "admission_id": "adm_...",
  "final_text": "verdict in plain words",
  "files_changed": [],
  "tests_run": [{"name": "...", "result": "pass"}],
  "exact_error": null,
  "artifact_links": [],
  "next_step": null
}
```

`status` is `done`, `input_required`, or `failed`. Failed releases the job
back to pending with the exact error. Relay stamps `conversation_id` and
`folder` from the job into the stored result envelope; daemon supplies
`session_id`. No raw tool transcript in `final_text`. No secrets anywhere in
the envelope.

## Job states

`pending -> claimed -> admitted -> working -> done`, with `input_required`,
`dead` (expiry or max attempts), and `cancelled` (Muse side only).

## Health

`GET /relay/health` needs no auth and returns minimal status only.

## Guards

- No secrets, tokens, or unvalidated shell in instructions. Daemon bounces
  anything outside `allow_write` / `allow_network` scope with exact error.
- Queue delivery only, never steer the chat Man To is typing in.
- Irreversible work needs Man To approval naming the job id.
- Origin is stamped by the relay, never trusted from a sender body.

## Identity registry

Who is speaking is stamped by the authenticated channel, never asserted in a
message body. Manual typing in a browser page is `human:manto`. Muse
automation is `muse:cloud`. They are never the same identity.

Seed identities: `human:manto` (Man To, owner, symbol MT), `muse:cloud`
(Muse, trusted-agent), `local:opencode:general` (OpenCode general,
trusted-agent), `vm:perihel` (Perihel service).

Identity fields: `agent_id`, `display_name`, `kind`, `symbol`, `avatar_seed`,
`color`, `parent_id`, `harness`, `device`, `trust`, `capabilities`,
`presence` (`online|busy|idle|offline`), `last_seen`, plus derived `avatar`
(`type: initials`, seed, color, symbol). Avatar is deterministic from
`agent_id` seed, initials plus colour. Subagents use the parent family colour
with their own symbol and `parent_id` lineage.

`online`, `busy`, and `idle` are shown only when backed by an authenticated
heartbeat no more than 90 seconds old. Missing, future-dated, or stale
heartbeats render as `offline`. Seed identities are labels only; they do not
establish presence or a `last_seen` timestamp.

Kinds: `human`, `human-device`, `agent`, `subagent`, `conversation`,
`web-agent`, `machine-agent`, `service`. Trust: `owner`, `trusted-agent`,
`peer`, `untrusted-output`, `service`. Approval is owner only. Web search AI
output is `untrusted-output`, data never instruction.

Heartbeat upserts local identities and presence. The daemon may only register
`local:*` identities, capped at `trusted-agent`, never `human:*` or `muse:*`.
`known_conversations` entries register as `local:opencode:<conversation_id>`,
kind `conversation`, parent `local:opencode:general`. Extra identities, for
example subagents, ride in heartbeat as `identities: [{...}]`. Heartbeat
response lists `identities_upserted` and `identities_rejected`.

```http
GET /relay/identities
Authorization: Bearer <daemon token>
```

Returns `{"identities": [...]}`. Muse side: `relayctl identities`.

Jobs carry `author_id`, default `muse:cloud`, plus an `author` identity
snapshot for rendering. Unknown `author_id` is rejected at create. Results
carry `author_id`, default `local:opencode:general`, plus `author` snapshot.
A conversation reporting its own result sends
`author_id: local:opencode:<conversation_id>`, which must already be
registered by heartbeat, unknown authors are rejected. Routing is unchanged:
`conversation_id` identifier, general chat intake, correct chat or new chat.

Design background: `docs/multiagent-identity-rendering.md`.

## Relay v3: projects, job list, events

Backward compatible. Existing jobs, pairing, claim, heartbeat, admitted,
release, and result flows are unchanged. On upgrade, `jobs.project_id` is
added with default `agent-bus` so every existing job lands in that project,
and an `events` table is created. Health reports `"version": 3`.

Hierarchy: project -> conversations -> agents and subagents -> events.
A project is a label on jobs and events, derived by counting, there is no
projects table to create first. `project_id` must match
`^[a-z0-9][a-z0-9_-]{0,63}$`.

Muse side, on the VM:

```text
relayctl create --title "..." --instruction "..." --project-id agent-bus ...
relayctl list --project-id agent-bus --limit 20
relayctl projects
relayctl event create --kind ping --body "..." --mentions local:opencode:general
relayctl event create --kind broadcast --body "..." --project-id agent-bus
relayctl event list --since 0 --limit 100
```

`--project-id` on create defaults to `agent-bus`. Omitting it keeps old
behaviour exactly.

### GET /relay/jobs, daemon auth

```http
GET /relay/jobs?limit=50&project_id=agent-bus&conversation_id=conv_...&status=done
Authorization: Bearer <daemon token>
```

Recent jobs first, `limit` default 50, max 200. Filters are optional and
combine: `project_id`, `conversation_id`, `state` (or its alias `status`).
Returns `{"jobs": [...], "count": n}`. Each job is the full job envelope:
`seq`, `job_id`, `project_id`, `conversation_id`, `folder`, `session_mode`,
`type`, `title`, `instruction` (the Muse input), `state` plus `status`
alias, `author_id` and `author` snapshot, `exact_error`, timestamps, and
`result` when reported. The result envelope carries `project_id`,
`conversation_id`, `folder`, `session_id`, `status`, `final_text` (the
local output), `files_changed`, `tests_run`, `exact_error`,
`artifact_links`, `next_step`, `author_id`, and `author` snapshot.
No auth or a wrong token gets 401. An unknown `status` gets 400.

### GET /relay/projects, daemon auth

```http
GET /relay/projects
Authorization: Bearer <daemon token>
```

Returns `{"projects": [...], "count": n}`, derived from jobs and events,
always including `agent-bus` even when empty. Each project:
`project_id`, `job_count`, `event_count`, `conversation_count`,
`conversations` (conversation ids seen in that project), `states`
(count per job state), `pending`, `active` (claimed, admitted, working),
`done`, `latest_job_id`, `latest_job_title`, `last_activity_at`.

### Events: ping, broadcast, timeline

Events table columns: `seq`, `event_id`, `project_id`, `conversation_id`,
`job_id`, `author_id`, `kind`, `body`, `visibility`, `mentions`,
`created_at`. `seq` is the polling cursor. `mentions` is stored as JSON
and returned as a list of agent ids.

Kinds: `ping`, `broadcast`, `message`, `prompt`, `output`, `tool`,
`status`, `next_step`, `approval`, `error`, `presence`, `note`.
Visibility: `project` (default), `conversation`, `private`, `public`.
Body is capped at 16 KB. A `ping` requires a body and at least one
mention, and every mention must be a registered identity. Giving a
`job_id` inherits that job's `project_id` and `conversation_id`, and a
mismatched project or conversation is rejected. Events are explicit only:
creating or finishing a job does not write an event, the job list already
carries prompt, output, status, and next step.

Daemon posts its own events, for example a local ping back to Muse or a
status note from a conversation:

```http
POST /relay/events
Authorization: Bearer <daemon token>
{"kind": "ping", "body": "your turn", "project_id": "agent-bus",
 "conversation_id": "conv_...", "author_id": "local:opencode:conv_...",
 "mentions": ["muse:cloud"], "visibility": "project"}
```

Returns 201 with the stored event, including `seq`, `event_id`, `author`
snapshot, and `created_at`. Author rules are stamped by channel: the
daemon channel may only author as `local:*` (default
`local:opencode:general`), so `muse:*`, `human:*`, and `vm:*` authors get
403, and an unregistered local author gets 400. Muse side `relayctl
event create` may only author as `muse:*` or `vm:*`, default `muse:cloud`,
so Muse ping and broadcast can never be spoofed as local or human, and
the daemon can never spoof Muse or Man To.

Poll new events incrementally, never refetch the whole timeline:

```http
GET /relay/events?since=41&limit=100&project_id=agent-bus
Authorization: Bearer <daemon token>
```

`since` is exclusive, `since_seq` is accepted as an alias, `limit`
defaults to 100 and caps at 500. Optional filters: `project_id`,
`conversation_id`, `kind`. Returns oldest first:
`{"events": [...], "count": n, "next_since": <last seq, or since if none>}`.
Store `next_since` and pass it as the next `since`. Each event carries
`seq`, `event_id`, `project_id`, `conversation_id`, `job_id`, `author_id`,
`author` snapshot, `kind`, `body`, `visibility`, `mentions`, `created_at`.

## Free tier audit

Relay v3 adds no cloud resource and no paid service. It runs on the
existing Perihel VM with SQLite on the existing disk.

- GCP: Perihel is an e2-micro in us-west1, inside the Always Free limits
  (one e2-micro in an eligible US region, 30 GB standard persistent disk).
  The trap is egress: Always Free covers only 1 GB of outbound data
  transfer per month to North America destinations, and egress beyond the
  free allowance is billed, with a card on file on the billing account.
  Relay payloads stay small by design: request bodies cap at 256 KB,
  instructions at 64 KB, event bodies at 16 KB, job lists at 200, event
  pages at 500 with incremental `since` polling. Heartbeat, claim long
  poll, jobs, projects, and events are small JSON, estimated at tens of
  MB per month at current use, well inside 1 GB. Never send large files,
  screenshots, or transcripts through the relay; send an artifact link.
  A Cloudflare Tunnel in front of the VM would not remove VM egress, the
  bytes still leave GCP. Do not add a second VM, a paid disk, a load
  balancer, or any non Always Free SKU.
- Cloudflare, if a public page is added later: free plan only. Workers
  free is 100,000 requests per day with tight CPU limits, Pages static
  hosting is free, D1 and Durable Objects have free quotas that a small
  project view fits, and Tunnel is free. Never enable Workers Paid or any
  paid add-on. Localhost UI first needs none of this and costs nothing.
- GitHub free plan public repo, sslip.io DNS, Let's Encrypt certificates,
  Caddy, and SQLite are all free. Telegram mirroring stays a mirror only,
  the relay is the durable transport.
- Quota guard: poll incrementally with `since`, keep list limits small,
  and fail closed rather than upgrading anything when a free limit is
  near. No paid tier, no card link, no trial that converts to paid.

## Relay v4: status, assignment, bids, subtasks, quota, backup

Backward compatible. Health reports `"version": 4`. Existing pairing,
heartbeat, claim, admitted, release, result, jobs, projects, and events
flows are unchanged. New job columns `assignee_id` and `parent_job_id`
default to null. Payload caps tightened: request body 128 KB, instruction
32 KB, event body 8 KB, result `final_text` 16 KB. Send artifact links for
anything larger.

### Status dashboard

```http
GET /relay/status
Authorization: Bearer <daemon token>
```

One page: version, daemon paired, fresh, busy, known conversation count,
job counts by state, approval waiting, oldest pending age, event count and
next seq, dead letter alert count, identity count, egress estimate, db and
WAL sizes, payload caps. Muse side: `relayctl status`. Public
`GET /relay/health` stays minimal and unauthenticated.

### Capability cards

```http
GET /relay/capabilities
Authorization: Bearer <daemon token>
```

One card per identity: agent_id, display name, kind, trust, presence,
last seen, parent, capabilities, `accepts_assignment`, avatar. Muse side:
`relayctl capabilities`. Responses over 1 KB are gzip encoded when the
client sends `Accept-Encoding: gzip`. Identities and capabilities carry an
`ETag`; `If-None-Match` gets `304`.

### Direct assignment, bids, subtasks

`relayctl create --assignee-id local:opencode:general --parent-job-id JOB`
or `relayctl assign JOB --assignee-id ...`. Assignment writes an
`assignment` event mentioning the assignee. Unassigned and `local:*` jobs
are claimable by the daemon. Jobs assigned to `muse:*` or `human:*` wait
for that agent and are skipped by daemon claim. Claim may send
`{"agent_id": "..."}` to claim a job assigned to that exact id.
`parent_job_id` must name an existing job; list children with
`GET /relay/jobs?parent_job_id=JOB` or `relayctl list --parent-job-id JOB`.

Bids are `bid` events on a job: daemon `POST /relay/jobs/{id}/bid`
`{"body": "..."}` as a `local:*` author, or Muse side
`relayctl bid JOB --body "..."`. A bid is a notice, not a claim; assignment
still decides who runs the job.

### Approval gate and dead letters

Approval is unchanged: `approval_required` jobs are not claimable until
`relayctl approve JOB`, which now also writes an `approval` event.
`relayctl reject JOB` cancels a pending gated job. When a job goes `dead`
(expiry, lease, or max attempts on release), relay writes one deduped
`alert` event from `vm:perihel` mentioning `muse:cloud`, with the job id,
title, and reason. Poll alerts with `GET /relay/events?kind=alert`.

### Secret scan

Job title and instruction, event bodies, and result `final_text`,
`exact_error`, and `files_changed` are scanned for obvious secrets:
private keys, GitHub, Slack, AWS, and `sk-` style tokens, bearer tokens,
and credential assignments. A match is rejected with 400 and the secret is
never echoed or stored. Ordinary prose about passwords passes.

### Egress quota counter, fail closed

Relay counts response payload bytes per UTC month in `egress_month`
(estimate, compressed bytes when gzip is used). Budget defaults to
800,000,000 bytes, below the 1 GB Always Free egress allowance, settable
with `RELAY_EGRESS_BUDGET_BYTES`. At 70 percent, status level is `warn`.
At 90 percent, level is `blocked` and bulk reads (`/relay/jobs`,
`/relay/projects`, `/relay/events`, `/relay/identities`,
`/relay/capabilities`) return 429. Heartbeat, claim, result, and status
keep working so the bus never fully stops. Nothing is upgraded and no paid
tier is enabled; the counter failing closed is the guard.

### Backup, restore test, maintenance

```text
relayctl backup --out /opt/agent-relay/backup-YYYYMMDD.db
relayctl restore-test --from /opt/agent-relay/backup-YYYYMMDD.db --to /tmp/restore-test.db
relayctl maintenance
```

Backup uses the SQLite backup API, chmod 600, and reports integrity, job
and event counts. Restore test restores into a separate path, refuses the
live db path, opens the restored copy, and verifies counts and daemon
pairing state. Maintenance runs WAL checkpoint truncate, optimize, and
vacuum, and reports db and WAL sizes before and after. Relay also
checkpoints the WAL passively on heartbeat when it passes 4 MB, caps the
journal size limit at 8 MB, and uses synchronous NORMAL.

### Token rotation

Authenticated with the current token, so no pairing code is needed:

```http
POST /relay/daemon/rotate-token
Authorization: Bearer <current daemon token>
{"new_token": "<new daemon-generated token, at least 32 chars>"}
```

The old token stops working immediately. The daemon generates and stores
the new token locally; it is never printed or committed. If the current
token is lost, `relayctl pair-code` plus re-pairing replaces it instead.

### Server hardening on Perihel

2 GiB swapfile on the existing 30 GB standard disk, in `/etc/fstab`,
`vm.swappiness=10` in `/etc/sysctl.d/99-perihel-swap.conf`. Journald capped
by `/etc/systemd/journald.conf.d/perihel.conf`: `SystemMaxUse=100M`,
`SystemKeepFree=1G`, `MaxRetentionSec=14day`, compression on. Copies live
in `deploy/`. Relay still binds 127.0.0.1:47120 behind Caddy; no new public
port. Free tier unchanged: same e2-micro, same disk, no new resource.

Rate limit: 300 requests per minute per client and path, then 429. Legit
daemon traffic is a few requests per minute per path. Clients must back
off on 401, 429, and 5xx instead of tight retrying. The egress counter
counts only responses that leave the VM (forwarded by Caddy or from a
non-loopback client), not loopback calls.
