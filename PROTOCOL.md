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

Job envelope fields: `job_id`, `conversation_id`, `folder`, `create_folder`,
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
