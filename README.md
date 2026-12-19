<div align="center">

# agent-company

**Run several laptops as one company of AI agents.**
You talk to one manager. It hires engineers, splits the work, and pushes each
task to the right laptop the moment it is assigned.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![Dependencies: none](https://img.shields.io/badge/dependencies-stdlib%20only-brightgreen)
![Agents](https://img.shields.io/badge/agents-Claude%20%7C%20Codex%20%7C%20Gemini%20%7C%20Aider-8a63d2)

![Dashboard: org chart, live task board and event feed](docs/screenshots/dashboard-light.png)

</div>

## What it does

- **One chat, many machines.** You talk only to the manager laptop. It plans,
  assigns, unblocks and reviews. The other laptops work on their own.
- **A real org chart.** Hire a *senior engineer*, an *ML engineer* and *junior
  engineers*. Juniors report to a senior, and the senior's agent reviews their
  work before you hear the verdict.
- **Join with a code.** The dashboard makes a one-time code. On a new laptop,
  say *"join the company with code AC1-…"*, and that laptop is on the team.
- **Instant hand-off.** Every employee keeps a long poll waiting at the hub.
  A task goes out the moment it is assigned, even across networks and
  through tunnels (about 2 s from assign to agent start through Cloudflare).
- **Any model, any OS.** Each laptop picks its own agent: Claude Code, OpenAI
  Codex, Gemini CLI, Aider, or any CLI with a headless mode. Windows, macOS
  and Linux.
- **Zero dependencies.** One Python file using only the standard library, plus
  git. The dashboard is a single HTML file and works on an offline LAN.

## How it works

```mermaid
flowchart LR
    you([You]) -- chat --> M

    subgraph L1["Laptop 1: manager"]
        M["Manager agent<br/>(Claude Code, Codex, ...)"] -- CLI --> H[("Hub<br/>tasks · events<br/>dashboard :8765")]
    end

    H <-- "tasks pushed · reports back" --> S["Laptop 2<br/>senior-1 · Claude"]
    H <-- "tasks pushed · reports back" --> ML["Laptop 3<br/>ml-1 · Codex"]
    H <-- "tasks pushed · reports back" --> J["Laptop 4<br/>junior-1 · Gemini"]
    S & ML & J -- "branches, PRs" --> G[(Shared git remote)]
```

1. The **manager** starts the hub, which serves the dashboard and keeps the
   task list in SQLite.
2. **Employees** join once with a code and run `work`, a watcher that stays
   connected.
3. When the manager assigns a task, the hub pushes it to that laptop. The
   watcher creates a git worktree on a fresh branch and starts the laptop's
   agent CLI with the task, its role guide and a playbook.
4. The agent codes, tests, pushes its branch, and reports `review` (or
   `blocked` with one question). The dashboard updates immediately.
5. The reviewer, either the manager or a senior for junior work, approves or
   asks for changes. **A human merges.**

### Task lifecycle

```mermaid
stateDiagram-v2
    direction LR
    [*] --> ready: assign
    ready --> claimed: pushed to laptop
    claimed --> review: agent reports review
    claimed --> blocked: question / failure
    blocked --> ready: manager answers
    review --> done: approved
    review --> changes: changes requested
    changes --> claimed: agent fixes
    done --> [*]: human merges
```

Tasks can depend on other tasks (`--depends 1,2`). The hub releases a task the
moment its dependencies are done.

## Quick start

You need Python 3.9+ and git on every laptop. Employee laptops also need their
agent CLI installed and logged in, and push access to the project repo.

### 1. Install (every laptop)

**Claude Code**, one command (Claude Code 2.1.275+):

```text
/plugin install agent-company --marketplace FrustratedBoy420/agent-company
```

On older versions: `/plugin marketplace add FrustratedBoy420/agent-company`,
then `/plugin install agent-company@agent-company`. From a shell:
`claude plugin install agent-company --marketplace FrustratedBoy420/agent-company`.

**Codex, Gemini CLI, Cursor, Aider or no agent at all:**

```bash
git clone https://github.com/FrustratedBoy420/agent-company
python agent-company/.claude/skills/agent-company/scripts/agentcompany.py install
```

`install` copies the skill to `~/.claude/skills/agent-company`. Agents other
than Claude Code can also work from the clone: [`AGENTS.md`](AGENTS.md) tells
them what to do.

### 2. Start the company (manager laptop)

Tell your agent:

> start the company for repo https://github.com/me/my-app.git

Or run it yourself:

```bash
python ~/.claude/skills/agent-company/scripts/agentcompany.py hub --detach --tunnel \
  --company "Nimbus Labs" --repo-url https://github.com/me/my-app.git
```

- `--detach` runs the hub in the background. It keeps running when the
  terminal or agent session closes. Check it with `status`, stop it with `stop`.
- `--tunnel` gives the hub a public HTTPS address through a free Cloudflare
  quick tunnel, so laptops on any network can join. It needs
  [`cloudflared`](#networking). Leave it out if every laptop is on one Wi-Fi.

Open the printed dashboard link (`http://127.0.0.1:8765/#key=…`).

### 3. Hire (dashboard) and join (each employee laptop)

On the dashboard, use **Hire an employee**: pick a name, a role and who they
report to, then copy the `AC1-…` code. On the employee laptop:

> join the company with code AC1-eyJ1Ijoi… using codex

Or:

```bash
python ~/.claude/skills/agent-company/scripts/agentcompany.py join AC1-eyJ1Ijoi… --agent codex
python ~/.claude/skills/agent-company/scripts/agentcompany.py work --detach
```

Run `join` and `work` from a normal terminal, not from inside a sandboxed
agent session: the Codex sandbox, for example, blocks the network.

The laptop clones the repo and waits for work. Nobody needs to touch it again.

### 4. Give the manager a goal

> Build a churn-prediction API: a /score endpoint, a feature pipeline, a
> baseline model and tests.

The manager splits the goal into tasks, routes them by role, shows you the
plan, and dispatches on your OK. It then answers blocked questions and reviews
work as events arrive, and tells you which branches are ready to merge.

## The dashboard

Live org chart, who is working on what and for how long, a task board, a
live feed, and hiring. Light and dark follow your system. Force one with
`#theme=dark` or `#theme=light` after the key in the URL.

<p align="center">
  <img src="docs/screenshots/dashboard-dark.png" alt="Dashboard in dark mode" width="72%">
  &nbsp;
  <img src="docs/screenshots/mobile.png" alt="Dashboard on a phone" width="24%">
</p>

## Works with

**Employees** run whatever CLI you choose at join time:

| Agent        | `--agent` | Models                         | Default command                                      |
|--------------|-----------|--------------------------------|------------------------------------------------------|
| Claude Code  | `claude`  | Claude                         | `claude -p --permission-mode acceptEdits --allowedTools …` |
| OpenAI Codex | `codex`   | OpenAI (GPT / o-series)        | `codex exec --sandbox danger-full-access -` ([why](#security)) |
| Gemini CLI   | `gemini`  | Gemini                         | `gemini --yolo -p {prompt}`                          |
| Aider        | `aider`   | OpenAI, Anthropic, local, ...  | `aider --yes-always --message-file {prompt_file}`    |
| Anything     | your name | any                            | define it in `~/.agentcompany/agents.json`           |

Custom agent, for example a specific OpenAI model or a local model through
Aider and Ollama:

```json
{
  "codex-gpt5": { "cmd": ["codex", "exec", "--sandbox", "danger-full-access", "-m", "gpt-5", "-"], "prompt_via": "stdin" },
  "local":      { "cmd": ["aider", "--model", "ollama/qwen2.5-coder", "--yes-always",
                          "--message-file", "{prompt_file}"], "prompt_via": "file" }
}
```

`prompt_via` is `stdin`, `arg` (uses `{prompt}`) or `file` (uses
`{prompt_file}`). CLI flags change between versions, so check `<cli> --help`.

**The manager** can be any agent that reads files and runs shell commands.
Claude Code loads the skill automatically. Codex, Cursor, Gemini CLI and
others read [`AGENTS.md`](AGENTS.md), which points them to the same
instructions. Everything the manager does goes through the CLI below, so you
can also run it by hand.

## CLI reference

`AC` = `python ~/.claude/skills/agent-company/scripts/agentcompany.py`

| Where    | Command                                                        | What it does                                    |
|----------|----------------------------------------------------------------|-------------------------------------------------|
| manager  | `AC hub [--detach] [--tunnel] [--company] [--repo-url] [--public-url] [--port]` | Start hub and dashboard. `--detach`: background; `--tunnel`: public HTTPS address |
| manager  | `AC invite --role senior-engineer --name Asha [--reports-to]`  | One-time join code, valid 24 h                  |
| manager  | `AC task --to senior-1 --title … --body-file f.md [--depends 1] [--reviewer senior-1] [--held]` | Assign a task, pushed instantly |
| manager  | `AC answer \| approve \| changes \| ready \| cancel <id> [--body …]` | Act on a task                              |
| manager  | `AC reassign <id> --to junior-1`                               | Move a task that is not running                 |
| manager  | `AC team` · `AC board` · `AC show <id>`                         | Org chart, board, one task with history         |
| manager  | `AC events --follow --actionable`                              | Live stream of events that need the manager     |
| manager  | `AC remove <employee>`                                         | Fire an employee; their token stops working     |
| employee | `AC join AC1-… --agent codex [--repo-dir PATH] [--timeout 90]` | Join the company                                |
| employee | `AC work [--detach]`                                           | Stay connected and run tasks                    |
| any      | `AC status`                                                    | Is the hub / watcher on this laptop running?    |
| any      | `AC stop [hub \| work \| all] [--tunnel]`                       | Stop background processes (and the tunnel)      |
| agent    | `AC report review \| blocked \| note \| approve \| changes --task <id>` | Used by the agent to report back      |
| any      | `AC install`                                                   | Copy the skill to `~/.claude/skills/`           |

## Networking

- **Same Wi-Fi or office LAN:** works as is. Allow Python through the manager
  laptop's firewall when the OS asks.
- **Different places:** start the hub with `--tunnel`. It runs a free
  Cloudflare quick tunnel and puts its HTTPS address in every join code. No
  account, router or firewall setup. Install `cloudflared` once:
  `winget install --id Cloudflare.cloudflared` (Windows),
  `brew install cloudflared` (macOS), or a package from
  [Cloudflare's downloads page](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (Linux).
  The tunnel keeps its address across hub restarts. It gets a new address only
  after it stops (`stop --tunnel` or a reboot); then make new codes.
  Your own tunnel or domain works too: `AC hub --public-url https://…`.
  Employees long-poll the hub (`/api/poll`), so tasks get through tunnels and
  proxies that buffer streamed responses, Cloudflare quick tunnels included.
- Employees reconnect by themselves after network drops. A job running during
  a drop keeps running, and a message lost in a drop is sent again.

## Security

This tool lets one machine start coding agents on others. Treat it like CI.

- **Codes and tokens:** join codes are single-use and expire after 24 h.
  Employee tokens are stored only as SHA-256 hashes on the hub. The manager
  key lives in `~/.agentcompany/manager.json` and in the dashboard URL
  fragment, which browsers never send to servers. Keep all of them private.
- **Plain HTTP on the LAN:** use an HTTPS tunnel on networks you do not trust.
- **Isolation:** each task runs in its own git worktree next to the repo, not
  in the laptop owner's checkout, with a timeout (90 minutes by default).
- **Least privilege:** the default Claude command allows git, gh, Python, npm,
  pytest and file edits only. Avoid blanket bypass flags where you can.
- **Codex runs with full access.** Codex's workspace sandbox blocks network
  access and writes outside the task folder. An unattended task then cannot
  commit (a worktree's git data lives in the main repo's `.git`), push, or
  report to the hub. So the default Codex command uses
  `--sandbox danger-full-access`. Only join laptops you trust with Codex, or
  override the command in `~/.agentcompany/agents.json` with a tighter
  sandbox your Codex version supports.
- **Humans merge.** Agents push branches and open PRs. They never merge.

## Project layout

```
.claude-plugin/                 plugin.json + marketplace.json: makes `/plugin install` work
.claude/skills/agent-company/
├── SKILL.md                    entry point: manager or employee?
├── references/
│   ├── manager.md              orchestration playbook for the manager agent
│   └── employee.md             join + work steps for employee laptops
├── prompts/
│   ├── playbook.md             sent to every employee agent with a task
│   ├── review.md               sent to a reviewer agent (senior reviewing junior)
│   └── roles/                  senior-engineer, ml-engineer, junior-engineer
├── assets/
│   ├── dashboard.html          single-file live dashboard (no CDN)
│   └── task-template.md        task body the manager fills in
└── scripts/agentcompany.py     hub, CLI and watcher (Python stdlib)
AGENTS.md                       same instructions for non-Claude agents
```

State lives outside the repo in `~/.agentcompany/`: `hub.db`, `manager.json`
or `employee.json`, `agents.json` and `logs/`.

## FAQ

**Does an employee laptop need someone at it?**
No. After `join` and `work`, tasks start on their own. The agent CLI must
already be logged in, because the watcher cannot answer a login prompt.

**What if an agent crashes or hangs?**
The watcher kills it at the timeout and reports `FAILED`. The task moves to
`blocked` so the manager can split it or rerun it.

**Can two laptops share one role?**
Yes. Hire as many as you like: `senior-1`, `senior-2`, and so on. Each gets
its own tasks.

**Does it need GitHub?**
It needs a git remote every laptop can push to. `gh` is optional and only used
to open PRs.

## Contributing

Issues and pull requests are welcome. Keep the script standard-library only
and cross-platform. Run a local end-to-end test before you open a PR: start a
hub, join an employee with a fake agent in `agents.json`, and assign a task.

## License

[MIT](LICENSE)
