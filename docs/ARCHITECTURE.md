# Architecture

How agent-company 2 works, why it is built this way, and what it does not do.
Read this before you change the protocol. Users need only the
[README](../README.md).

## 1. Requirements

**What it does.** A manager laptop hands tasks to employee laptops. Each one
runs a coding agent for up to 90 minutes and reports back. Code moves through a
git remote that every laptop can already reach.

**What makes it hard.** These are laptops, not servers:

| Fact of life | Consequence for the design |
|---|---|
| Lids close, batteries die, updates reboot | Any process can vanish at any moment, on either side |
| Networks change, tunnels get new names | No address is permanent, the hub's included |
| A run costs real money and up to 90 minutes | Finished work must never be lost or done twice |
| A task runs an agent with write access | Nobody else may create, change or read one |
| Nobody sits at an employee laptop | Recovery must need no human there |

**Scale.** One manager, up to about 20 laptops, a few hundred tasks. A message
is a few KB. Latency matters to people (a task should start within a second or
two); throughput does not.

**Constraints.** Python 3.9+ standard library only, one command to install,
Windows, macOS and Linux, no server and no account. That rules out TLS
certificates (the standard library cannot create them), message brokers and
WebSocket libraries.

## 2. Overview

```mermaid
flowchart LR
    subgraph M["Manager laptop"]
        CLI["CLI / dashboard<br/>(this laptop only)"] --> HUB["Hub<br/>state machine"]
        HUB --- DB[("hub.db<br/>tasks, runs, events")]
        KEEP["Keeper<br/>addresses, tunnel"] --> HUB
    end
    subgraph E["Employee laptop"]
        W["Worker"] --- J[("worker.db<br/>journal, outbox")]
        W -->|starts, watches| A["Agent CLI"]
        A -->|report| J
    end
    W <-->|"POST /v2/sync, sealed<br/>LAN, VPN or tunnel"| HUB
    A -->|branches, PRs| G[("git remote")]
    KEEP -.->|sealed address| G
    G -.->|when all known addresses fail| W
```

| File | Job |
|---|---|
| `scripts/agentcompany.py` | Command line. No logic that another part needs |
| `scripts/ac/hub.py` | Task store, state machine, HTTP server, `Keeper` |
| `scripts/ac/worker.py` | Journal and outbox, link to the hub, agent processes, worktrees |
| `scripts/ac/net.py` | Finding the hub: racing addresses, broadcast, git, tunnel |
| `scripts/ac/wire.py` | Keys, sealed messages, join codes |
| `scripts/ac/ops.py` | `doctor`, `autostart` |
| `scripts/ac/base.py` | Private files, process identity, detached processes |

## 3. The main idea: compare facts, do not send commands

Version 1 sent commands: "here is a job", "the job is done". Each one could get
lost, and every loss needed its own repair code. In one real case the hub was
down for 12 minutes while an agent finished. The report was refused and the
finished task showed as failed.

Version 2 has one request, `sync`. The laptop says which runs it holds, the hub
says which run it should hold, and both act on the difference. It does not
matter what got lost before, or why. The next sync repairs it. (Kubernetes
controllers work this way; the term is *level-triggered reconciliation*.)

### Tasks and runs

- A **task** is what the manager wants.
- A **run** is one attempt at a task, or at its review, by one laptop.

Run ids only grow, so they work as *fencing tokens*. A report from an old run (the
task was reassigned while the laptop was in a tunnel) is recognised, stored as
a `LATE` event, and cannot overwrite newer work. Two unique indexes in the
database enforce the central rule: at most one active run per task and one per
laptop.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> offered: hub picks a task
    offered --> running: laptop confirms it holds the run
    running --> ended: agent is gone
    offered --> ended: reassigned or cancelled
    running --> ended: reassigned or cancelled
```

A task goes `ready → claimed → review → done`, with `blocked`, `changes`,
`held` and `cancelled` on the side. The verdict (`review`, `blocked`, …) and
the end of a run are two facts: an agent often reports and then works on for a
minute.

### One sync

```mermaid
sequenceDiagram
    participant W as Worker
    participant H as Hub
    W->>H: have [], reports [], wait 25 s
    Note over H: nothing to do, so it holds the request
    Note over H: the manager assigns task 7
    H-->>W: want run 1734…, task, history
    Note over W: writes the run to disk
    W->>H: have [1734…]
    Note over H: now the run counts as running
    Note over W: agent works, reports `review` into the outbox
    W->>H: have [1734…], reports [review]
    H--xW: reply gets lost
    W->>H: the same report again, same id
    H-->>W: the same result (from its receipts)
    Note over W: only now is the report forgotten
```

The request carries `session, n, instance, have, hubs, reports, wait, via`. The
reply carries any of `want, stop, results, hubs, notice, session, again`.

**Reports arrive once in effect.** The agent's `report` command only writes to
the outbox in `worker.db`, in the same transaction that marks the run. The
worker repeats every report until the hub confirms it. The hub stores a receipt
per report id in the same transaction as the change it made, so a repeated
report gets the old answer and changes nothing.

**Tasks start at once.** An idle worker always has one request waiting at the
hub (a *long poll*, 25 s). It works through every proxy. Cloudflare quick
tunnels buffer streamed responses, which rules out server-sent events for this
path. The dashboard uses them on the manager's own laptop and polls from
anywhere else.

**Agents outlive their worker.** An agent writes to its own log file and reads
its prompt from a file, so it needs no pipe to the worker. A restarted worker
finds the run in its journal, checks the process (pid *and* start time, because
pids get reused) and watches it again.

## 4. When something breaks

| What breaks | What happens |
|---|---|
| Request or reply lost | Next sync repeats it. Receipts stop double effects |
| Hub down while an agent finishes | Report waits in the outbox and is delivered after the restart |
| Hub killed hard (power cut) | SQLite in WAL mode with `synchronous=full`: whatever it confirmed is on disk |
| Worker crashes, agent lives | The next worker adopts the agent |
| Laptop reboots mid-task | `RETRY`: the same task starts again on the same branch, twice at most, then `FAILED` |
| Laptop offline for 10 minutes with a task | `LOST` tells the manager. The laptop keeps the task and may still finish |
| Task reassigned while its laptop is offline | The old run is fenced off: `LATE` if it reports, `stop` when it connects |
| Hub gets a new address | Section 5 |
| Two laptops use one employee's key | A busy one is protected (`standby`); an idle one is replaced and stops |
| Manager laptop sleeps | Same as "hub down". On waking, nobody is counted as late |
| Agent hangs | Killed at the timeout. Time asleep does not count |
| A second hub is started from a copied folder | It finds the first one and refuses to start |
| Hub restored from an old backup | Run ids come from the clock, so they still grow |

## 5. Finding the hub

A worker never depends on one address. When the current one fails, it tries, in
this order:

1. **Every address it knows, at once.** The first good answer wins. The hub
   sends its current list (each LAN address, Tailscale, tunnel) with a sync
   whenever it changes.
2. **A broadcast on the local network** ("where is company X?", UDP on the
   hub's port).
3. **The git remote.** The hub leaves its addresses in the hidden ref
   `refs/agent-company/<company id>`. A normal clone does not fetch it, no
   branch list shows it and no CI run starts from it. It is written only when an address
   changes, and only if the hub has a tunnel or a public address.

Step 3 is what makes free quick tunnels usable. Their name changes with every
reboot, and every laptop can already reach the git remote, because the work
goes through it. A worker asks there at once, then after 10, 20, 40 s and so on,
at most every 2 minutes. A worker on a tunnel looks for a direct way every 10 minutes.

None of these steps is trusted. Whoever answers must hold the laptop's key, or
the worker does nothing and remembers to avoid that address.

The `Keeper` thread on the hub watches the laptop's addresses, restarts a dead
tunnel, and publishes changes.

## 6. Security

### What is protected

A task makes another laptop run an agent with write access. So the asset is the
right to create a task, and the trust boundaries are the LAN, the tunnel
operator, the git remote and a removed employee.

| Threat | Answer |
|---|---|
| Somebody on the Wi-Fi poses as the hub | Every message is sealed with a key only the hub and that laptop have |
| Poses as an employee | Same key. Each laptop has its own |
| Changes a message | HMAC-SHA256 over message type, context, nonce and content |
| Reads tasks or code reviews | Encrypted, also for the tunnel operator |
| Records a message and sends it again | The hub issues the session, and each message number counts once |
| Replays an old reply | A reply is bound to the exact request it answers |
| Steals the join code's secret from the wire | It never crosses the wire. It only seals the two join messages |
| Uses a leaked code later | One use, 24 h, spent for good after the first connection |
| Uses a leaked manager key | It works on the manager laptop only, unless `--remote-dashboard` is on |
| A web page attacks `localhost` | `Host` check against DNS rebinding, bearer key, strict CSP |
| Hides a request in the body of another one | A request that is not read to its end closes the connection |
| Guesses keys | Random keys of 128 bits and more; 30 failures a minute per client, then `429` |
| Floods the hub | Size limits, socket timeouts, a cap on connections. A determined flood still wins |
| A removed employee | Their key dies at once |

### How messages are sealed

```
keys       HKDF-SHA256 (RFC 5869), separate per direction and per use
encrypt    XOR with SHAKE-256(key || nonce), a fresh random 128-bit nonce per message
integrity  HMAC-SHA256(type, context, nonce, ciphertext), checked before anything else
```

This is encrypt-then-MAC from primitives in `hashlib`. The standard library has
no AES and cannot issue certificates, and a dependency would break the
one-command install. If that constraint ever goes, replace it with TLS or
libsodium.

### What is not protected

- **No forward secrecy.** Whoever has a recorded join *and* its code can read
  what followed. Send codes over a private channel.
- **A remote dashboard is not sealed.** With `--remote-dashboard` the browser
  sends the manager key itself: readable on plain HTTP, and for the tunnel
  operator. Off by default.
- **Employees trust the manager** completely. That is the product.
- **Agents read each other's words.** A review by one agent becomes part of
  another one's prompt. Keep the agents' permissions small, and let humans
  merge.
- **The company id is public** (it is in `/v2/ping` and in the ref name). A
  removed employee could answer a broadcast with a wrong address. The worker
  would notice and move on.
- **The git remote sees** that a sealed address exists and when it changes.
  `--no-rendezvous` turns it off.
- **Local users with your rights** can read `~/.agentcompany/`.

## 7. Decisions and their price

| Decision | Instead of | Price |
|---|---|---|
| State comparison over one endpoint | One endpoint per command | The hub computes the full picture on every sync. Fine for 20 laptops |
| Long poll | WebSocket, SSE, message broker | One waiting thread per laptop at the hub |
| SQLite on both sides | JSON files, a database server | One hub process only |
| One hub, no failover | Consensus between laptops | While the hub is down no *new* task starts. Running work goes on |
| Sealed messages | TLS | Own protocol code to review; no forward secrecy |
| Git ref for addresses | A relay or DNS service | 10 s to 2 min to find a hub that moved; needs push access |
| Automatic restart, twice at most | Always ask, or retry for ever | A task that kills its laptop runs three times |
| Laptop keeps its task while offline | Hand it over after a timeout | An urgent task needs a manual `reassign` |

A known gap: if the worker dies in the few milliseconds between starting an
agent and noting its pid, the next worker starts a second agent in the same
worktree.

## 8. Moving the hub to another laptop

Everything is in two files. Stop the hub, copy `manager.json` and `hub.db` from
`~/.agentcompany/` to the new laptop, and start the hub there. Employees find
it as in section 5. Do not run both: the new one refuses while it can see the
old one.

## 9. What to revisit

- **More than about 50 laptops:** `state()` and the per-sync queries read whole
  tables, and each laptop holds a thread. Move to `asyncio` and add indexes.
- **Several managers:** the admin API has one key and no users.
- **Laptops that run several agents at once:** the unique index
  `one_run_per_employee` and the worker's main loop assume one.
- **A hub that must not go down:** run it on a small server first (it needs only
  Python). Replication is the next step, not the first.
- **Protocol 3:** the version is in the path (`/v2/…`). Serve both until every
  laptop is updated; `team` shows who is behind.

## 10. Tests

`python tests/run.py` runs everything in parallel, in under a minute, against
scratch folders and `127.0.0.1` only.

| File | Covers |
|---|---|
| `test_wire.py` | RFC 5869 vector, every flipped byte, wrong direction and context, join codes |
| `test_hub.py` | State machine, fencing, receipts, replay, retries, update from 1.x |
| `test_net.py` | Lost replies, corrupted bytes, fake hubs, hidden requests, all ways to find the hub |
| `test_ops.py` | `autostart` and `install`, on scratch folders and a scratch registry key |
| `test_e2e.py` | Real processes: hub killed mid-task, worker killed, reboot, hub moved, cancel, update from 1.x |
