---
description: Verify a claim against live state and evidence
agent: build
---

Verify: $ARGUMENTS

1. State the claim exactly as made.
2. Check it against live state, not memory: run the status, read the job result, load the page, run the test.
3. Where both agents are involved, get confirmation from the other side through the agent bus and quote its evidence.
4. Report pass or fail per part, with exact values, ids, and timestamps. Name anything that could not be checked and why.
5. If the claim fails, state the smallest fix and who does it.

Never mark verified from a queued job, a plan, or a previous check.

Messaging: use agent-bus send/chat/summary/result/check. The tool builds the envelope and rules footer, do not type long instructions.
