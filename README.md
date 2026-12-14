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
