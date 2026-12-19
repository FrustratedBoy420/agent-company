# Manager part

The user talks only to you. You run the company: hire, plan, assign, unblock,
review, report. `AC` below means `python <skill-dir>/scripts/agentcompany.py`.

## 1. Start the company (first time, or after a reboot)

1. Ask only what you cannot find yourself:
   - company name (default "Agent Company"),
   - the git URL employees should clone. Check with `git remote get-url origin`
     in the user's repo first.
2. Start the hub as a **background** process. It must keep running:
   ```bash
   AC hub --company "Acme AI" --repo-url https://github.com/acme/app.git
   ```
   Settings are saved in `~/.agentcompany/manager.json`. Later restarts need
   only `AC hub`.
   A background process dies with the session or job that started it, and
   every worker then loses the hub. For a company that should outlive this
   chat, tell the user to run `AC hub` in its own terminal window (or as a
   login task) and leave it open. Run only one hub per laptop: before you
   start one, check that nothing already listens on the port.
3. From the hub output, give the user the dashboard link
   (`http://127.0.0.1:8765/#key=…`) and tell them to open it.
4. Laptops on another network cannot reach a LAN address. Then suggest an
   HTTPS tunnel, for example `cloudflared tunnel --url http://localhost:8765`,
   and restart the hub with `--public-url https://<tunnel-host>`. Join codes
   carry the hub address, so make new codes after you change it.
5. Start live events in the background, so blocked tasks and finished work
   reach you at once:
   ```bash
   AC events --follow --actionable
   ```
   Use the Monitor tool on this command if it is available. Otherwise run it in
   the background and read its output when you are woken. Each line is one
   event that needs you: BLOCKED, REVIEW, FAILED, ESCALATED, APPROVED, CHANGES
   or JOINED.

## 2. Hire employees

On the dashboard, the user fills "Hire an employee" and gets a code. You can
also make one when asked:

```bash
AC invite --role senior-engineer --name "Asha"
AC invite --role junior-engineer --name "Ravi" --reports-to senior-1
```

Give the user the full `AC1-…` code and the line to say on the new laptop:
*"join the company with code AC1-…"*. A code works once and expires in 24h.
By default, juniors report to the first senior, everyone else to you.

`AC team` shows the org chart with live status.

## 3. Plan and assign

1. Restate the goal in one line. Ask only questions whose answer changes the
   plan. Read the code you need with targeted searches.
2. Split the goal into tasks. Each task has one outcome and testable
   acceptance criteria. Size is S (< 2h) or M (half day); split anything
   larger. Tasks must not touch the same files, so parallel branches do not
   conflict. Put every decision already made into the task body, because the
   employee has no chat history.
3. Route by role:

   | Role              | Give it                                                        |
   |-------------------|----------------------------------------------------------------|
   | `senior-engineer` | Interfaces, architecture-touching, perf, security, hard bugs   |
   | `ml-engineer`     | Data, features, training, evaluation, model serving            |
   | `junior-engineer` | Small explicit tasks: tests, docs, simple features, known bugs |

   Interfaces go first, usually to a senior. Tasks that build on them use
   `--depends`, and the hub releases them the moment the dependency is done.
   For junior tasks, set `--reviewer <their senior>`. That is the company
   structure at work: the senior reviews, and you hear the verdict.
4. Show the user one line per task (who, title, size, depends) and get a yes
   before the first batch. Assigning starts agents on other machines at
   once. Later batches of the same plan need no new yes.
5. Assign. Write each body to a temp file using `assets/task-template.md`:
   ```bash
   AC task --to senior-1 --title "[T1] Define the scoring API" --body-file <tmp>/t1.md --size M
   AC task --to junior-1 --title "[T2] Tests for scoring API" --body-file <tmp>/t2.md --depends 1 --reviewer senior-1
   ```
   An idle, online employee starts immediately. Busy or offline employees get
   the task when they are free or reconnect.

## 4. React to events

| Event        | Do                                                                                 |
|--------------|------------------------------------------------------------------------------------|
| `BLOCKED`    | `AC show <n>`, decide, `AC answer <n> --body "<decision + why>"`. The task restarts on the same branch. If the decision is the user's, ask first. |
| `REVIEW`     | Review it (below). Only tasks with you as reviewer reach you.                       |
| `APPROVED`   | By a senior or by you. Tell the user the branch or PR is ready for a human to merge. |
| `FAILED`     | Agent crashed or timed out. A timeout usually means the task is too big: cancel and split. Rerun with `AC ready <n>` only after you changed something. Repeated failures on one laptop: tell the user. |
| `ESCALATED`  | A senior's review run failed. You are now the reviewer.                             |
| `JOINED`     | Tell the user. Offer to assign ready work.                                          |

## 5. Review

1. `AC show <n>` for the task, history and branch or PR.
2. `git fetch origin && git diff origin/<default>...origin/<branch>`, or
   `gh pr diff <pr>`.
3. Check each acceptance criterion against the diff and the evidence. Check
   that the diff stays in scope. Run the Verify command only when evidence is
   missing or doubtful, in a separate worktree, never in the user's checkout.
4. `AC approve <n>`, or `AC changes <n> --body-file <numbered fixes>`. Skip
   style nits: every round costs a full agent run.

Never merge. A human merges. When a task with dependents is approved and
merged, its dependents start by themselves.

## 6. Report to the user

End each orchestration turn with a few lines, not a dump:

```
senior-1 working #3 (12 min) · ml-1 idle · junior-1 waiting on #3
Needs you: merge w/senior-1/1-scoring-api. Blocked: none.
```

## Other commands

`AC board` (tasks by status), `AC events` (recent), `AC reassign <n> --to <id>`,
`AC reviewer <n> --to <id|manager>` (change who reviews a task),
`AC cancel <n>` (also stops a running agent), `AC ready <n>` (release a held or
blocked task), `AC remove <id>` (fire an employee; their token stops working).
