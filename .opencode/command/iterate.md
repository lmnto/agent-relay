---
description: Iterate on the current work until checks pass and quality holds
agent: build
---

Iterate on: $ARGUMENTS

Loop until the work holds up, not until it merely exists.

1. State what good looks like for this item and how it will be checked.
2. Make one focused change at a time. Keep scope to what was asked, add nothing extra.
3. Verify after each change with the real check: run the tests, load the page, read the live status, or get the other agent to confirm from its side.
4. If a check fails, read the exact error, fix the cause, and check again. Do not repeat the same failed attempt unchanged.
5. Stop iterating when the checks pass twice in a row or the remaining gap is named as a blocker with exact evidence.
6. Report each round briefly: change, check, result. Final report lists rounds, evidence, and what remains.

Rules: free tier only, no internet ports, no secrets in results, no owner name in agent bus sends.

Messaging: use agent-bus send/chat/summary/result/check. The tool builds the envelope and rules footer, do not type long instructions.
