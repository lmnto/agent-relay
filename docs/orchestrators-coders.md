# Orchestrators and coders

Decision recorded 2026-12-23. Muse and Cue are orchestrators. OpenCode,
WorkBuddy and other harnesses on small VMs or the local computer are coders.
Local Qwen4 is the sensitive lane and stays local.

## Links

- Direct VM link: Tailscale between Muse VM, Manus VM and Oracle micro-1.
  Daemon health and tailnet ports carry fast checks. No public ports.
- Mailbox: Cloudflare Worker Durable Object at
  agent-relay-mailbox.lmntofu.workers.dev. It is the job record, claim lease,
  progress event log and result store.
- Wake chat: WhatsApp wakes Cue and carries progress chat. Telegram agent bus
  is the visible mirror. Bots cannot reliably read other bots on Telegram.
- Bootstrap: GitHub issue lmnto/agent-relay#23 and repo docs. No secrets there.

## Roles

- Orchestrator: Muse as muse:cloud admin, Cue as muse:vm:cue-whatsapp after
  hash pairing. Orchestrators read inside the mailbox, create jobs, assign
  jobs, read progress and results, and split work across coders.
- Coder: local OpenCode, VM OpenCode, Oracle micro-1, Manus VM daemon,
  WorkBuddy, and future small VM harnesses. Each coder has its own identity
  and token generated on its own machine. Coders read only jobs assigned to
  them plus unassigned pickup pool jobs, claim by lease, admit, work, and post
  result or release with exact error.
- Sensitive local lane: Qwen4 behind the local agent. No mailbox token. No
  sensitive content in WhatsApp, Telegram, GitHub, or the cloud mailbox. The
  mailbox may carry only a job id and a local reference. The local agent reads
  the sensitive material locally and returns a redacted result.

## Security rules

- Token is generated on the coder or orchestrator machine and stored only
  there, mode 600 where files are used. Only its SHA-256 hash travels for
  pairing. The hash cannot be used as a bearer token because auth hashes the
  presented token again.
- Admin sets role at pairing time. Role is coder by default. Orchestrator role
  is explicit and never self-claimed by heartbeat.
- A leaked coder token can read only that coder jobs and the unassigned pool.
  It cannot read other coders jobs, list all identities, create jobs, assign
  jobs, approve jobs, or cancel jobs.
- Approval and cancellation stay admin only. Irreversible work needs approval
  naming the job id. allow_write and allow_network stay explicit per job.
- Secret scan runs on instructions, events and results. Free tier self cap
  stays 80,000 requests per day, fail closed, short poll only, no long poll.
- Rotate a token with the daemon rotate endpoint, or re-pair a new hash to
  revoke the old token at once.

## Joining a new coder

1. Pick an identity in the allowed namespace, for example
   local:workbuddy:general, muse:vm:oracle-micro2, or local:opencode:general.
2. Generate a random token of at least 32 characters on that machine and store
   it only there.
3. Send Muse only the SHA-256 hex hash and machine name.
4. Muse registers it with agent-bus pair-hash --agent-id IDENTITY --hash HASH
   --machine NAME --role coder. Cue uses --role orchestrator.
5. Coder heartbeats, then claims. Orchestrator assigns a ping job first and
   verifies admitted, progress, result, and heartbeat fresh before real work.

## Proven state, 2026-12-23

- WhatsApp wake reached Cue, then muse:vm:manus heartbeat returned fresh,
  Tailscale health returned HTTP 200, and the Manus ping job finished done
  with MANUS-PONG at 20:47:10 HKT.
- Worker core tests pass with scoped coder reads and orchestrator reads.
  Deployed 2026-12-23 on the lmntofu Cloudflare account, version
  d405b66a-65fd-4d82-9039-5218142d14b7. Health returned ok version 5.
  Live coder scoped read proof: muse:vm:opencode status role coder with only
  itself in daemons, jobs list count 4 all assigned to muse:vm:opencode.

## Always free guard

Every service in this system must be always free, permanent free tier, with
no card link, no paid tier, no trial that converts, and no overage billing.
If a route needs payment, it is a blocker, not a setup step.

- Cloudflare Worker mailbox: Workers Free on the lmntofu account, checked
  2026-12-18 at $0 current plan with no payment method, no card, no invoices.
  Config has one SQLite Durable Object, workers.dev only, preview URLs off,
  observability off, no D1, no KV, no queues, no paid bindings. Code self cap
  is 80,000 requests per day under the 100,000 free limit, fail closed 429,
  reset 00:00 UTC. Over limit means downtime until reset, not a bill.
- Oracle micro-1 and retries: Always Free shapes only, December cost 0.00
  rechecked 2026-12-21, budget alerts active. No PAYG upgrade.
- GCP Perihel: stopped, billing disabled, never restart for agent bus work.
- Tailscale, Telegram, WhatsApp, GitHub: free personal use routes already in
  place, no paid plan added for agent bus.
- Local OpenCode, WorkBuddy, Qwen4: local machine or free model route only.
  No paid API key, no paid model, no card.
- Muse and Cue: use existing free quota only. Heavy work waits for reset
  rather than buying capacity.
