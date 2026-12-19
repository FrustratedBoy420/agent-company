# Employee part

This laptop works for the company. After setup, it needs no human: the
watcher receives tasks from the hub and runs this laptop's agent on each one.
`AC` below means `python <skill-dir>/scripts/agentcompany.py`.

## Join (once)

1. The user gives a code starting with `AC1-`. Ask which agent this laptop
   should run, unless the user said so: `claude` (default), `codex`, `gemini`
   or `aider`. Check that its CLI is installed (`<cli> --version`) and logged
   in. The watcher cannot answer a login prompt.
2. Check `git --version`. Check git push access to the company repo if the
   user knows it. Without push access every task fails at hand-in.
   Tasks that add or change files in `.github/workflows/` also need the
   `workflow` scope on the GitHub login: `gh auth refresh -s workflow`.
3. Join:
   ```bash
   AC join AC1-xxxx --agent claude
   ```
   The hub sends the repo URL, and the script clones it to
   `~/agentcompany/<repo>`. If the user already has a clone, add
   `--repo-dir <path>`.
4. Tell the user the employee id and role the hub gave this laptop.

Errors: "invalid, used or expired" means the user must ask the manager for a
new code. "cannot reach hub" means the manager laptop is off or on another
network; the manager can set up a tunnel.

## Work

Start the watcher as a **background** process. It must keep running:

```bash
AC work
```

It reconnects by itself if the network drops. Tell the user:
- this laptop now takes tasks the moment the manager assigns them,
- each task runs in its own worktree next to the repo, so the user's own
  checkout stays untouched,
- logs and prompts are in `~/.agentcompany/logs/`,
- stop with Ctrl+C or by stopping the background task. A task cut off this
  way is reported as failed when the watcher reconnects.

## Questions the user may ask here

- "What am I working on?": read the newest file in `~/.agentcompany/logs/`.
  The manager's dashboard shows the same, live.
- "Change agent": edit `agent` in `~/.agentcompany/employee.json` and restart
  the watcher.
- Custom agent command: add it to `~/.agentcompany/agents.json` in the form
  `{"name": {"cmd": [...], "prompt_via": "stdin" | "arg" | "file"}}`, using
  the `{prompt}` or `{prompt_file}` placeholders.

Do not run tasks by hand in this session. The watcher and the hub keep the
status right; manual work bypasses both.
