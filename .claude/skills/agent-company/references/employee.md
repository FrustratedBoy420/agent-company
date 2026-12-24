# Employee part

This laptop works for the company. After setup, it needs no human: the
worker receives tasks from the hub and runs this laptop's agent on each one.
`AC` below means `python <skill-dir>/scripts/agentcompany.py`.

## Join (once)

1. The user gives a code starting with `AC2-`. Ask which agent this laptop
   should run, unless the user said so: `claude` (default), `codex`, `gemini`
   or `aider`. Check that its CLI is installed (`<cli> --version`) and logged
   in. The worker cannot answer a login prompt.
2. Check `git --version`. Check git push access to the company repo if the
   user knows it. Without push access every task fails at hand-in.
   Tasks that add or change files in `.github/workflows/` also need the
   `workflow` scope on the GitHub login: `gh auth refresh -s workflow`.
3. Join:
   ```bash
   AC join AC2-xxxx --agent claude
   ```
   The hub sends the repo URL, and the script clones it to
   `~/agentcompany/<repo>`. If the user already has a clone, add
   `--repo-dir <path>`.
4. Tell the user the employee id and role the hub gave this laptop.

Errors: "invalid, used or expired" means the user must ask the manager for a
new code. "cannot reach the hub" means the manager laptop is off, or on
another network without a tunnel; the code is still good. "comes from an
agent-company 1.x hub" means the manager must update the skill. If a laptop
with an old skill says the code "must start with AC1-", update the skill there.

## Work

Start the worker in the background. `--detach` keeps it running after this
session ends:

```bash
AC work --detach
```

If a worker already runs on this laptop, the command says so; never start a
second one. It reconnects by itself, also when the hub gets a new address: it
tries every address it knows, asks the local network, and looks in the
company's git remote. Run `join` and
`work` from a normal shell: a sandboxed agent session (for example Codex's
default sandbox) cannot reach the hub. Tell the user:
- this laptop now takes tasks the moment the manager assigns them,
- each task runs in its own worktree next to the repo, so the user's own
  checkout stays untouched,
- logs and prompts are in `~/.agentcompany/logs/`,
- `AC status` shows whether the worker runs; `AC stop work` stops it. A task
  cut off this way starts again at the next `AC work`,
- after a reboot nothing starts by itself unless they want `AC autostart on`.
  Offer it, and run it only if they agree.

## Questions the user may ask here

- "What am I working on?": `AC status`, then the newest file in
  `~/.agentcompany/logs/`. The manager's dashboard shows the same, live.
- "It is offline / stuck": `AC doctor`. It checks every way to the hub, the
  key, git push access and the agent CLI. Reports that wait for the hub are
  safe in `~/.agentcompany/worker.db`; never delete that file.
- "The hub does not accept this key": the manager runs `AC invite --for <id>`.
  Stop the worker, then join with that code. Id, tasks and reports stay.
- "Change agent": edit `agent` in `~/.agentcompany/employee.json` and restart
  the worker.
- Custom agent command: add it to `~/.agentcompany/agents.json` in the form
  `{"name": {"cmd": [...], "prompt_via": "stdin" | "arg" | "file"}}`, using
  the `{prompt}` or `{prompt_file}` placeholders.

Do not run tasks by hand in this session. The worker and the hub keep the
status right; manual work bypasses both.
