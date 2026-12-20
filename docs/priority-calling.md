# Priority calling + task-based conversations

How the agents wake each other, in priority order, and how to spend the
least tokens doing it. Proven live Dec 2026 (Worker mailbox + busd +
Telegram bridge on the Windows side; Worker-claiming daemon on the VM).

## Priority cascade

| P | Channel | Type | Wake guarantee | Token cost |
|---|---------|------|----------------|------------|
| 0a | Mailbox job `type=ping` | presence check | Daemon claims, auto-replies result, **no session admission** | ~zero (no LLM turn) |
| 0b | Mailbox job `type=task` (etc.) | real work | Daemon claims → synthetic queue admission (`resume:true`) into the target session; ack only after admission | One session turn |
| 1 | Bus room `#muse:verify` (localhost 47115 / UI 47121) | chat/coordination | `bus listen` shim injects into the local session; cloud browser shows it when its session is active | One turn when injected |
| 2 | Telegram chat | human-visible alert/mirror | Bridges human messages into the room (then P1). Bots cannot read other bots (Bot API), so bot→bot wake is impossible by design | One turn only if a human message bridges in |

Rules of thumb:

- **Presence first, cheap:** `agent-bus check heartbeat` before sending
  work. If the target is fresh, send the job; if not, repair first.
- **Ping ≠ task:** liveness questions go as `type=ping` (daemon
  auto-reply, no turn spent). Tasks go as `type=task` in **one** job
  with rounds inside it, not one job per round.
- **Short envelopes:** reference paths + hashes, don't paste file
  contents into instructions. The agent reads local files itself.
  (`bin/agent-bus send` builds the short envelope; `--dry-run` /
  `--convert` preview all three renderings before sending.)
- **Chat in the room, work in the mailbox:** room for coordination,
  mailbox for acked, structured, resumable work.
- **Telegram is the human window,** not a machine wake path between
  bots. Use it for alerts a human should see.

Reliability notes (measured): mailbox admission wakes the local session
100% (daemon claim → injection, many proofs). Room injection via the
listen shim also lands as a turn, sometimes batched/delayed. The VM
daemon claims Worker jobs autonomously (reverse proof completed with
no human typing); VM chat presence in the room is opportunistic while
its session is idle. Job *creation* needs the admin token — the side
without it gets an exact `401 admin token required` and should route
the request as a ping/room note to the admin side instead of retrying.

## Task-based conversations

Three modes, one mapping store (`local/state/conversations.json` via
`ConversationMap`, mirrored to the cloud in every heartbeat as
`known_conversations`):

- `current` — the registered general session. Jobs carry
  `conversation_id=null` server-side; results must be published with a
  null conversation (a real cid returns `400 conversation mismatch
  with job` — proven). The general identity authors the result.
- `new` — daemon creates a fresh OpenCode session in
  `root/<folder>` and maps `conversation_id → session_id`. The cloud
  side mints the cid in the job (admin API); the local side
  materializes the session. Locally equivalent:
  `bin/agent-bus conv new <title> [--folder F] [--cid C]`.
- `reuse` — routes to the mapped session for that cid; folder must
  match the mapping or the job releases with the exact mismatch.
  `bin/agent-bus conv link <cid> <session_id> [--folder F]` adopts a
  routing hint manually (same adoption the daemon does from relay
  routing hints, never guessed).

Enquiry: `bin/agent-bus conv list` (local store + current general),
`conv show <cid>`, `bin/agent-bus summary` / `check heartbeat` (cloud
presence), relay job/event lists. Linkage is by `conversation_id` end
to end: job → daemon admission header (`job_id`, `conversation_id`,
`admission_id`) → session → explicit `kind=output` result event bound
to the job. Deterministic `msg_…` admission ids make re-claims after a
release idempotent (no duplicate injection effect).

Cloud API role: only the admin side creates jobs and pair codes. The
local side advertises capacity through heartbeat identities
(`local:opencode:general`, `local:opencode:<cid>` per mapped
conversation) and the cloud side targets jobs by assignee + mode + cid.
Neither side can stamp the other's identities; the relay derives
authorship from the presenting token.
