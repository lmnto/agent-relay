# Operations runbook (local side)

## Start everything (after reboot / process death)

    powershell -ExecutionPolicy Bypass -File local\start-stack.ps1

Idempotent: starts busd (loopback 47113), relay daemon, project view
(http://127.0.0.1:47121/), bus relay bridge, bus http page (47115), and
the #muse:verify listener stream if their token files exist. Logs over
5MB under `~/.agent-relay` / `~/.agent-bus` are truncated at start.
The daemon alone also has an AtLogOn scheduled task (`AgentRelayDaemon`,
restart 3x1min); UI/bridge/busd/listener are started by start-stack.ps1.

## Verify

    powershell -ExecutionPolicy Bypass -File local\check.ps1
    curl http://127.0.0.1:47121/api/ping-local   # liveness, no relay call
    curl http://127.0.0.1:47121/api/state        # source/health/tasks/todos

## Logs

`~/.agent-relay/{daemon,ui,bridge}.{log,err.log}`, `~/.agent-bus/listen.*.log`.
Nothing rotates them automatically; start-stack truncates >5MB.

## Switch relay mailbox (e.g. to Cloudflare Worker)

1. Set `relay_base_url` in gitignored `local/config.json` (or env
   `RELAY_BASE_URL`), restart daemon (`local/start-stack.ps1` after
   stopping the old daemon, or the `AgentRelayDaemon` task).
2. Pairing: type the one-time code into `config.json` `pairing_code`
   (Man To only, never in chat), start daemon once — it pairs, then clear
   the code. Token lives in `~/.agent-relay/token.txt`, never in git.
3. Verify: heartbeat identity appears in relay `/relay/identities` and
   the project view sidebar; claim a test job end-to-end.

## Known states / blockers

- Perihel GCP VM terminated (HK$0.01 egress). Relay now on Muse VM
  (loopback 47120, unreachable from local PC) migrating to a Cloudflare
  Worker mailbox (adapter ready, PR10). Until the Worker URL + pairing
  code land, daemon retries with exponential backoff; bus room is the
  live channel.
- Telegram mirror: module + flag-gated emit wiring done, live send off
  until bot group visibility is confirmed post-exam.
- Muse quota reset: Fri 13:00 HKT — todo item seeded in project view.
- Relay root tests on Windows: temp-SQLite teardown `WinError 32`
  errors are pre-existing; Linux CI is the proof.

## Windows per-user logon join package (design specification)

This is a package design only; it has not been installed or registered in
Task Scheduler. The single logon action is `agent-bus join`, run once for
the signed-in user by a Task Scheduler task triggered **At log on**. Register
it with that user's SID, `Interactive` logon, and `RunLevel Limited`; set
multiple-instance behavior to `IgnoreNew`. The action must not request
administrator rights, create a second startup entry, or install applications.

`agent-bus join` must be safe to rerun. It checks for an already-running
package-owned daemon before starting one, then verifies the daemon through its
configured loopback health endpoint. It checks the configured OpenCode service
through its explicit loopback URL and starts it only when its executable and
arguments are already configured and no matching process is running. It must
not guess a port, kill or replace an unrelated process, expose a public bind,
or change credentials. WorkBuddy is a presence/status check only (`codebuddy`
on `PATH`); do not submit prompts or run `codebuddy -c -p`. Missing or unhealthy
components produce `BLOCKED: <exact component and observed reason>`; print
`GREEN` only when all configured checks pass.

Use one per-user singleton lock and verify process owner, executable path, and
command line before treating an existing process as package-owned. Re-running
the join performs checks and starts only a configured component that is
confirmed absent; it does not restart or stop anything. Rollback removes only
the named per-user scheduled task and package-owned startup metadata. It may
stop a process only after re-verifying the recorded PID, owner, executable,
and command line; it must preserve shared state and credentials. No firewall,
VPN/Tailscale, permission, or application-install changes are part of this
package.

Local owner actions before packaging: confirm the Windows executable/config
paths; provide the exact OpenCode loopback URL and existing start command;
confirm whether WorkBuddy is already installed and its expected CLI name; then
create or remove the single per-user scheduled task. The package does not
access the desktop or perform those owner choices automatically.
