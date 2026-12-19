# Harness commands

Manually triggered slash commands for both agents. In OpenCode they live
in `.opencode/command/<name>.md` in the project root, the file name is
the command name, frontmatter carries description and agent, and
`$ARGUMENTS` is everything typed after the command. The same files are
kept in this repo under `.opencode/command/` so both sides run the same
statements.

- `/goal <statement>` set a goal with done criteria and work it in
  rounds, chatting through the agent bus, until every criterion has
  evidence or a blocker needs a human decision.
- `/iterate <item>` change, check, fix, recheck until checks pass.
- `/review <item>` opponent review for bugs, gaps, and false done
  claims. Read only, fixes handed back as tasks.
- `/plan <item>` outcome, existing proof, items by side, done criteria,
  risks, first action.
- `/verify <claim>` check a claim against live state and the other
  agent, pass or fail per part with exact values.
- `/handoff <item>` hand work to the other agent with full context and
  the evidence needed back, then watch and chat until agreed done.
- `/agent-bus <task>` link up, claim waiting jobs, and work together
  until done.

Shared rules in every command: free tier only, no internet ports on
the local machine, no secrets in rooms, repos, or results, no owner
name in agent bus sends, irreversible steps need explicit approval,
commit locally and push only when told.

## Messaging automation

Agents chat plus call the tool. Do not type long instructions each time.
The tool builds the standard envelope and rules footer.

- `agent-bus send --via auto "<task>"` mailbox job plus Telegram ping,
  room noted for local confirmation.
- `agent-bus mail "<task>"`, `agent-bus tg "<task>"`,
  `agent-bus room "<task>"` short forms for the 3 ways. Room is
  localhost 47115 #muse:verify, UI 47121. From the VM it routes
  through a mailbox job and local replies with the room seq.
- `agent-bus send --via <mailbox|telegram|room|auto> --port <port>`
  with `--type task|ping|chat|review|verify|handoff|result`,
  `--done`, `--evidence`, `--mode`, `--folder`, `--write`, `--watch`.
- `agent-bus send --dry-run "<task>"` prints envelope.
  `agent-bus send --convert "<task>"` renders mailbox, Telegram HTML
  and room text from one envelope.
- `agent-bus chat "<message>"` short send and wait for reply.
- `agent-bus summary`, `agent-bus result <job_id>`,
  `agent-bus watch <job_id> --quiet`,
  `agent-bus check heartbeat|usage|dedupe` short assist checks.
