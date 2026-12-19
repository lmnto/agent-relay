---
description: Set a goal and work it until it is really done, with evidence
agent: build
---

Goal statement: $ARGUMENTS

Work this goal until it is really done. Do not stop at a plan, a draft, or a first pass.

1. Restate the goal in one sentence and write the done criteria as a checklist. Each item needs evidence that can be checked, such as a test result, a live status, a file, a commit, or a reply from the other agent.
2. Check the current state first. Read the relevant files, status, and recent results before changing anything. Do not redo work that is already proven done.
3. Do the work in rounds. Each round: pick the smallest unfinished item, do it, verify it, record the evidence, then move to the next item.
4. When the other agent is needed, use the agent bus. Send a mailbox job with the exact task, the done criteria, and the evidence needed back. Chat back and forth until both sides agree the item is done or a real blocker is named with exact error text.
5. Review your own work before calling it done. Run /review logic on the change, fix what it finds, then verify again.
6. Stop only when every done criterion has evidence, or when a blocker needs a human decision. Name that decision in one sentence. Never claim done from intention, a queued job, or an admitted job alone.
7. Final report: goal, checklist with evidence per item, files changed, tests run with pass or fail, exact blockers, next step.

Rules: free tier only, no internet ports on the local machine, no secrets in rooms, repos, or results, no owner name in agent bus sends, irreversible steps need explicit approval, commit locally and push only when told.

Messaging: use agent-bus send/chat/summary/result/check. The tool builds the envelope and rules footer, do not type long instructions.
