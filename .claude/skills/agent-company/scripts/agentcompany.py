#!/usr/bin/env python3
"""agentcompany: run AI agents on several laptops like a small company.

One laptop is the MANAGER. It runs the hub (task store, live dashboard). Other laptops are EMPLOYEES
(senior / ML / junior engineer). They join with a one-time code and stay connected, so a task starts the
moment it is assigned, across networks too. Each employee runs its own agent CLI (Claude Code, Codex,
Gemini, Aider...). Code moves through a shared git remote. Messages are encrypted and signed; reports
survive network drops, restarts and reboots.

Manager laptop:
  python agentcompany.py hub --detach --tunnel [--company NAME] [--repo-url URL]
  python agentcompany.py invite --role senior-engineer --name Asha [--reports-to manager]
  python agentcompany.py invite --for senior-1        # same employee, new laptop or new key
  python agentcompany.py team | board | show <task>
  python agentcompany.py task --to senior-1 --title "..." --body-file f.md [--reviewer manager] [--depends 3,4] [--held]
  python agentcompany.py answer|approve|changes|ready|cancel <task> [--body "..."]
  python agentcompany.py reassign <task> --to junior-1
  python agentcompany.py events --follow [--actionable]
Employee laptop:
  python agentcompany.py join <AC2-code> --agent claude [--repo-dir PATH]
  python agentcompany.py work --detach
  python agentcompany.py report review|blocked|note|approve|changes --task N [--body ...|--body-file f] [--pr URL]
Any laptop:
  python agentcompany.py status | doctor | stop [hub|work] [--tunnel]
  python agentcompany.py autostart on|off            # come back after a reboot
  python agentcompany.py install                     # copy this skill into ~/.claude/skills/agent-company

Python 3.9+ standard library only. Also needs git; the agent CLI on employee laptops.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ac import ops  # noqa: E402
from ac.base import (GIT, GIT_ENV, HOME, ROLES, SKILL_DIR, VERSION, alive, claim_pid_file, command_of, die, kill_pid,  # noqa: E402
                     local_base, log, minutes, pid_file, private_dir, proc_ident, read_json, relaunch_detached, run, running, tail,
                     write_private)
from ac.hub import ACTIONABLE, MAX_TEXT, STATUSES, Hub, Keeper, Server  # noqa: E402
from ac.net import (CLOUDFLARED_HINT, DEFAULT_PORT, Beacon, Tunnel, Unreachable, cloudflared_bin, discover, http_call,  # noqa: E402
                    probe, race)
from ac.wire import BadSeal, Box, read_code, unb64  # noqa: E402
from ac.worker import DEFAULT_AGENTS, Journal, Link, Worker, capabilities, known_agents  # noqa: E402

MANAGER, EMPLOYEE = HOME / "manager.json", HOME / "employee.json"


# =============================================================== hub

def cmd_hub(args) -> None:
    cfg = read_json(MANAGER, {}) or {}
    if pid := running("hub"):
        if not cfg.get("company_id"):
            die(f"the hub of agent-company 1.x still runs (pid {pid}). Stop it with `stop hub`, then start this one.")
        print(f"hub already running (pid {pid}). Changed settings need a restart: `stop hub`, then `hub` again.")
        return print_links(cfg)
    if args.tunnel and not cloudflared_bin():
        die(CLOUDFLARED_HINT)
    for k in ("company", "repo_url", "public_url", "default_branch", "host", "port", "tunnel", "rendezvous", "remote_dashboard"):
        if getattr(args, k) is not None:
            cfg[k] = getattr(args, k)
    if "trycloudflare.com" in (cfg.get("public_url") or ""):
        cfg.pop("public_url")  # 1.x stored its tunnel here; now the hub looks after the tunnel itself
        cfg.setdefault("tunnel", True)
        if cfg.get("tunnel_pid") and "cloudflared" in command_of(cfg["tunnel_pid"]):
            cfg["tunnel_ident"] = proc_ident(cfg["tunnel_pid"])  # it still runs: keep it, and its address
    for k, v in (("key", secrets.token_urlsafe(24)), ("company_id", secrets.token_hex(8)), ("beacon_key", secrets.token_hex(32)),
                 ("company", "Agent Company"), ("default_branch", "main"), ("host", "0.0.0.0"), ("port", DEFAULT_PORT)):
        cfg.setdefault(k, v)
    write_private(MANAGER, cfg)
    if args.detach:
        return detach_hub()
    return serve(cfg)


def another_hub(cfg: dict) -> str:
    """The address of a second live hub of this company, for example on the laptop this folder was copied from.
    Two hubs would each hand out the same tasks."""
    near = discover(cfg["company_id"], bytes.fromhex(cfg["beacon_key"]), [cfg["port"]], 1.0)
    return race((cfg.get("published") or [""])[1:] + near, lambda u: probe(u, cfg["company_id"], 3), timeout=4)


def serve(cfg: dict) -> None:
    if url := another_hub(cfg):
        die(f"a hub of this company already runs at {url}. Stop that one first: two hubs would give out the same tasks twice")
    lock = threading.Lock()

    def save() -> None:
        with lock:
            write_private(MANAGER, cfg)
    hub = Hub(cfg, HOME / "hub.db")
    keeper = Keeper(hub, save, HOME)
    hub.set_hubs(keeper.addresses())
    try:
        srv = Server((cfg["host"], cfg["port"]), hub)
    except OSError as e:
        die(f"cannot listen on port {cfg['port']} ({e}). Is another hub running?")
    claim_pid_file("hub")

    def quit_(*_) -> None:
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), quit_)
    log(f"{cfg['company']} hub {VERSION} on {cfg['host']}:{cfg['port']}")
    log(f"employees reach the hub at: {', '.join(hub.hubs)}")
    if not cfg.get("repo_url"):
        log("note: no --repo-url set; employees must pass --repo-dir to an existing clone")
    if cfg["host"] in ("", "0.0.0.0"):
        try:
            Beacon(cfg["company_id"], bytes.fromhex(cfg["beacon_key"]), cfg["port"]).start()
        except OSError as e:
            log(f"note: no broadcast answers on this network ({e})")
    threading.Thread(target=hub.sweep_forever, daemon=True, name="sweep").start()
    keeper.start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    hub.close()
    log("hub stopped")


def detach_hub() -> None:
    logfile = HOME / "logs" / "hub.log"
    pid = relaunch_detached("hub", ["hub"], logfile)
    ident, cfg = proc_ident(pid), read_json(MANAGER)
    for _ in range(60):
        if probe(local_base(cfg), cfg["company_id"], 2):
            break
        if not alive(pid, ident):
            die(f"the hub did not start. Last lines of {logfile}:\n{tail(logfile)}")
        time.sleep(0.5)
    else:
        die(f"the hub does not answer. Last lines of {logfile}:\n{tail(logfile)}")
    print(f"hub running in the background (pid {pid}); log: {logfile}")
    if cfg.get("tunnel"):
        print("waiting for the tunnel (about 10 s)...")
        for _ in range(50):
            cfg = read_json(MANAGER)
            if cfg.get("tunnel_url"):
                break
            time.sleep(1)
        else:
            print("the tunnel is not up yet; the hub keeps trying. `status` shows it.")
    print_links(cfg)
    print("stop it with: agentcompany.py stop hub")


def print_links(cfg: dict) -> None:
    print(f"dashboard (this laptop): {local_base(cfg)}/#key={cfg.get('key', '')}")
    try:
        hubs = api("/api/state")["hubs"]
        if cfg.get("remote_dashboard"):
            print(f"dashboard (elsewhere):   {hubs[-1]}/#key={cfg.get('key', '')}")
        print(f"employees join via:      {', '.join(hubs)}")
    except RuntimeError as e:
        print(f"employees join via:      unknown ({e})")


# =============================================================== manager's commands

def manager_cfg() -> dict:
    cfg = read_json(MANAGER)
    if not cfg:
        die("this laptop is not a manager yet: run `agentcompany.py hub` first")
    return cfg


def api(path: str, body=None):
    cfg = manager_cfg()
    try:
        status, raw = http_call(local_base(cfg) + path, None if body is None else json.dumps(body).encode(),
                                {"Authorization": f"Bearer {cfg['key']}", "Content-Type": "application/json"}, 30)
    except Unreachable as e:
        raise RuntimeError(f"cannot reach the hub ({e}). Start it with `hub --detach`") from None
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        data = {}
    if status != 200:
        raise RuntimeError((data or {}).get("error") or f"hub said {status}")
    return data


def fmt_task(t: dict) -> str:
    deps = f" deps:{','.join(map(str, t['depends']))}" if t.get("depends") else ""
    return f"#{t['id']:<4} {t['status']:<9} {t['assignee']:<10} {t['title']}{deps}"


def fmt_event(e: dict, width: int = 200) -> str:
    first = (e["body"] or "").split("\n", 1)[0][:width]
    return f"[{datetime.fromtimestamp(e['ts']):%H:%M:%S}] #{e['task_id'] or '-'} {e['kind']} {e['actor']}: {first}"


def cmd_invite(args) -> None:
    if not (args.role or args.rejoin):
        die("say who joins: --role <role> [--name <name>], or --for <employee id> for a new key")
    r = api("/api/invites", {"name": args.name, "role": args.role, "reports_to": args.reports_to, "rejoin": args.rejoin})
    who = f"{r['rejoin']} ({r['name']}) to join again" if r["rejoin"] else f"{r['name']} ({r['role']}, reports to {r['reports_to']})"
    print(f"Code for {who}. One use, valid {r['expires_in_hours']} h:\n\n{r['join']}\n")
    print("On the employee laptop, tell the agent: \"join the company with code <code>\"")
    print("or run: python agentcompany.py join <code> --agent claude")
    print(f"It reaches this hub at: {', '.join(r['hubs'])}")
    if not any(h.startswith("https://") for h in r["hubs"]):
        print("Only laptops on this network (or a shared VPN) can use it. For others, restart the hub with --tunnel.")


def cmd_team(args) -> None:
    st = api("/api/state")
    print(f"{st['company']} — manager (you)")
    kids: dict = {}
    for e in st["employees"]:
        kids.setdefault(e["reports_to"] or "manager", []).append(e)

    def show(boss: str, depth: int) -> None:
        for e in kids.get(boss, []):
            doing = f"{'reviewing' if e['job']['type'] == 'review' else 'working on'} #{e['job']['task']}" if e["job"] else ""
            state = f"must rejoin: `invite --for {e['id']}`" if e["needs_code"] else (doing or "idle") if e["online"] else (
                f"offline for {minutes(st['now'] - (e['last_seen'] or 0))}" + (f", holds #{e['job']['task']}" if e["job"] else ""))
            path = f" via {'tunnel' if e['via'].startswith('https') else 'local network'}" if e["online"] else ""
            print(f"{'  ' * depth}└ {e['id']:<10} {e['name']:<14} {e['role']:<16} {e['agent']:<8} {state}{path}")
            if e["caps"].get("agent") is False:
                print(f"{'  ' * depth}    note: its agent CLI is not installed")
            if e["version"] and e["version"] != st["version"]:
                print(f"{'  ' * depth}    note: runs agent-company {e['version']}, this hub {st['version']}: update the skill there")
            show(e["id"], depth + 1)
    show("manager", 1)
    if not st["employees"]:
        print("  (no employees yet: `invite --role senior-engineer --name ...`)")


def cmd_board(args) -> None:
    st = api("/api/state")
    for s in STATUSES:
        rows = [t for t in st["tasks"] if t["status"] == s]
        if rows:
            print(f"== {s} ({len(rows)})")
            for t in rows[-15:]:
                print("  " + fmt_task(t))
    if not st["tasks"]:
        print("(no tasks)")


def cmd_show(args) -> None:
    r = api(f"/api/tasks/{args.task}")
    t = r["task"]
    print(fmt_task(t))
    print(f"reviewer: {t['reviewer']} · branch: {t['branch'] or '-'} · pr: {t['pr'] or '-'}")
    print("-" * 60 + f"\n{t['body'] or '(no body)'}\n" + "-" * 60)
    for e in r["events"]:
        print(f"[{datetime.fromtimestamp(e['ts']):%d %b %H:%M:%S}] {e['kind']:<10} {e['actor']}: {e['body']}")


def body_arg(args) -> str:
    text = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else args.body or ""
    if len(text) > MAX_TEXT:
        die(f"the text has {len(text)} characters; the limit is {MAX_TEXT}. Put long material in the repo and link it")
    return text


def cmd_task(args) -> None:
    deps = [int(x) for x in args.depends.split(",") if x.strip()] if args.depends else []
    t = api("/api/tasks", {"title": args.title, "body": body_arg(args), "assignee": args.to, "reviewer": args.reviewer,
                           "depends": deps, "held": args.held, "size": args.size})
    print("created " + fmt_task(t))
    if t.get("warning"):
        print(f"warning: {t['warning']}")


def cmd_action(args) -> None:
    t = api(f"/api/tasks/{args.task}/{args.cmd}", {"body": body_arg(args), "to": getattr(args, "to", "")})
    print(fmt_task(t))
    if t.get("warning"):
        print(f"warning: {t['warning']}")
    if args.cmd == "reassign" and t["status"] in ("held", "blocked"):
        print(f"it is still {t['status']}: `ready {t['id']}` starts it")


def cmd_remove(args) -> None:
    left = api(f"/api/employees/{args.employee}/remove", {})["reassign"]
    print(f"removed {args.employee}")
    if left:
        print(f"still assigned to them, so reassign: {', '.join(f'#{t}' for t in left)}")


def cmd_events(args) -> None:
    if args.follow:
        return follow_events(args.actionable)
    for e in api("/api/state")["events"][::-1][-30:]:
        print(fmt_event(e))


def follow_events(actionable: bool) -> None:
    """Print events as they happen. --actionable also remembers its place, so nothing that happened
    while no one was listening gets lost, and says when the hub itself goes away."""
    cfg, place = manager_cfg(), HOME / "events.json"
    saved = read_json(place, {}) or {}
    after = saved.get("id") if actionable and saved.get("company_id") == cfg.get("company_id") else None
    down, told = 0.0, False
    while True:
        try:
            url = f"{local_base(cfg)}/api/events" + (f"?after={after}" if after is not None else "")
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {cfg['key']}"})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=45) as resp:
                if told:
                    print("HUB UP again", flush=True)
                down, told, kind = 0.0, False, ""
                for raw in resp:
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line.startswith("event: "):
                        kind = line[7:]
                    elif line.startswith("data: ") and (kind == "event" or after is None):
                        e = json.loads(line[6:])
                        if kind == "event":
                            if not actionable or wants_manager(e):
                                print(fmt_event(e), flush=True)
                            after = e["id"]  # only now: if the hub vanishes before this, the event comes again
                        else:  # the first state tells where to go on, should the connection break before any event
                            after = max([x["id"] for x in e["events"]], default=0)
                        if actionable:
                            write_private(place, {"company_id": cfg["company_id"], "id": after})
        except (OSError, ValueError, RuntimeError) as ex:
            down = down or time.time()
            if time.time() - down > 10 and not told:
                told = True
                print(f"HUB DOWN: {getattr(ex, 'reason', None) or ex}. Start it with `hub --detach`", flush=True)
        time.sleep(2)
        cfg = manager_cfg()


def wants_manager(e: dict) -> bool:
    if e["kind"] == "REVIEW":  # when a senior reviews, the manager hears the verdict instead
        return api(f"/api/tasks/{e['task_id']}")["task"]["reviewer"] == "manager"
    return e["kind"] in ACTIONABLE


# =============================================================== employee's commands

def employee_cfg() -> dict:
    cfg = read_json(EMPLOYEE)
    if not cfg:
        die("this laptop has not joined a company: run `agentcompany.py join <code>`")
    if not cfg.get("key"):
        die(f"this laptop joined with agent-company 1.x. Ask the manager to run `invite --for {cfg.get('id')}`, then join with that code. "
            "Tasks and history stay.")
    return cfg


def cmd_join(args) -> None:
    company, invite, secret, hubs = read_code(args.code)
    old = read_json(EMPLOYEE, {}) or {}
    if running("work"):
        die("`work` is running on this laptop. Stop it first (`stop work`). Your code was not used.")
    agent, agents = args.agent or old.get("agent") or "claude", known_agents()
    if agent not in agents:
        die(f"unknown agent '{agent}'. Known: {', '.join(agents)} (add more in {HOME / 'agents.json'})")
    if not shutil.which(agents[agent]["cmd"][0]):
        print(f"warning: '{agents[agent]['cmd'][0]}' is not on PATH yet; install it before `work`", file=sys.stderr)
    given = args.repo_dir or (old.get("repo_dir") if old.get("company_id") == company or not old.get("company_id") else None)
    repo_dir = Path(given).expanduser().resolve() if given else None
    clone = bool(repo_dir and (repo_dir / ".git").exists())
    if args.repo_dir and not clone and any(repo_dir.iterdir() if repo_dir.is_dir() else ()):
        die(f"{repo_dir} is not a git clone and not empty. Your code was not used.")

    r = redeem(company, invite, secret, hubs, {"nonce": secrets.token_hex(16), "agent": agent, "host": socket.gethostname(), "clone": clone})
    if r.get("error"):
        die(r["error"])
    if not repo_dir:
        repo_dir = Path.home() / "agentcompany" / (re.sub(r"\.git$", "", r["repo_url"].rstrip("/").split("/")[-1]) or "repo")
    journal = HOME / "worker.db"
    if journal.exists() and (old.get("company_id"), old.get("id")) != (r["company_id"], r["id"]):
        journal.replace(journal.with_name(f"worker.db.{old.get('id', 'old')}-{int(time.time())}"))  # another job; keep it apart
    cfg = {k: r[k] for k in ("id", "key", "name", "role", "reports_to", "company", "company_id", "beacon_key", "default_branch", "hubs")}
    cfg.update(agent=agent, repo_dir=str(repo_dir), task_timeout_minutes=args.timeout or old.get("task_timeout_minutes") or 90)
    write_private(EMPLOYEE, cfg)  # save the key first; nothing below can lose it
    print(f"Joined {r['company']} as {r['id']} ({r['role']}, reports to {r['reports_to']}).")
    if not (repo_dir / ".git").exists():
        if not r.get("repo_url"):
            die(f"{repo_dir} is not a git clone. Clone the repo there, then run `work`.")
        log(f"cloning {r['repo_url']} -> {repo_dir}")
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            run([*GIT, "clone", "-q", "--", r["repo_url"], str(repo_dir)], env=GIT_ENV)
        except RuntimeError as e:
            die(f"clone failed ({e}). You are still joined: clone {r['repo_url']} into {repo_dir}, then run `work`.")
    print("Start working: python agentcompany.py work --detach")


def redeem(company: str, invite: str, secret: bytes, hubs: list, m: dict) -> dict:
    """Trade the code for this laptop's key. Safe to repeat: the hub answers the same laptop the same way."""
    box, why = Box(secret, "worker"), ""
    for pause in (0, 2, 5, 10):
        time.sleep(pause)
        url = race(hubs, lambda u: probe(u, company))
        if not url:
            why = "no answer"
            continue
        blob = box.seal("join", m, bind=invite.encode())
        try:
            status, body = http_call(f"{url}/v2/join/{invite}", blob, {"Content-Type": "application/octet-stream"}, 30)
            if status == 200:
                return box.open("join", body, bind=blob[-32:])
            try:
                die(json.loads(body)["error"])
            except (ValueError, KeyError, TypeError):
                why = f"{url} answered {status}"
        except Unreachable as e:
            why = str(e)
        except BadSeal:
            why = f"{url} does not know this code"
    die(f"cannot reach the hub ({why}). Tried: {', '.join(hubs)}.\nIs the manager laptop on and its hub running? "
        "If it is on another network, the manager starts the hub with --tunnel and makes a new code. Your code was not used.")
    return {}


def cmd_work(args) -> None:
    cfg = employee_cfg()
    if pid := running("work"):
        die(f"`work` is already running on this laptop (pid {pid}). Stop it with `stop work`, or leave it.")
    cli = known_agents()[cfg["agent"]]["cmd"][0]
    for tool in (cli, "git"):
        if not shutil.which(tool):
            die(f"`{tool}` not found on PATH")
    if not (Path(cfg["repo_dir"]) / ".git").exists():
        die(f"{cfg['repo_dir']} is not a git clone. Clone the company repo there first.")
    if args.detach:
        logfile = HOME / "logs" / "work.log"
        pid = relaunch_detached("work", ["work"], logfile)
        ident, end = proc_ident(pid), time.monotonic() + 40
        while not running("work") and time.monotonic() < end:
            if not alive(pid, ident):
                die(f"`work` stopped right away. Last lines of {logfile}:\n{tail(logfile)}")
            time.sleep(0.2)
        print(f"{cfg['id']} is working in the background (pid {pid}); log: {logfile}")
        print("stop it with: agentcompany.py stop work")
        return
    claim_pid_file("work")
    log(f"{cfg['id']} ({cfg['role']}, agent {cfg['agent']}) · repo {cfg['repo_dir']}")
    journal = Journal(HOME / "worker.db")
    journal.set("stop", 0)
    sys.exit(Worker(cfg, journal, Link(cfg, journal, capabilities(cfg))).run())


def cmd_report(args) -> None:
    employee_cfg()
    j, branch = Journal(HOME / "worker.db"), ""
    rid = int(os.environ.get("AGENTCOMPANY_RUN") or 0) or j.run_of(args.task)
    if not rid or os.environ.get("AGENTCOMPANY_TASK", str(args.task)) != str(args.task):
        die(f"this laptop is not working on task #{args.task}")
    if args.kind == "review":
        branch = run(["git", "branch", "--show-current"], check=False).strip()
    oid = j.post(rid, args.kind, body=body_arg(args), pr=args.pr or "", branch=branch)
    for _ in range(50 if running("work") else 1):
        res = j.result(oid)
        if res:
            if not res["ok"]:
                die(res["why"])
            return print(f"reported {args.kind}: task #{args.task} is now {res['status']}")
        time.sleep(0.2)
    print(f"saved: your `{args.kind}` report is stored on this laptop. The hub is not reachable right now; the report is delivered "
          "by itself once it is. Do not repeat it. You are done.")


# =============================================================== any laptop

def cmd_status(args) -> None:
    m, e = read_json(MANAGER), read_json(EMPLOYEE)
    if not m and not e:
        print("nothing set up on this laptop yet: start a company with `hub`, or join one with `join`")
    if m:
        pid = running("hub")
        up = "answering" if m.get("company_id") and probe(local_base(m), m["company_id"], 3) else "not answering"
        print(f"hub:     {f'running, pid {pid}' if pid else 'not running'} · port {m.get('port', DEFAULT_PORT)} {up}")
        if m.get("tunnel"):
            url = Tunnel(m, lambda: None).url()
            print(f"tunnel:  {url or 'not running' + (' yet; the hub keeps trying' if pid else '')}")
        if m.get("key") and m.get("port"):
            print(f"dashboard: {local_base(m)}/#key={m['key']}")
    if e:
        pid = running("work")
        print(f"work:    {f'running, pid {pid}' if pid else 'not running'} · {e['id']} ({e['role']}) at {e['company']}")
        if not e.get("key"):
            print(f"         joined with 1.x: needs a new code from `invite --for {e['id']}`")
        elif (HOME / "worker.db").exists():
            j = Journal(HOME / "worker.db")
            held, waiting = j.runs("accepted", "running"), len(j.unsent())
            print(f"         {f'''task #{held[0]['task']} {held[0]['state']}''' if held else 'no task'}"
                  + (f" · {waiting} report(s) waiting for the hub" if waiting else ""))
    for name, there in (("hub", m), ("work", e)):
        if there and not ops.autostart(name):
            print(f"note: `{name}` does not start by itself after a reboot (`autostart on`)")


def cmd_stop(args) -> None:
    for name in (["work", "hub"] if args.what == "all" else [args.what]):
        pid = running(name)
        if not pid:
            print(f"{name}: not running")
            continue
        ident, held = proc_ident(pid), []
        if name == "hub":
            try:
                api("/api/shutdown", {})
            except RuntimeError:
                pass
        else:
            j = Journal(HOME / "worker.db")
            held = j.runs("running")
            j.set("stop", pid)
        end = time.monotonic() + 10
        while alive(pid, ident) and time.monotonic() < end:
            time.sleep(0.2)
        if alive(pid, ident):
            kill_pid(pid, tree=name == "work")
            for r in held:
                if alive(r["pid"], r["ident"]):
                    kill_pid(r["pid"])
            pid_file(name).unlink(missing_ok=True)
        print(f"stopped {name} (pid {pid})")
        if held:
            print(f"task #{held[0]['task']} was cut off; it starts again when `work` runs again")
    if args.tunnel:
        m = read_json(MANAGER, {}) or {}
        print("stopped the tunnel; the next one has a new address, which employees find by themselves" if m and Tunnel(
            m, lambda: write_private(MANAGER, m)).stop() else "tunnel: not running")


def cmd_doctor(args) -> None:
    sys.exit(ops.doctor())


def cmd_autostart(args) -> None:
    names = [n for n, f in (("hub", MANAGER), ("work", EMPLOYEE)) if f.exists()]
    if not names:
        die("nothing to start on this laptop yet: set up a hub or join a company first")
    for n in names:
        on = ops.autostart(n, {"on": True, "off": False}.get(args.what))
        print(f"{n}: {'starts by itself when you log in' if on else 'does not start by itself'}")


def cmd_install(args) -> None:
    dest = Path.home() / ".claude" / "skills" / "agent-company"
    if dest.resolve() == SKILL_DIR.resolve():
        return print(f"already installed at {dest}")
    if dest.is_symlink():
        die(f"{dest} is a link to {dest.resolve()}. Remove the link first.")
    new, old = dest.with_name(".agent-company.new"), dest.with_name(".agent-company.old")
    for d in (new, old):
        shutil.rmtree(d, ignore_errors=True)
    shutil.copytree(SKILL_DIR, new, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if dest.exists():
        dest.rename(old)
    new.rename(dest)
    shutil.rmtree(old, ignore_errors=True)
    print(f"installed {VERSION} to {dest}. Restart Claude Code to load the skill.")
    for name in ("hub", "work"):
        if running(name):
            print(f"`{name}` still runs the old version: stop it and start it again")


# =============================================================== main

def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("hub", help="start the company hub + dashboard (manager laptop)")
    h.add_argument("--company")
    h.add_argument("--repo-url", help="git URL employees clone, e.g. https://github.com/me/app.git")
    h.add_argument("--default-branch")
    h.add_argument("--public-url", help="your own public address for the hub, e.g. a reverse proxy")
    h.add_argument("--host", help="address to listen on (default: all)")
    h.add_argument("--port", type=int, help="default: saved port, else 8765")
    h.add_argument("--detach", action="store_true", help="run in the background, independent of this terminal")
    for flag, dest, on, off in (
            ("tunnel", "tunnel", "public HTTPS address via a Cloudflare quick tunnel, for laptops on other networks", "local network only"),
            ("rendezvous", "rendezvous", "leave the sealed hub address at the git remote when it changes (default)", "never push to the git remote"),
            ("remote-dashboard", "remote_dashboard", "let the dashboard and manager key work from other devices", "this laptop only (default)")):
        h.add_argument(f"--{flag}", dest=dest, action="store_true", default=None, help=on)
        h.add_argument(f"--no-{flag}", dest=dest, action="store_false", default=None, help=off)

    i = sub.add_parser("invite", help="create a one-time join code")
    i.add_argument("--role", choices=list(ROLES))
    i.add_argument("--name", default="")
    i.add_argument("--reports-to")
    i.add_argument("--for", dest="rejoin", default="", metavar="EMPLOYEE", help="new code for an existing employee (new laptop, lost key, 1.x update)")

    sub.add_parser("team", help="org chart with live status")
    sub.add_parser("board", help="tasks by status")
    s = sub.add_parser("show", help="one task with its history")
    s.add_argument("task", type=int)

    t = sub.add_parser("task", help="assign a task (starts at once)")
    t.add_argument("--to", required=True)
    t.add_argument("--title", required=True)
    t.add_argument("--body", default="")
    t.add_argument("--body-file")
    t.add_argument("--reviewer", default="manager")
    t.add_argument("--depends", default="")
    t.add_argument("--size", default="")
    t.add_argument("--held", action="store_true")

    about = {"answer": "answer a blocked task's question and restart it", "approve": "accept reviewed work",
             "changes": "send reviewed work back", "ready": "start a held or blocked task", "cancel": "cancel a task, stop its agent",
             "reassign": "move a task to another employee, also while it runs", "reviewer": "change who reviews a task"}
    for name, text in about.items():
        a = sub.add_parser(name, help=text)
        a.add_argument("task", type=int)
        a.add_argument("--body", default="")
        a.add_argument("--body-file")
        if name in ("reassign", "reviewer"):
            a.add_argument("--to", required=True, help="employee id" + (", or manager" if name == "reviewer" else ""))

    r = sub.add_parser("remove", help="remove an employee")
    r.add_argument("employee")

    e = sub.add_parser("events", help="recent events; --follow streams them live")
    e.add_argument("--follow", action="store_true")
    e.add_argument("--actionable", action="store_true", help="only what needs the manager; also what happened since the last time")

    j = sub.add_parser("join", help="join a company with an AC2- code (employee laptop)")
    j.add_argument("code")
    j.add_argument("--agent", help=f"{' | '.join(DEFAULT_AGENTS)} | name in agents.json (default: claude)")
    j.add_argument("--repo-dir", help="existing clone of the company repo, or where to put one")
    j.add_argument("--timeout", type=int, help="minutes per agent run (default 90)")

    w = sub.add_parser("work", help="stay connected and run assigned tasks (employee laptop)")
    w.add_argument("--detach", action="store_true", help="run in the background, independent of this terminal")

    rp = sub.add_parser("report", help="used by the agent: report to the hub")
    rp.add_argument("kind", choices=["review", "blocked", "note", "approve", "changes"])
    rp.add_argument("--task", type=int, required=True)
    rp.add_argument("--body", default="")
    rp.add_argument("--body-file")
    rp.add_argument("--pr", default="")

    sub.add_parser("status", help="what runs on this laptop?")
    sub.add_parser("doctor", help="check connection, keys, git access and agent on this laptop")
    st = sub.add_parser("stop", help="stop the background hub and/or worker on this laptop")
    st.add_argument("what", nargs="?", default="all", choices=["hub", "work", "all"])
    st.add_argument("--tunnel", action="store_true", help="also stop the Cloudflare tunnel")
    au = sub.add_parser("autostart", help="start hub and/or worker by itself after a reboot")
    au.add_argument("what", nargs="?", default="show", choices=["on", "off", "show"])
    sub.add_parser("install", help="copy this skill to ~/.claude/skills/agent-company")

    args = ap.parse_args()
    private_dir(HOME)
    handlers = {k[4:]: f for k, f in globals().items() if k.startswith("cmd_") and k != "cmd_action"}
    try:
        handlers.get(args.cmd, cmd_action)(args)
    except (RuntimeError, OSError) as ex:
        die(str(ex))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
