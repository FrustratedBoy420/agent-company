# agent-company skill

Run several laptops as one company of AI agents. You talk to one laptop, the
manager. It hires employees (senior engineer, ML engineer, junior engineer),
splits your request into tasks and pushes each task to the right laptop
instantly. A live dashboard shows who is doing what.

```
                 you ── chat ──▶ MANAGER laptop (Claude Code + skill)
                                   hub: tasks · push channel · dashboard :8765
                    ┌──────────────────┼──────────────────┐
          live push │                  │                  │
           senior-1 (claude)      ml-1 (codex)      junior-1 (gemini)
           joined with code       joined with code  joined with code
                    └──── branches / PRs on the shared git remote ────┘
```

- **No delay:** each employee keeps one open connection to the hub. The hub
  pushes a task the moment it is assigned: 0.3 ms inside the hub in tests,
  plus network time. The agent CLI then takes a few seconds to start.
- **Join codes:** the dashboard's "Hire an employee" makes a one-time code
  (24h). On the new laptop, say *"join the company with code AC1-…"*.
- **Company structure:** juniors report to a senior. Give a junior's task
  `--reviewer senior-1` and the senior's agent reviews it before you hear the
  verdict.
- **Any model:** each laptop picks its agent at join: `claude`, `codex`,
  `gemini`, `aider`, or a custom command.
- **Standard library only:** Python 3.9+ and git. `gh` is optional, for PRs.

## Install (all 4 laptops)

```bash
python .claude/skills/agent-company/scripts/agentcompany.py install   # copies to ~/.claude/skills/agent-company
```
Restart Claude Code afterward. Or keep it project-scoped in a repo's
`.claude/skills/`.

## Manager laptop

Tell Claude: *"start the company for repo https://github.com/me/app.git"*.
It starts the hub, gives you the dashboard link, and follows live events.
Hire from the dashboard, then say what you want built.

## Employee laptops

Install and log in to the agent CLI (for example `claude`), make sure git can
push to the repo, then tell Claude: *"join the company with code AC1-…"*.
It joins, clones the repo and starts the watcher. After that, nobody needs to
touch that laptop.

## Networks

The same Wi-Fi or office LAN works out of the box. Allow port 8765 through
the manager laptop's firewall when Windows asks. For laptops in different
places, run an HTTPS tunnel on the manager, for example
`cloudflared tunnel --url http://localhost:8765`, start the hub with
`--public-url https://<tunnel-host>`, and generate fresh codes.

## Security

Anyone holding a valid code or token can push tasks to, or receive tasks
from, your laptops. Codes are single-use and expire. Employee tokens are
stored hashed on the hub. The manager key lives in `~/.agentcompany/` and in
the dashboard URL fragment. Keep both private. Each task runs in its own git
worktree with a timeout (90 min by default). Nobody merges except a human.

## License

MIT. See [LICENSE](LICENSE). Contributions welcome: open an issue or a pull request.
