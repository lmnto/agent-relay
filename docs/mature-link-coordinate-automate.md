# Mature link, coordinate, automate

## One simple step
Run one command, or tap one shortcut, on each machine once at login:
`agent-bus join`
It starts daemon, checks tailnet, mailbox, consumer, harness ports, prints green or exact blocker. No relay by owner after join.

## Link steps
1. Muse VM: relay loopback, mailbox admin, tailnet consumer client, Oracle notice.
2. Cue sandbox: daemon tailnet 47130, mailbox poller, queue consumer 2s, delegation handler.
3. Local Windows: daemon, OpenCode service, WorkBuddy CLI, broker typed actions, startup task.
4. Oracle micro-1: watcher, digest, notice, no local credentials.
5. Manus daemon: coder identity, mailbox claim, result reply.

## Coordinate steps
1. Owner sends task to Muse.
2. Muse POST tailnet delegation to Cue under 30s, mailbox job record.
3. Cue consumer replies ROUND1 fetch analyse, ROUND2 queue local, ROUND3 queue Manus or local.
4. Local daemon claims, sends prompt to OpenCode or WorkBuddy harness, waits result.
5. Local daemon posts result mailbox, Cue consumer replies event, Muse reports owner.
6. Offline machine queues safely, claims on wake, exact blocker reply, no silent wait.

## Harness control
- OpenCode: GET /api/session, POST /api/session/{sessionID}/prompt JSON text, GET message history, experimental wait, SSE event, Basic Auth username opencode, loopback or tailnet only.
- WorkBuddy: codebuddy -c -p prompt json fallback, resume session id, never permission skip default.
- Other harnesses: typed adapter interface status, list sessions, prompt, wait, result, cancel. Add adapter, same daemon, same mailbox, same reply event.
- Safety: typed actions, project allowlist, expiry, dedupe, single flight, redacted bounded output, no arbitrary shell, no credential payment account destructive action.

## Mature gate
- Fresh heartbeat each machine, health under 1s tailnet, delegation replies under 30s, prompt delivered proof, result correlated, restart recovery, offline queue claim proof, one join command proof.
