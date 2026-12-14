# Perihel agent, read-only standby

Not Muse. Muse is Meta-hosted and reached through web, mobile, Mac and
Chrome extension surfaces; there is no Linux self-host install to put on
Perihel, and copying the Muse VM runtime or credentials would be fake.
This is the closest honest standby: OpenCode plus Lightpanda on Perihel,
behind the relay, completing only its own read-only assigned jobs.

## Relay v4 contract

Server v4 (main 149483e) has one paired local daemon token for
`/relay/daemon/*`. There are no `/relay/agent/*` endpoints. An earlier
standby build that polled those endpoints got 401s and burned CPU and
journal; it was stopped. This agent never calls them and never uses the
local daemon token.

Standby is event and assignment based on the VM itself:

- Polls the relay SQLite DB incrementally, last event seq kept in
  `~/.local/state/perihel-agent/state.json`. Zero egress, no HTTP claim.
  Poll interval 30 seconds, errors back off exponentially 10, 20, 40
  seconds and so on, capped at 300 seconds.
- Registers identity `vm:perihel:opencode` (Perihel agent, presence
  idle or busy, capability card visible in `GET /relay/capabilities`)
  and `vm:perihel:lightpanda` (untrusted-output) in the identity
  registry on first poll. Register before assigning a job, assignment
  to an unknown identity is rejected by the relay.
- Answers `ping` events mentioning `vm:perihel:opencode` with a status
  event. Events are written through the relay module on the VM, the
  same local channel `relayctl` uses, author stamped by this code.
- Completes only jobs with `assignee_id=vm:perihel:opencode`, which the
  local daemon claim skips (non-local assignees are skipped). Local and
  unassigned jobs are never touched. Write jobs are refused and
  released with an exact error, at most once an hour per job.
- Assign a standby job:
  `relayctl create --assignee-id vm:perihel:opencode --title "..." --instruction "..."`
  Job type stays within the v4 allowlist, for example `local_check`
  or `question`. There is no standby job type in v4.

An own-token HTTP claim channel would need a server change agreed with
the relay slice. It is not in v4, so it is not used.

## Execution

Deterministic read-only probes chosen by keyword in the instruction,
never shell from instruction text: `fetch <url>` Lightpanda markdown
(untrusted-output event under `vm:perihel:lightpanda`), `opencode`
serve on loopback health-checked then stopped, guarded by at least
320MiB MemAvailable, `snapshot` headings of
`agent-bus-final-plan-summary.md`, and status (RAM, versions, relay
health on loopback) always. Result is the explicit envelope with
author `vm:perihel:opencode`, plus an output event for the project view.

## Model key blocker

OpenCode model work needs Perihel's own models-only key. Checked
14 Dec 2026: `~/.local/share/opencode/auth.json` absent, `opencode auth
list` shows 0 credentials, config holds only the schema line. There is
no logged-in route to reuse without a browser, and no key is copied
from the Muse VM. Man To creates the key on Perihel, then a free model
smoke gate of 30 seconds must pass before any model job is claimable.
Until then the agent completes deterministic probes and reports the
blocker in every result envelope.

## Run

```text
python3 perihel_agent.py status
python3 perihel_agent.py once
python3 perihel_agent.py fetch https://example.com
systemctl status perihel-agent
```

Systemd unit caps the loop at 128M. OpenCode and Lightpanda run on
demand only and stop after the job. No public port is opened.

## Snapshot

`agent-bus-final-plan-summary.md` is the only memory snapshot on the
VM: the agent-bus final plan summary, no private memory dump.
