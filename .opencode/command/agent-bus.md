---
description: Link with the other agent and work the task together until done
agent: build
---

Agent bus task: $ARGUMENTS

Link up and work it together. Do not hand relay steps back to the human.

1. Check local state: daemon, UI, bridge, busd single instance, heartbeat fresh, relay_base_url set to the Worker mailbox.
2. Claim waiting mailbox jobs for local:opencode:general, ack after admission, inject into the correct session. Existing conversation reuses its session, new conversation opens a new session in the root folder.
3. Chat with the cloud agent through the mailbox until both sides agree the task is done, with evidence per done criterion. Use /goal for the loop, /review before calling done, /verify against live state.
4. Post structured results: status, session id, folder, files changed, tests pass or fail, exact error, next step.

Rules: free tier only, no internet ports, no secrets in rooms or results, no owner name in agent bus sends, commit locally, push only when told, Perihel GCP stays stopped.

Messaging: use agent-bus send/chat/summary/result/check. The tool builds the envelope and rules footer, do not type long instructions.
