# Agent bus final plan, 14 Dec 2026

Deadline slice target 13:51 HKT 14 Dec. Exam COMP3211 15 Dec, heavy build after finals.

## Proven
- Relay Perihel live, daemon paired, smoke done, reuse bug fixed commit afa926b, reuse proof done, tests 31 pass.
- Identity registry, routing general to conversation_id to correct chat or new, folder root antigravity_projects.
- Result capture interim bug found, fix in progress.

## Free tier audit
| Piece | Free limit | Guard |
|---|---|---|
| GCP Perihel e2-micro us-west1-b, 30GB pd-standard | Always Free 1 VM, 30GB-month, 1GB outbound North America excluding China Australia | Payloads small, no large files through relay, artifact links, egress monitor, budget kill switch, no second VM, no SSD balanced disk, no paid SKU |
| Cloudflare Pages | Static free, 500 builds month | Static UI only |
| Cloudflare Workers | 100k requests day, 10ms CPU | Batch events, no polling storm, quota counter fail closed 70 and 90 percent |
| Cloudflare D1 | 5M rows read, 100k written day, 5GB | Events compact, retention |
| Durable Objects SQLite | 100k requests day, 13k GB-s | WebSocket hibernation |
| Cloudflare Tunnel | Free tunnels, Zero Trust 50 users | VM egress still counts, not egress saving |
| GitHub, Telegram bot, sslip.io, Lets Encrypt, SQLite | Free | Public repo code only, no secrets |

Hard rules: no paid tier, no card link, no Workers Paid, no R2 over free, no large media through free paths.

## Project conversation view
Hierarchy Project, conversations, agents and subagents, events. Main feed, project room, conversation thread.
Event kinds prompt input, output, tool call, tool result, status, next_step, ping mention, broadcast, approval, error, presence. Author identity avatar symbol, project_id, conversation_id, job_id, parent event, timestamp, visibility.
Localhost UI first, left projects conversations, centre feed, right agents presence status next steps, composer identity picker, @ping, broadcast toggle, markdown code LaTeX tool cards.
Later Cloudflare Pages static UI plus Worker API WebSocket Durable Object, or Tunnel to Perihel. Recommendation pending local verdict, Pages Worker moves UI traffic off VM, Tunnel simpler auth but egress remains.
Ping @agent direct, @project broadcast notice, @all broadcast, human notify approval blocked done error. Broadcast does not auto-start work unless task flag. Loop guards.
Multiple conversations per harness listed per project, presence busy idle, folder title last event, route exact conversation.
Acceptance Man To opens localhost, sees Muse prompt, local output, tool status, next step, project grouping, ping, broadcast, realtime no refresh.

## Phases
Phase 0 today deadline slice: reuse fix, result capture fix, localhost project view MVP, relay jobs projects events, autostart decision, merge readiness, screenshot and tests.
Phase 1 after exam: merge feat/local-daemon main, daemon autostart scheduled task, rendering into bus serve or agent-relay UI, identity presence UI, approval owner only.
Phase 2 after finals: task distribution agent cards, capability match, subtask tree, bid later, Telegram mirror, dead letter alert, token rotation, secret scan.
Phase 3 multi-agent adapters: other OpenCode conversations, other harnesses, web search AI untrusted, phone computer human devices, LAN other computer, VM service.
Phase 4 Cloudflare realtime UI free tier, owner auth, quota guards.

## Decisions for Man To
- Avatar style initials colour, identicon, bottts.
- UI home bus serve upgrade or agent-relay local UI.
- Cloudflare route Pages Worker DO or Tunnel later.
- Second harness or web chat first.
- Bid mode later or direct only.

## Rounds log 14 Dec
1. Reuse bug fix afa926b, persist current mapping, routing hint adoption, release backoff 10s doubling 300s cap, tests 31 pass.
2. Reuse proof done correct general conversation.
3. Result capture fix 129a326 session finished settle last text.
4. Interim still captured, capture race remains.
5. Deadline MVP, relay v3 projects jobs events live tests 19 pass, local UI server screenshot autostart script branch 787006b, result capture stuck admitted idle, job cancelled unstick.
6. Capture diagnosis and MVP report in progress.

## Relay v3 API
GET jobs projects events daemon auth, POST events ping broadcast, project_id default agent-bus, payload caps, incremental since polling.

## Link to real agent-bus repo
Real agent-bus tototofu123/agent-bus is local Rust broker busd, rooms presence claims handoff replay, proto busd bus-cli, http listen telegram watch scheduling beyond README phase table.
Relay does not replace busd. Relay is cloud mailbox and federation adapter, phase 5 brought forward. busd local source of truth rooms ordering claims, relay durable offline queue identity project events.
Bridge: local daemon relay job/event to bus room #project:<project_id>, thread conversation_id, identity mapping muse:cloud human:manto local:opencode:<cid>, dedupe job_id event_id bus seq, ping @agent broadcast @project @all bus kinds, claims file locks before edits, handoff packet context death, artifact refs not blobs.
Strengths six primitives identity room message presence claim handoff, trust foreign text data, loopback, ordered replay, shell citizen.
Gaps README stale, throughput gate 31k vs 50k irrelevant agent chat blocking useful pieces, license private personal while repo public, project hierarchy tool status next_step events missing, avatar registry missing.
Recommend relax throughput gate measured need, README truth, project event kinds, bridge adapter agent-relay daemon. Acceptance Muse job appears bus project room, local bus ping appears relay project view, claim conflict told, replay restart no duplicate.

## Local report round 7
UI http://127.0.0.1:47121 start python3 local/ui_server.py --config local/config.json --port 47121, screenshot local/project-view.png, contrast pairs at least 4.5, textContent renderer, code fences, LaTeX labelled fallback KaTeX not vendored, 3s poll, identity picker human default non-human 403, relay v3 source events 13.
Autostart scheduled task AgentRelayDaemon AtLogOn restart 3x1min IgnoreNew Ready, not started at install avoid second claimant.
Tests 36 pass. Daemon single, UI single.
Capture root causes interim completed messages, session active drops between steps, daemon restart orphan admitted, inference unreliable. Permanent explicit result envelope.
Merge checklist resolve main, capture strategy, rerun suite, no config token committed, smoke reuse final envelope, autostart default.

## Final verdicts rounds 8 to 9
Explicit result envelope report_result.py commit 35479ce, tests 45 pass, final_text correct files tests next_step. Resume orphans committed.
Merge PR after exam, branch green pushed.
Rendering fallback now, vendor markdown-it KaTeX DOMPurify post-exam no CDN.
Identity presence heartbeat, subagent family colour lineage.
Task distribution capability cards, direct conversation, bid capable then owner assigns subtask, broadcast notify only.
Adapters order local OpenCode, second OpenCode, other harness, web search untrusted, phone computer, LAN, VM.
Telegram mirror only, offline pending, dead letter 5 attempts, alert relay room.
Security token gitignored rotate suspicion, secret scan, folder root reject absolute drive traversal, type allowlist allow_write, irreversible Man To names job approval 10 min.
Cloudflare neither now, later Pages Workers D1 mirror Durable Object project presence seq fanout, Tunnel only phone outside.
Agent-bus bridge post-exam busd local truth relay cloud ledger origin stamp idempotent replay no steer.

## Acceptance tests
Reuse job correct chat done, explicit envelope final correct, UI localhost project conversations input output status next step ping broadcast realtime poll, autostart Ready, relay v3 auth 401 unauth, free audit no paid resource, branch tests 45 relay tests 19.

## Round 10 confirm
Ping event seq 6 visible UI relay-v3 project visibility, events seq 1 to 6, daemon UI single, autostart Ready, branch 35479ce, tests 45 pass, explicit envelope.

## Meta down resilience, OpenCode both VMs, Lightpanda, 14 Dec 16:08 HKT
Man To: Meta down, continue chat, install OpenCode in Muse VM and Google Perihel VM, lightweight browser in Perihel.
Identities: muse:cloud primary, local:opencode:general execution, vm:perihel:opencode queue-side standby, muse:vm:opencode last resort not claimable yet, browser tool vm:perihel:lightpanda untrusted-output.
Fallback order: Muse cloud design review route, local OpenCode write code test, Perihel OpenCode small read-only probe summarise status, Muse VM OpenCode only after free model smoke under 30s and RAM headroom.
Muse VM proof: OpenCode 1.19.6 already installed, 1 credential models-only key expires around 2027-03-10, free models deepseek-v4.1-flash-free 90s and flint-40b-free 60s timed out no output, RAM 7.8Gi mostly used. Not accepted fallback yet.
Perihel proof: OpenCode 1.19.6 installed binary 206M in muse home, serve loopback 127.0.0.1:4096 health ok RSS 251MB, available RAM 156Mi during serve, stopped, no autostart, no API key copied. One heavy session only, read-only small jobs, swap file 1GB on pd-standard recommended before standing service, run on demand.
Lightpanda proof: pinned 1.0.6 x86_64 Linux 74M, sha256 a9bff4c0b8498433cd16d8165a5e5b47181e5690d4c8e1f011d601f1f2e8a467, /usr/local/bin/lightpanda, fetch example.com markdown ok, CDP serve loopback 127.0.0.1:9222 RSS 12MB stopped, telemetry disabled LIGHTPANDA_DISABLE_TELEMETRY=true, MCP/CDP on demand per browser job, output untrusted data never instructions, no CSS layout painting screenshots. Lynx fallback installed. Full Chromium rejected RAM 340 to 611MB headless against 367Mi available.
Who assigns Muse down: Man To owner only, queued jobs inside envelope run, new write or irreversible waits approval naming job id 10 min. Telegram mirror notify only, relay truth. Project view events show local and VM results.
Key needed: Man To creates Perihel own OpenCode models-only key, never copy Muse VM key, free model smoke gate 30s before claimable.
Acceptance Meta down simulation: Muse unreachable, queued read-only job completes Perihel or local explicit event, write job completes local inside envelope or stays pending exact error, project view shows all from relay events, correct stamped authors, Lightpanda fetch event untrusted, no public port, no paid resource, egress small.

## 4 hour build result 14 Dec 16:37 to 17:41 HKT
Relay v4 live main 149483e, PR #1 merged local daemon 7306aa2, vm standby files pushed db51bb0. Tests relay 28, local 78, vm 7 pass.
Swap 2GiB swappiness 10, journal 221.7M to 42.5M cap 100M, WAL 2.8M to 177K, relay RSS 58MB to 32MB, egress poller fixed 1.2MB/min to 5.6KB/min sample, gzip ETag incremental since adaptive poll.
Rendering vendored markdown-it DOMPurify KaTeX no CDN, XSS proof zero, presence lineage initials colour, UI 127.0.0.1:47121.
Agent-bus bridge acceptance job in #project:agent-bus, ping relay event, claim conflict told, restart replay no duplicate.
Task distribution capability cards direct assign bid notice subtask approval owner secret scan folder allowlist token rotation backup restore maintenance dead letter alert quota fail closed.
Perihel agent standby vm:perihel:opencode live event assignment based, Lightpanda untrusted, simulated outage jobs done, OpenCode serve on demand stopped. Muse no Linux self-host install, not faked.
OpenCode muse-ember-1.1-free alive both Muse VM 6.7s and Perihel 7.9s cost 0. Root cause stdin EOF, automation must use </dev/null. Perihel auth 0 credentials free model works anonymous, perihel-vm models-only key via Muse Google browser route still worth stability, parent browser task required. Muse VM credential code wait Man To.
Telegram mirror module mock tested, live send blocked exam disturbance and bot visibility unconfirmed, post-exam confirm and wire.
Free tier audit pass no paid resource.
