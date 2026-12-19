---
description: Review work for bugs, gaps, and false done claims
agent: plan
subtask: true
---

Review: $ARGUMENTS

Review like an opponent, not a fan. Read the actual files, diff, and live state before judging.

Check for:
1. Bugs and broken paths, including error cases and empty or stale state.
2. False done claims. A queued, admitted, or started job is not done. A screenshot, test, or status must match the claim.
3. Scope creep, extra features nobody asked for, and AI feel in output or UI.
4. Security and cost: secrets in rooms or repos, open ports, paid resources, quota burn from polling loops.
5. Missing evidence: untested code, unverified live state, results only one side has seen.

Report findings ranked by severity, each with file or evidence, exact problem, and smallest fix. If nothing is wrong, say so and name what you checked. Do not edit files in review mode, hand fixes back as tasks.

Messaging: use agent-bus send/chat/summary/result/check. The tool builds the envelope and rules footer, do not type long instructions.
