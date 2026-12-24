# AGENTS.md

Instructions for any coding agent (Codex, Cursor, Gemini CLI, Aider, Claude
Code, and others) working with this repository.

This repo contains **agent-company**: a skill that runs several laptops as one
company of AI agents. The skill lives in `.claude/skills/agent-company/`. It is
plain Markdown plus Python standard-library scripts, so any agent that can
read files and run shell commands can use it.

## When the user asks to run or join the company

If the user wants to start the company, open the dashboard, hire or invite
employees, assign work to other laptops, or join with a code that starts with
`AC2-`, read `.claude/skills/agent-company/SKILL.md` and follow it. It sends
you to `references/manager.md` or `references/employee.md`.

Run the script as:

```bash
python .claude/skills/agent-company/scripts/agentcompany.py <command>
```

Long-running commands (`hub`, `work`, `events --follow`) must keep running.
Start them in a background process or a separate terminal.

## When the user asks to change this repo

- Read `docs/ARCHITECTURE.md` first. It explains the protocol, the threat model
  and why things are the way they are.
- The scripts must stay Python 3.9+ standard library only. Cross-platform:
  Windows, macOS, Linux.
- Run `python tests/run.py` before you commit (under a minute). A change to the
  protocol needs a test that loses, repeats or delays the new message.
- The dashboard (`assets/dashboard.html`) is one self-contained file with no
  CDN, so it works on an offline LAN.
- Keep the protocol in step across `scripts/agentcompany.py`, `scripts/ac/`,
  `docs/ARCHITECTURE.md`, `references/*.md` and `prompts/*.md`.
- Never commit anything from `~/.agentcompany/`: it holds the manager key and
  employee tokens.
