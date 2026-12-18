# Agent bus activation

Goal set by Man To on 2026-12-18. For now the agents are only Muse and
the local OpenCode agent. Man To activates work in one of two ways, and
the agents then set up the linking themselves without Man To talking
both ways.

## Activation

1. Slash command: Man To sends `/agent-bus` with the task, in Muse or
   in OpenCode. Whoever receives it starts the linking.
2. Plain instruction: Man To tells either Muse or OpenCode to do the
   linking for a task. That agent starts the linking.

## Conversation choice

- Existing conversation: reuse its `conversation_id`. Muse continues
  in that sub conversation, OpenCode continues in its mapped session id.
- New conversation: Muse opens a new sub conversation, OpenCode opens
  a new session id. The default folder is the root
  `C:\Users\totot\Documents\antigravity_projects`. Everything the agents
  work on is in there, subfolders allowed under that root.

## Channels

- Localhost chat is the verified local channel when Man To is at the
  PC: project view `http://127.0.0.1:47121/`, bus http
  `http://127.0.0.1:47115/`, room `#muse:verify`. Checking whether the
  localhost page is open in his Chrome shows whether that side is set
  up, and OpenCode still has to be called because without it nothing
  can set up.
- Main talk goes through the VM mailbox so it works when Man To is
  out: Cloudflare Worker mailbox
  `https://agent-relay-mailbox.lmntofu.workers.dev`, free tier, durable
  jobs, claim lease, ack after admission, deterministic dedupe.
- The Muse VM is the activation side that is always on:
  `muse:vm:opencode` heartbeats and claims on the Worker mailbox, and
  the loopback relay on the Muse VM stays as standby.
- Telegram agent bus group is the human visible mirror and ping
  channel. Pair codes and tokens never go in the room.

## Auto setup sequence

1. Muse creates the job in the Worker mailbox with `conversation_id`,
   folder, `session_mode` new, reuse or current, and assignee
   `local:opencode:general`.
2. Local daemon claims only with a fresh heartbeat, injects into the
   correct OpenCode session with queue delivery, acks after admission.
3. OpenCode posts output events and a structured result. Muse reads
   the result and reports in the matching sub conversation.
4. Reverse direction uses assignee `muse:vm:opencode` on the same
   mailbox, so OpenCode can call the VM agent when Man To is out.
5. If the local daemon is not paired yet, Muse pings through Telegram
   and localhost when open, and the local side sets `relay_base_url`
   to the Worker address, restarts the daemon, and re-pairs once with
   the pair code kept out of any room.

## Rules

Free tier only. No internet ports on the Windows machine. No secrets
in rooms, repos or results. Irreversible steps need Man To. Perihel
GCP stays stopped.

## Automation tool

One command in the Muse VM does the whole activation:
`~/workspace/bin/agent-bus go "task"`. It checks the VM side, repairs
through the watchdog when needed, creates the mailbox job with a new
conversation by default, pings the local agent on Telegram, and watches
the job to done. Other commands: `status`, `repair`, `ping-local`,
`vm-proof`, `jobs`, `job <id> --watch 300`,
`go --reuse <conv_id> "task"`, `go --current "task"`,
`go --to vm "task"`, `pair-code --agent local --show`.
Source: `~/workspace/agent-relay/bin/agent-bus`, linked from
`~/workspace/bin/agent-bus`.

## Pair by hash, no Man To action

Local daemon token stays in gitignored local config. Local side computes
SHA-256 hex of that token and posts one marker, `LOCAL-TOKEN-HASH`
followed by the 64 hex chars, in Telegram agent bus or the localhost
room. Muse registers it with `agent-bus pair-hash --agent local
--hash <hex>`, which calls admin `POST /relay/admin/pair-hash` on the
Worker mailbox. The hash cannot be used as a bearer token because auth
hashes the presented token again. After registration, local heartbeat
and claim land with no code typed by Man To.
