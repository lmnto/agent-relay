---
description: Hand work to the other agent with full context and evidence needed
agent: build
---

Handoff: $ARGUMENTS

Write the handoff so the other agent can finish without asking back.

Include:
1. Goal in one sentence and done criteria checklist.
2. Current state with evidence: job ids, status values, files, commits, exact errors.
3. Exact task for the other side, scope limits, and what not to touch.
4. Evidence needed back: structured result with status, session id, files changed, tests pass or fail, exact error, next step.
5. Rules: free tier only, no internet ports, no secrets, no owner name in agent bus sends, commit locally, push only when told.

Send it through the agent bus mailbox, ping the mirror channel, then watch for the result and chat back until both sides agree it is done or a blocker is named.

Messaging: use agent-bus send/chat/summary/result/check. The tool builds the envelope and rules footer, do not type long instructions.
