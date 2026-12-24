# agent-relay

Durable job queue between Muse (cloud) and the local OpenCode agent on Man To's PC.

Not an email mailbox. A small relay API on the Perihel VM (GCP e2-micro always
free). Muse creates jobs with `relayctl` over SSH on the VM, so no Muse token
leaves the VM. The local daemon dials out over HTTPS, long-polls for jobs,
injects them into the correct OpenCode chat, and posts results back. The local
machine opens no inbound port.

Live endpoint: `https://136-118-85-54.sslip.io/relay/health`
(Caddy reverse proxy to relay on VM loopback 127.0.0.1:47120.)

## Routing in one line

General chat -> identifier (`conversation_id`) -> correct chat, or open a new
chat. See PROTOCOL.md for the full contract the local daemon implements.

Local root folder: `C:\Users\totot\Documents\antigravity_projects`.
Job `folder` is always relative under that root. Absolute paths and `..`
traversal are rejected by relay and must be rejected again by the daemon.

## Files

- `relay.py` server plus `relayctl` CLI, Python stdlib only, SQLite
- `tests/test_relay.py` unittest suite
- `deploy/agent-relay.service` systemd unit
- `PROTOCOL.md` API contract for the local daemon

## Run tests

```text
python3 -m unittest discover -s tests -v
```

## Muse side, on the VM

```text
relayctl create --title "..." --instruction "..." --folder doing-projects/agent-bus --session-mode new
relayctl create --title "..." --instruction "..." --folder doing-projects/agent-bus --session-mode reuse --conversation-id conv_xxx
relayctl list
relayctl get JOB_ID
relayctl pair-code
relayctl daemon-status
relayctl approve JOB_ID
relayctl cancel JOB_ID
```

`--conversation-id` omitted with `--session-mode new`: relay generates one and
returns it in the job. Muse reports it back so later jobs can reuse the chat.

## Free tier

GCP e2-micro always free VM already running Perihel, SQLite file on existing
disk, Caddy already running, GitHub free plan public repo. No new cloud
resources, no paid services, no firewall changes.

## Relay v4 commands

```text
relayctl status
relayctl capabilities
relayctl create --title "..." --instruction "..." --assignee-id local:opencode:general --parent-job-id JOB_ID
relayctl assign JOB_ID --assignee-id muse:cloud
relayctl bid JOB_ID --body "can take this"
relayctl reject JOB_ID
relayctl backup --out /opt/agent-relay/backup-YYYYMMDD.db
relayctl restore-test --from /opt/agent-relay/backup-YYYYMMDD.db --to /tmp/restore-test.db
relayctl maintenance
```

Status is the one page dashboard: daemon, jobs by state, dead letters,
egress estimate against the 800 MB budget (warn at 70 percent, bulk reads
blocked at 90 percent), db and WAL sizes. See PROTOCOL.md, Relay v4.

## Egress and free tier

- Egress and free tier rules: docs/egress-and-free-tier.md
- Muse VM OpenCode daemon: vm/muse_vm_agent.py
- Egress: alert thresholds 10..90,95,100 fire once per basis per month; status warn at 70, bulk reads blocked at 90, nonessential POST events/bids blocked (fail closed) at 95.

## Local conversation UI and CLI

The canonical UI is the Node server; it serves the shared `local/ui_page.html`
page. On the machine that owns the local configuration, create a private
`local/config.json` from `local/config.example.json`, then run:

```text
node local/ui_server.js --port 47121 --config local/config.json
```

The optional Python fallback serves the same page and preserves its existing
health, todo, capability-card, and agent-card routes:

```text
python3 local/ui_server.py --port 47121 --config local/config.json
```

Both servers bind to `127.0.0.1` only and reject non-loopback Host headers and
cross-origin requests. Do not publish, tunnel, or bind this UI/API to a LAN,
public interface, or Tailscale address. A second machine should coordinate
through the existing authenticated Relay/Agent Bus boundary rather than call
another machine's local UI API. Runtime config and state belong on their owner
machine and must not be committed.

Loopback host/origin checks are not local-process authentication: any local
process that can reach the port can read the API and invoke its send route. Use
the UI only on a machine/account where local processes are trusted. The UI's
recipient (`to`) and `scope` are metadata on the local Bus message, not proof
of transport-level recipient delivery. A local Bus receipt does not guarantee
recipient delivery or a Cue wake.

The Node page polls at 15 seconds or slower when visible (60 seconds when
hidden). Its server coalesces state reads and caches state/identities for 15
seconds; event requests use bounded incremental cursors (`limit<=50`) and do
not depend on ETag/304 or 410 cursor-reset responses missing from current
upstream Worker v5. Bus history uses `--since`/`--limit 100` and a capped local
cache. A 429 triggers `Retry-After` or 30-second backoff, without immediate
retry. This is a per-process safeguard, not a global Worker budget controller.

The first CLI surface reads status/conversations, searches and shows local
state, and can create a local conversation record. It never sends messages or
runs arbitrary commands:

```text
node local/relay-ui-cli.js status --json
node local/relay-ui-cli.js conversations --json
node local/relay-ui-cli.js search "conversation ID, title, or message words" --json
node local/relay-ui-cli.js show --conversation CONVERSATION_ID --json
node local/relay-ui-cli.js new --title "Local task" --json
```

`AGENT_RELAY_UI_URL` or `--base-url` may select a different loopback port;
non-loopback hosts are rejected. The UI composer has a separate, explicit send
path: a local Bus command acceptance is not proof of recipient delivery or a
Cue wake. See `local/LOCAL-UI-PLAN.md` for the API contract and rollout
constraints.

The checks below use local fixtures and isolated mocks. They do not establish
that a production Worker deployment, live Bus, recipient delivery, Cue wake, or
production rollout has been verified.

Focused checks for this UI iteration:

```text
python3 -m unittest discover -s local -p 'test_*.py' -v
node --test local/test_ui_server.js
```

The optional `local/test_ui_browser.py` Chromium suite is safe to discover when
Playwright is absent; install Playwright and local Chromium to run that browser
regression test.
