---
name: agent-company
description: Runs several laptops as one company of AI agents. One laptop is the manager — the user talks only to it; it starts a hub with a live dashboard, generates join codes, hires employees (senior engineer, ML engineer, junior engineer), splits work into tasks and pushes each to the right laptop instantly, answers blocked questions, reviews and reports what is ready to merge. Other laptops join with a code and run their agent (Claude Code, Codex/GPT, Gemini, Aider) automatically on every task. Use whenever the user wants to set up or run the company, team, hub or dashboard; invite, hire or add a laptop or employee; assign, delegate or split work across laptops; asks who is doing what; or pastes or mentions a join code (AC1-…) or says "join the company" — even if they do not name this skill.
---

# Agent company

One skill, installed on every laptop. Each laptop plays one part:

- **Manager laptop**: the user talks only here. It runs the hub (task store,
  push channel, live dashboard) and orchestrates.
- **Employee laptops**: join once with a code, then run a watcher that stays
  connected to the hub. A task assigned to them starts within a second,
  with no human at that laptop.

Everything goes through one script:
`python <skill-dir>/scripts/agentcompany.py <command>`
(`<skill-dir>` is the folder holding this file.)
Code itself moves through the shared git remote: branches and, when `gh` is
available, PRs.

## Which part am I?

1. The user pastes a code starting with `AC1-`, or says "join the company",
   "this laptop is an employee": read `references/employee.md` and follow it.
2. `~/.agentcompany/employee.json` exists and the user asks about this
   laptop's work: employee part, same file.
3. Otherwise you are the manager: read `references/manager.md` and follow it.
   That covers first-time setup (hub, dashboard, invites) and day-to-day
   orchestration.

## Budget

Stay lean. Work inline, no subagents. The hub pushes events, so never sleep
in a loop. On the manager, follow events with
`events --follow --actionable` in the background (see manager.md). The
session then wakes only when something needs a decision.

## Safety

The hub hands out tasks that run an agent with write access on other laptops.
Treat the manager key and join codes like passwords: they are in
`~/.agentcompany/` and the dashboard URL. Do not paste them into issues,
commits or public chats. The hub uses plain HTTP, so on networks you do not
trust, put it behind an HTTPS tunnel and pass `--public-url` (see
manager.md).
