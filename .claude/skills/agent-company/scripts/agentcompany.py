#!/usr/bin/env python3
"""agentcompany: run AI agents on several laptops like a small company.

One laptop is the MANAGER. It runs the hub (task store, live dashboard, push
channel). Other laptops are EMPLOYEES (senior / ML / junior engineer). They
join with a one-time code and keep a long poll waiting at the hub, so a task
reaches them the moment it is assigned, across networks too. Each employee runs its own agent CLI
(Claude Code, Codex, Gemini, Aider...). Code moves through a shared git remote.

Manager laptop:
  python agentcompany.py hub --detach --tunnel [--company NAME] [--repo-url URL]
  python agentcompany.py invite --role senior-engineer --name Asha [--reports-to manager]
  python agentcompany.py team | board | show <task>
  python agentcompany.py task --to senior-1 --title "..." --body-file f.md [--reviewer manager] [--depends 3,4] [--held]
  python agentcompany.py answer|approve|changes|ready|cancel <task> [--body "..."]
  python agentcompany.py reassign <task> --to junior-1
  python agentcompany.py events --follow [--actionable]
Employee laptop:
  python agentcompany.py join <AC1-code> --agent claude [--repo-dir PATH]
  python agentcompany.py work --detach
  python agentcompany.py report review|blocked|note|approve|changes --task N [--body ...|--body-file f] [--pr URL]
Any laptop:
  python agentcompany.py status | stop [hub|work] [--tunnel]
  python agentcompany.py install        # copy this skill into ~/.claude/skills/agent-company

Python 3.9+ standard library only. Also needs git; the agent CLI on employee laptops.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

SKILL_DIR = Path(__file__).resolve().parent.parent
HOME = Path(os.environ.get("AGENTCOMPANY_HOME") or (Path.home() / ".agentcompany"))
WORKER_ROLES = {"senior-engineer": "senior", "ml-engineer": "ml", "junior-engineer": "junior"}
# Workers long-poll /api/poll instead of holding one stream open: Cloudflare quick tunnels
# (and some proxies) buffer streamed responses until they end, so a held-open stream never
# delivers tasks across networks. A long poll is a complete response, which every proxy passes on.
POLL_WAIT = 25     # seconds the hub holds a poll open when nothing is queued
POLL_EXPIRY = 40   # a poll session not seen for this long counts as disconnected
STATUSES = ["held", "ready", "claimed", "blocked", "review", "changes", "done", "cancelled"]
ACTIONABLE = {"BLOCKED", "REVIEW", "FAILED", "APPROVED", "CHANGES", "JOINED", "ESCALATED"}
INVITE_TTL = 24 * 3600
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L

DEFAULT_AGENTS = {
    "claude": {"cmd": ["claude", "-p", "--permission-mode", "acceptEdits", "--allowedTools",
                       "Bash(git:*)", "Bash(gh:*)", "Bash(python:*)", "Bash(python3:*)", "Bash(py:*)",
                       "Bash(pip:*)", "Bash(npm:*)", "Bash(npx:*)", "Bash(pytest:*)",
                       "Read", "Edit", "Write", "Glob", "Grep"], "prompt_via": "stdin"},
    # Codex's workspace sandbox blocks network and writes outside the worktree, so the agent
    # could not commit (git data lives in the main repo's .git), push, or report to the hub.
    # Full access is needed for unattended tasks; use it only on laptops you trust.
    "codex": {"cmd": ["codex", "exec", "--sandbox", "danger-full-access", "-"], "prompt_via": "stdin"},
    "gemini": {"cmd": ["gemini", "--yolo", "-p", "{prompt}"], "prompt_via": "arg"},
    "aider": {"cmd": ["aider", "--yes-always", "--message-file", "{prompt_file}"], "prompt_via": "file"},
}


def log(msg: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


# =============================================================== processes
# `--detach` starts the hub or the watcher as its own process. It keeps running after the terminal or
# agent session that started it closes. Pid files let `status` and `stop` find it again.

def pid_file(name: str) -> Path:
    return HOME / f"{name}.pid"


def pid_alive(pid, image: str = "python") -> bool:
    """True if `pid` runs and its executable name contains `image` (guards against reused pids)."""
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return False
            buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return image in buf.value.lower()
            return True
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    try:
        return image in Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode(errors="replace").lower()
    except OSError:
        return True  # macOS has no /proc; the pid is alive


def running(name: str) -> int:
    """Pid of the live `hub` or `work` process recorded in its pid file, else 0."""
    pid = (read_json(pid_file(name), {}) or {}).get("pid")
    return pid if pid and pid != os.getpid() and pid_alive(pid) else 0


def claim_pid_file(name: str) -> None:
    write_private(pid_file(name), {"pid": os.getpid(), "started": time.time()})

    def release() -> None:
        if (read_json(pid_file(name), {}) or {}).get("pid") == os.getpid():
            pid_file(name).unlink(missing_ok=True)
    import atexit
    atexit.register(release)


def kill_pid(pid: int, tree: bool = True) -> None:
    """Stop `pid`. tree=True also stops its children (the watcher's running agent).
    The hub is stopped with tree=False: the tunnel it started must keep its address."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else []), capture_output=True)
        for _ in range(20):  # taskkill can return before the process is gone
            if not pid_alive(pid, ""):
                break
            time.sleep(0.1)
    else:
        try:
            os.killpg(pid, signal.SIGTERM)  # detached processes lead their own group
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


def spawn_detached(argv: list, logfile: Path, append: bool = True) -> int:
    logfile.parent.mkdir(parents=True, exist_ok=True)
    out = open(logfile, "a" if append else "w", encoding="utf-8")
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": out, "stderr": subprocess.STDOUT, "close_fds": True}
    if os.name == "nt":
        base = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:  # also leave the starter's job object, so closing that session does not kill it
            return subprocess.Popen(argv, creationflags=base | 0x01000000, **kw).pid
        except OSError:
            return subprocess.Popen(argv, creationflags=base, **kw).pid
    return subprocess.Popen(argv, start_new_session=True, **kw).pid


def relaunch_detached(name: str, logfile: Path) -> int:
    argv = [sys.executable, str(Path(__file__).resolve())] + [a for a in sys.argv[1:] if a != "--detach"]
    logfile.parent.mkdir(parents=True, exist_ok=True)
    with open(logfile, "a", encoding="utf-8") as f:
        f.write(f"\n--- {datetime.now():%Y-%m-%d %H:%M:%S} started detached: {name}\n")
    return spawn_detached(argv, logfile)


def tail(path: Path, n: int = 12) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except OSError:
        return ""


# =============================================================== tunnel
# `hub --tunnel` gives the hub a public HTTPS address with a Cloudflare quick tunnel, so laptops on
# other networks can join. cloudflared runs detached and outlives hub restarts: the address, and so
# every join code and every employee's saved hub URL, stays the same until the tunnel itself stops.

CLOUDFLARED_HINT = """cloudflared is not installed. Install it, then run the command again:
  Windows:  winget install --id Cloudflare.cloudflared
  macOS:    brew install cloudflared
  Linux:    https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"""


def cloudflared_bin() -> str:
    found = shutil.which("cloudflared")
    if found:
        return found
    for c in (r"C:\Program Files (x86)\cloudflared\cloudflared.exe", r"C:\Program Files\cloudflared\cloudflared.exe",
              "/opt/homebrew/bin/cloudflared", "/usr/local/bin/cloudflared"):
        if Path(c).exists():
            return c
    return ""


def tunnel_alive(url: str) -> bool:
    """A quick tunnel answers 530 once cloudflared is gone, and any other status while it runs."""
    if "trycloudflare.com" not in (url or ""):
        return False
    try:
        urllib.request.urlopen(url.rstrip("/") + "/api/health", timeout=8).close()
        return True
    except urllib.error.HTTPError as e:
        return e.code != 530
    except Exception:  # noqa: BLE001
        return False


def own_tunnel_running(cfg: dict) -> bool:
    """The tunnel `hub --tunnel` started is still running (no network check: a new address can
    take a minute to resolve on this laptop, while other laptops already reach it)."""
    return bool(cfg.get("tunnel_pid")) and pid_alive(cfg["tunnel_pid"], "cloudflared") \
        and cfg.get("tunnel_url") == cfg.get("public_url")


def ensure_tunnel(cfg: dict, port: int) -> str:
    if own_tunnel_running(cfg) or tunnel_alive(cfg.get("public_url", "")):
        log(f"reusing tunnel {cfg['public_url']}")
        return cfg["public_url"]
    exe = cloudflared_bin()
    if not exe:
        die(CLOUDFLARED_HINT)
    logfile = HOME / "logs" / "tunnel.log"
    pid = spawn_detached([exe, "tunnel", "--no-autoupdate", "--url", f"http://localhost:{port}"], logfile, append=False)
    log("starting Cloudflare tunnel...")
    deadline = time.time() + 45
    while time.time() < deadline:
        m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", tail(logfile, 200))
        if m:
            if cfg.get("public_url") and cfg["public_url"] != m.group(0):
                log("tunnel address changed: laptops that joined the old address must join again with new codes")
            cfg["tunnel_pid"], cfg["tunnel_url"] = pid, m.group(0)
            return m.group(0)
        if not pid_alive(pid, "cloudflared"):
            break
        time.sleep(0.5)
    die(f"cloudflared did not give a tunnel address. Its log ({logfile}):\n{tail(logfile)}")


def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_private(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent; picks the outbound interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> str:
    exe = shutil.which(cmd[0]) or cmd[0]
    p = subprocess.run([exe, *cmd[1:]], cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        raise RuntimeError(f"`{' '.join(cmd[:4])}` failed ({p.returncode}): {p.stderr.strip()[:400]}")
    return p.stdout


# =============================================================== HUB (manager)

SCHEMA = """
create table if not exists employees(id text primary key, name text, role text, reports_to text,
  agent text, host text, token_hash text, joined_at real, last_seen real);
create table if not exists invites(code text primary key, name text, role text, reports_to text,
  expires_at real, used_by text);
create table if not exists tasks(id integer primary key autoincrement, title text, body text,
  assignee text, reviewer text, status text, depends text, size text, branch text, pr text,
  job_lock text, job_type text, review_pending integer default 0, created_at real, updated_at real);
create table if not exists events(id integer primary key autoincrement, ts real, task_id integer,
  actor text, kind text, body text);
"""


class WatcherBusy(Exception):
    """Another watcher for this employee is connected and running a task."""

    def __init__(self, task: int):
        super().__init__(f"busy with task #{task}")
        self.task = task


class Hub:
    def __init__(self, cfg: dict, db_path: Path):
        self.cfg = cfg
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma synchronous=normal")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self.streams: dict[str, queue.Queue] = {}   # employee id -> job channel
        self.watchers: set[queue.Queue] = set()     # dashboards and `events --follow`
        self.polls: dict[str, dict] = {}            # poll session id -> {eid, chan, buf, seq, seen}
        threading.Thread(target=self.expire_polls, daemon=True).start()

    # ---- reads

    def q(self, sql: str, *args) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def task(self, tid: int) -> dict:
        t = self.one("select * from tasks where id=?", tid)
        if not t:
            raise LookupError(f"no task #{tid}")
        t["depends"] = json.loads(t["depends"] or "[]")
        return t

    def task_events(self, tid: int, limit: int = 12) -> list[dict]:
        rows = self.q("select * from events where task_id=? order by id desc limit ?", tid, limit)
        return rows[::-1]

    def employee(self, eid: str) -> dict | None:
        return self.one("select id,name,role,reports_to,agent,host,joined_at,last_seen from employees where id=?", eid)

    def worker_by_token(self, token: str) -> dict | None:
        if not token:
            return None
        return self.one("select id,name,role,reports_to,agent from employees where token_hash=?", sha(token))

    def state(self) -> dict:
        with self.lock:
            emps = self.q("select id,name,role,reports_to,agent,host,joined_at,last_seen from employees order by joined_at")
            jobs = {r["job_lock"]: r for r in self.q("select id,title,job_lock,job_type,updated_at from tasks where job_lock is not null")}
            for e in emps:
                e["online"] = e["id"] in self.streams
                j = jobs.get(e["id"])
                e["job"] = {"task": j["id"], "title": j["title"], "type": j["job_type"], "since": j["updated_at"]} if j else None
            tasks = self.q("select id,title,assignee,reviewer,status,depends,size,branch,pr,job_lock,job_type,created_at,updated_at from tasks where status!='cancelled' order by id")
            for t in tasks:
                t["depends"] = json.loads(t["depends"] or "[]")
            events = self.q("select * from events order by id desc limit 80")
            return {"company": self.cfg.get("company", "Agent Company"), "now": time.time(),
                    "employees": emps, "tasks": tasks, "events": events,
                    "roles": list(WORKER_ROLES), "public_url": self.public_url()}

    def public_url(self) -> str:
        return self.cfg.get("public_url") or f"http://{lan_ip()}:{self.cfg['port']}"

    # ---- writes (always under lock)

    def event(self, tid, actor: str, kind: str, body: str = "") -> dict:
        with self.lock:
            cur = self.db.execute("insert into events(ts,task_id,actor,kind,body) values(?,?,?,?,?)",
                                  (time.time(), tid, actor, kind, body))
            ev = {"id": cur.lastrowid, "ts": time.time(), "task_id": tid, "actor": actor, "kind": kind, "body": body}
        self.broadcast(ev)
        return ev

    def set_task(self, tid: int, **fields) -> None:
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.db.execute(f"update tasks set {cols} where id=?", (*fields.values(), tid))

    def broadcast(self, ev: dict | None) -> None:
        with self.lock:
            st = self.state()
            for w in list(self.watchers):
                w.put({"event": ev, "state": st})

    # ---- people

    def new_id(self, role: str) -> str:
        prefix = WORKER_ROLES[role]
        n = 1
        while self.one("select id from employees where id=?", f"{prefix}-{n}"):
            n += 1
        return f"{prefix}-{n}"

    def create_invite(self, name: str, role: str, reports_to: str | None) -> dict:
        if role not in WORKER_ROLES:
            raise ValueError(f"role must be one of {', '.join(WORKER_ROLES)}")
        name = (name or "").strip()[:60] or role
        if not reports_to:
            senior = self.one("select id from employees where role='senior-engineer' order by joined_at")
            reports_to = senior["id"] if role == "junior-engineer" and senior else "manager"
        if reports_to != "manager" and not self.employee(reports_to):
            raise ValueError(f"unknown manager for reports_to: {reports_to}")
        raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        code = f"{raw[:4]}-{raw[4:]}"
        with self.lock:
            self.db.execute("insert into invites values(?,?,?,?,?,null)",
                            (code, name, role, reports_to, time.time() + INVITE_TTL))
        url = self.public_url()
        token = "AC1-" + base64.urlsafe_b64encode(json.dumps({"u": url, "c": code}).encode()).decode().rstrip("=")
        self.event(None, "manager", "INVITED", f"{name} as {role} (reports to {reports_to})")
        return {"code": code, "join": token, "hub": url, "role": role, "name": name,
                "reports_to": reports_to, "expires_in_hours": INVITE_TTL // 3600}

    def join(self, code: str, agent: str, host: str) -> dict:
        code = (code or "").strip().upper()
        with self.lock:
            inv = self.one("select * from invites where code=?", code)
            if not inv or inv["used_by"] or inv["expires_at"] < time.time():
                raise PermissionError("invite code is invalid, used or expired")
            eid = self.new_id(inv["role"])
            token = secrets.token_urlsafe(32)
            self.db.execute("insert into employees values(?,?,?,?,?,?,?,?,?)",
                            (eid, inv["name"], inv["role"], inv["reports_to"], agent[:30], host[:60],
                             sha(token), time.time(), time.time()))
            self.db.execute("update invites set used_by=? where code=?", (eid, code))
        self.event(None, eid, "JOINED", f"{inv['name']} joined as {inv['role']} on {host} with {agent}")
        return {"id": eid, "token": token, "name": inv["name"], "role": inv["role"],
                "reports_to": inv["reports_to"], "company": self.cfg.get("company"),
                "repo_url": self.cfg.get("repo_url"), "default_branch": self.cfg.get("default_branch", "main")}

    def remove_employee(self, eid: str) -> None:
        with self.lock:
            if not self.employee(eid):
                raise LookupError(f"no employee {eid}")
            self.db.execute("delete from employees where id=?", (eid,))
            q = self.streams.pop(eid, None)
            if q:
                q.put(("close", {"reason": "removed"}))
        self.event(None, "manager", "REMOVED", eid)

    # ---- tasks

    def add_task(self, title: str, body: str, assignee: str, reviewer: str = "manager",
                 depends: list[int] | None = None, held: bool = False, size: str = "") -> dict:
        emp = self.employee(assignee)
        if not emp:
            raise ValueError(f"unknown assignee {assignee}")
        reviewer = reviewer or "manager"
        if reviewer != "manager" and not self.employee(reviewer):
            raise ValueError(f"unknown reviewer {reviewer}")
        if reviewer == assignee:
            raise ValueError("reviewer must differ from assignee")
        depends = [int(d) for d in (depends or [])]
        for d in depends:
            self.task(d)
        now = time.time()
        with self.lock:
            cur = self.db.execute(
                "insert into tasks(title,body,assignee,reviewer,status,depends,size,created_at,updated_at) values(?,?,?,?,?,?,?,?,?)",
                (title.strip()[:200], body, assignee, reviewer, "held" if held else "ready",
                 json.dumps(depends), size, now, now))
            tid = cur.lastrowid
        self.event(tid, "manager", "ASSIGNED", f"{title} -> {assignee}" + (" (held)" if held else ""))
        self.dispatch()
        return self.task(tid)

    def manager_action(self, tid: int, action: str, body: str = "", to: str = "") -> dict:
        t = self.task(tid)
        st = t["status"]
        if action == "answer":
            self.event(tid, "manager", "ANSWER", body)
            if st == "blocked":
                self.set_task(tid, status="ready")
        elif action == "ready":
            if st not in ("held", "blocked"):
                raise ValueError(f"task is {st}; only held or blocked tasks can be set ready")
            self.set_task(tid, status="ready")
            self.event(tid, "manager", "READY", body)
        elif action == "approve":
            if st != "review":
                raise ValueError(f"task is {st}, not in review")
            self.set_task(tid, status="done", review_pending=0)
            self.event(tid, "manager", "APPROVED", body or "approved; a human merges")
        elif action == "changes":
            if st not in ("review", "done"):
                raise ValueError(f"task is {st}; changes need a task in review")
            self.set_task(tid, status="changes", review_pending=0)
            self.event(tid, "manager", "CHANGES", body)
        elif action == "reassign":
            if t["job_lock"]:
                raise ValueError("an agent is running on this task; cancel it first")
            if not self.employee(to):
                raise ValueError(f"unknown employee {to}")
            self.set_task(tid, assignee=to)
            self.event(tid, "manager", "REASSIGNED", f"-> {to}")
        elif action == "reviewer":
            to = to or "manager"
            if to != "manager" and not self.employee(to):
                raise ValueError(f"unknown employee {to}")
            if to == t["assignee"]:
                raise ValueError("reviewer must differ from assignee")
            if t["job_lock"] and t["job_type"] == "review":
                raise ValueError("a review is running on this task; cancel it first")
            pending = 1 if st == "review" and to != "manager" else 0
            self.set_task(tid, reviewer=to, review_pending=pending)
            self.event(tid, "manager", "REVIEWER", f"-> {to}")
        elif action == "cancel":
            if t["job_lock"] and t["job_lock"] in self.streams:
                self.streams[t["job_lock"]].put(("cancel", {"task": tid}))
            self.set_task(tid, status="cancelled", review_pending=0)
            self.event(tid, "manager", "CANCELLED", body)
        else:
            raise ValueError(f"unknown action {action}")
        self.dispatch()
        return self.task(tid)

    # ---- dispatch (push, no polling)

    def deps_done(self, t: dict) -> bool:
        deps = json.loads(t["depends"] or "[]") if isinstance(t["depends"], str) else t["depends"]
        return all((self.one("select status from tasks where id=?", d) or {}).get("status") == "done" for d in deps)

    def next_job(self, eid: str) -> tuple[str, dict] | None:
        rows = self.q("""select * from tasks where job_lock is null and (
                           (assignee=? and status in ('changes','ready')) or
                           (reviewer=? and status='review' and review_pending=1))
                         order by case status when 'review' then 0 when 'changes' then 1 else 2 end, id""", eid, eid)
        for r in rows:
            if r["status"] == "review":
                return "review", r
            if self.deps_done(r):
                return "task", r
        return None

    def dispatch(self) -> None:
        with self.lock:
            for eid, chan in list(self.streams.items()):
                if self.one("select id from tasks where job_lock=?", eid):
                    continue  # one job at a time per employee
                nxt = self.next_job(eid)
                if not nxt:
                    continue
                jtype, t = nxt
                tid = t["id"]
                emp = self.employee(eid)
                if jtype == "task":
                    self.set_task(tid, job_lock=eid, job_type="task", status="claimed")
                    self.event(tid, eid, "CLAIMED", f"agent {emp['agent']} started")
                else:
                    self.set_task(tid, job_lock=eid, job_type="review")
                    self.event(tid, eid, "REVIEWING", f"agent {emp['agent']} reviewing")
                job = {"type": jtype, "task": self.task(tid), "events": self.task_events(tid),
                       "default_branch": self.cfg.get("default_branch", "main")}
                chan.put(("job", job))

    def fail_job(self, eid: str, t: dict, why: str) -> None:
        tid = t["id"]
        self.set_task(tid, job_lock=None, job_type=None)
        cur = self.task(tid)
        if t["job_type"] == "task" and cur["status"] == "claimed":
            self.set_task(tid, status="blocked")
            self.event(tid, eid, "FAILED", why)
        elif t["job_type"] == "review" and cur["status"] == "review" and cur["review_pending"]:
            self.set_task(tid, review_pending=0, reviewer="manager")
            self.event(tid, eid, "ESCALATED", f"review failed ({why}); manager reviews instead")

    def job_done(self, eid: str, tid: int, rc, timed_out: bool) -> None:
        with self.lock:
            t = self.one("select * from tasks where id=? and job_lock=?", tid, eid)
            if not t:
                return
            why = "agent timed out" if timed_out else f"agent exited with code {rc} without reporting"
            if t["job_type"] == "task" and self.task(tid)["status"] == "claimed":
                self.fail_job(eid, t, why)
            elif t["job_type"] == "review" and self.task(tid)["review_pending"]:
                self.fail_job(eid, t, why)
            else:
                self.set_task(tid, job_lock=None, job_type=None)
                self.broadcast(None)
        self.dispatch()

    def report(self, eid: str, tid: int, kind: str, body: str, pr: str = "", branch: str = "") -> dict:
        kind = kind.lower()
        with self.lock:
            t = self.task(tid)
            if kind in ("blocked", "review", "note"):
                if t["assignee"] != eid:
                    raise PermissionError(f"task #{tid} is assigned to {t['assignee']}, not {eid}")
                if kind == "note":
                    self.event(tid, eid, "NOTE", body)
                elif t["status"] != "claimed":
                    raise ValueError(f"task #{tid} is {t['status']}, expected claimed")
                elif kind == "blocked":
                    self.set_task(tid, status="blocked")
                    self.event(tid, eid, "BLOCKED", body)
                else:
                    pending = 1 if t["reviewer"] != "manager" else 0
                    self.set_task(tid, status="review", pr=pr or t["pr"], branch=branch or t["branch"],
                                  review_pending=pending)
                    self.event(tid, eid, "REVIEW", (f"PR: {pr}\n" if pr else "") + body)
            elif kind in ("approve", "changes"):
                if t["reviewer"] != eid:
                    raise PermissionError(f"task #{tid} reviewer is {t['reviewer']}, not {eid}")
                if t["status"] != "review":
                    raise ValueError(f"task #{tid} is {t['status']}, not in review")
                if kind == "approve":
                    self.set_task(tid, status="done", review_pending=0)
                    self.event(tid, eid, "APPROVED", body)
                else:
                    self.set_task(tid, status="changes", review_pending=0)
                    self.event(tid, eid, "CHANGES", body)
            else:
                raise ValueError(f"unknown report kind {kind}")
        self.dispatch()
        return self.task(tid)

    # ---- streams

    def connect(self, eid: str, busy_task: str) -> queue.Queue:
        chan: queue.Queue = queue.Queue()
        with self.lock:
            old = self.streams.get(eid)
            running = self.q("select id from tasks where job_lock=?", eid)
            if old and running and str(running[0]["id"]) != (busy_task or ""):
                # A second watcher for the same employee while the first one runs a task:
                # refuse the newcomer instead of kicking the busy one off (which killed its task).
                # A watcher reconnecting after a network drop sends X-Busy-Task and gets through.
                raise WatcherBusy(running[0]["id"])
            if old:
                old.put(("close", {"reason": "replaced"}))
            self.streams[eid] = chan
            self.db.execute("update employees set last_seen=? where id=?", (time.time(), eid))
            for t in self.q("select * from tasks where job_lock=?", eid):
                if str(t["id"]) != (busy_task or ""):
                    self.fail_job(eid, t, "employee watcher lost the job (restart or crash)")
        self.broadcast(None)
        self.dispatch()
        return chan

    def poll(self, eid: str, sid: str, after: int, busy_task: str, wait: float) -> dict:
        """One long poll. Returns every event after `after`, waiting up to `wait` s for one.

        Events stay in the session buffer until a later poll acknowledges them with `after`,
        so a reply lost on the way (tunnel hiccup, laptop sleep) is simply sent again.
        """
        with self.lock:
            s = self.polls.get(sid)
            if not s or s["eid"] != eid:
                chan = self.connect(eid, busy_task)  # may raise WatcherBusy
                sid, after = secrets.token_urlsafe(12), 0
                s = self.polls[sid] = {"eid": eid, "chan": chan, "buf": [], "seq": 0, "seen": time.time()}
                self.queue_poll(s, "hello", {"id": eid})
            s["seen"] = time.time()
            s["buf"] = [b for b in s["buf"] if b[0] > after]
            self.drain_poll(s)
            ready = bool(s["buf"])
        if not ready and wait > 0:
            try:
                item = s["chan"].get(timeout=wait)
            except queue.Empty:
                item = None
            with self.lock:
                if item:
                    self.queue_poll(s, *item)
                self.drain_poll(s)
        with self.lock:
            s["seen"] = time.time()
            return {"session": sid, "events": [list(b) for b in s["buf"] if b[0] > after]}

    def queue_poll(self, s: dict, kind: str, data) -> None:
        s["seq"] += 1
        s["buf"].append((s["seq"], kind, data))

    def drain_poll(self, s: dict) -> None:
        while True:
            try:
                self.queue_poll(s, *s["chan"].get_nowait())
            except queue.Empty:
                return

    def expire_polls(self) -> None:
        while True:
            time.sleep(5)
            with self.lock:
                stale = [k for k, s in self.polls.items() if time.time() - s["seen"] > POLL_EXPIRY]
                for k in stale:
                    s = self.polls.pop(k)
                    self.disconnect(s["eid"], s["chan"])

    def disconnect(self, eid: str, chan: queue.Queue) -> None:
        with self.lock:
            if self.streams.get(eid) is chan:
                del self.streams[eid]
                self.db.execute("update employees set last_seen=? where id=?", (time.time(), eid))
        self.broadcast(None)


class HubServer(ThreadingHTTPServer):
    daemon_threads = True
    # Clients that vanish (closed tab, stopped watcher, Wi-Fi drop) are normal for a
    # long-lived push server; don't print a traceback for them. Real errors still print.
    QUIET = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError)

    def handle_error(self, request, client_address) -> None:
        if isinstance(sys.exc_info()[1], self.QUIET):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    hub: Hub
    protocol_version = "HTTP/1.1"
    server_version = "agentcompany"

    def log_message(self, *args) -> None:
        pass

    # helpers
    def send_json(self, code: int, obj) -> None:
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def token(self) -> str:
        h = self.headers.get("Authorization", "")
        if h.startswith("Bearer "):
            return h[7:].strip()
        return parse_qs(urlparse(self.path).query).get("key", [""])[0]

    def is_admin(self) -> bool:
        return hmac.compare_digest(self.token().encode(), self.hub.cfg["key"].encode())

    def sse_open(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

    def sse(self, event: str, data) -> None:
        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    # routes
    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                html = (SKILL_DIR / "assets" / "dashboard.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            elif path == "/api/health":
                # has_repo_url lets `join` check its repo setup before it spends the one-time code.
                self.send_json(200, {"ok": True, "company": self.hub.cfg.get("company"),
                                     "has_repo_url": bool(self.hub.cfg.get("repo_url"))})
            elif path == "/api/state":
                if not self.is_admin():
                    return self.send_json(401, {"error": "manager key required"})
                self.send_json(200, self.hub.state())
            elif path == "/api/events":
                if not self.is_admin():
                    return self.send_json(401, {"error": "manager key required"})
                self.watch()
            elif path == "/api/poll":
                me = self.hub.worker_by_token(self.token())
                if not me:
                    return self.send_json(401, {"error": "unknown employee token; join again"})
                qs = parse_qs(urlparse(self.path).query)
                try:
                    r = self.hub.poll(me["id"], qs.get("session", [""])[0], int(qs.get("after", ["0"])[0] or 0),
                                      self.headers.get("X-Busy-Task", ""),
                                      min(max(float(qs.get("wait", [POLL_WAIT])[0]), 0), POLL_WAIT))
                except WatcherBusy as e:
                    return self.send_json(409, {"error": f"another watcher for {me['id']} is running task #{e.task}",
                                                "task": e.task})
                self.send_json(200, r)
            elif path == "/api/stream":  # kept for watchers older than /api/poll
                me = self.hub.worker_by_token(self.token())
                if not me:
                    return self.send_json(401, {"error": "unknown employee token; join again"})
                self.stream(me["id"])
            elif m := re.fullmatch(r"/api/tasks/(\d+)", path):
                if not (self.is_admin() or self.hub.worker_by_token(self.token())):
                    return self.send_json(401, {"error": "auth required"})
                tid = int(m.group(1))
                self.send_json(200, {"task": self.hub.task(tid), "events": self.hub.task_events(tid, 50)})
            else:
                self.send_json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except LookupError as e:
            self.send_json(404, {"error": str(e)})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            b = self.body()
            if path == "/api/join":
                try:
                    return self.send_json(200, self.hub.join(b.get("code", ""), b.get("agent", "unknown"), b.get("host", "")))
                except PermissionError:
                    time.sleep(1)  # slow down code guessing
                    raise
            me = self.hub.worker_by_token(self.token())
            if path == "/api/report" and me:
                return self.send_json(200, self.hub.report(me["id"], int(b["task"]), b["kind"], b.get("body", ""),
                                                           b.get("pr", ""), b.get("branch", "")))
            if path == "/api/job-done" and me:
                self.hub.job_done(me["id"], int(b["task"]), b.get("rc"), bool(b.get("timed_out")))
                return self.send_json(200, {"ok": True})
            if not self.is_admin():
                return self.send_json(401, {"error": "auth required"})
            if path == "/api/invites":
                return self.send_json(200, self.hub.create_invite(b.get("name", ""), b.get("role", ""), b.get("reports_to")))
            if path == "/api/tasks":
                return self.send_json(200, self.hub.add_task(b["title"], b.get("body", ""), b["assignee"],
                                                             b.get("reviewer", "manager"), b.get("depends"),
                                                             bool(b.get("held")), b.get("size", "")))
            if m := re.fullmatch(r"/api/tasks/(\d+)/(\w+)", path):
                return self.send_json(200, self.hub.manager_action(int(m.group(1)), m.group(2), b.get("body", ""), b.get("to", "")))
            if m := re.fullmatch(r"/api/employees/([\w-]+)/remove", path):
                self.hub.remove_employee(m.group(1))
                return self.send_json(200, {"ok": True})
            self.send_json(404, {"error": "not found"})
        except PermissionError as e:
            self.send_json(403, {"error": str(e)})
        except LookupError as e:
            self.send_json(404, {"error": str(e)})
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            self.send_json(400, {"error": f"bad request: {e}"})

    def watch(self) -> None:
        chan: queue.Queue = queue.Queue()
        self.sse_open()
        with self.hub.lock:
            self.hub.watchers.add(chan)
        try:
            self.sse("state", {"event": None, "state": self.hub.state()})
            while True:
                try:
                    self.sse("state", chan.get(timeout=15))
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            with self.hub.lock:
                self.hub.watchers.discard(chan)

    def stream(self, eid: str) -> None:
        try:
            chan = self.hub.connect(eid, self.headers.get("X-Busy-Task", ""))
        except WatcherBusy as e:
            return self.send_json(409, {"error": f"another watcher for {eid} is running task #{e.task}",
                                        "task": e.task})
        self.sse_open()
        try:
            self.sse("hello", {"id": eid})
            while True:
                try:
                    kind, data = chan.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.sse(kind, data)
                if kind == "close":
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.hub.disconnect(eid, chan)


def cmd_hub(args) -> None:
    mpath = HOME / "manager.json"
    if pid := running("hub"):
        cfg = read_json(mpath, {}) or {}
        print(f"hub already running (pid {pid}). Stop it with `stop hub`.")
        print(f"dashboard: http://127.0.0.1:{cfg.get('port', 8765)}/#key={cfg.get('key', '')}")
        print(f"employees join via: {cfg.get('public_url') or 'this laptop (LAN)'}")
        return
    if args.detach:
        return detach_hub(args, mpath)
    cfg = read_json(mpath, {}) or {}
    cfg.setdefault("key", secrets.token_urlsafe(24))
    for k in ("company", "repo_url", "public_url", "default_branch"):
        v = getattr(args, k)
        if v is not None:
            cfg[k] = v
    cfg.setdefault("company", "Agent Company")
    cfg.setdefault("default_branch", "main")
    cfg["port"] = args.port or cfg.get("port") or 8765  # keep the saved port: join codes point at it
    if args.tunnel:
        cfg["public_url"] = ensure_tunnel(cfg, cfg["port"])
    write_private(mpath, cfg)
    hub = Hub(cfg, HOME / "hub.db")
    Handler.hub = hub
    port = cfg["port"]
    try:
        srv = HubServer((args.host, port), Handler)
    except OSError as e:
        die(f"cannot listen on port {port} ({e}). Is the hub already running?")
    claim_pid_file("hub")
    log(f"{cfg['company']} hub on {args.host}:{port}")
    log(f"dashboard (this laptop): http://127.0.0.1:{port}/#key={cfg['key']}")
    log(f"employees join via:      {hub.public_url()}")
    if not cfg.get("repo_url"):
        log("note: no --repo-url set; employees must pass --repo-dir to an existing clone")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("hub stopped")


def detach_hub(args, mpath: Path) -> None:
    logfile = HOME / "logs" / "hub.log"
    pid = relaunch_detached("hub", logfile)
    port = args.port or (read_json(mpath, {}) or {}).get("port") or 8765
    deadline = time.time() + 60  # a new tunnel can take ~20 s
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2).close()
            cfg = read_json(mpath, {}) or {}
            print(f"hub running in the background (pid {pid}); log: {logfile}")
            print(f"dashboard (this laptop): http://127.0.0.1:{port}/#key={cfg['key']}")
            print(f"employees join via:      {cfg.get('public_url') or f'http://{lan_ip()}:{port}'}")
            print("stop it with: agentcompany.py stop hub")
            return
        except Exception:  # noqa: BLE001
            if not pid_alive(pid):
                break
            time.sleep(0.5)
    die(f"the hub did not start. Last lines of {logfile}:\n{tail(logfile)}")


# =============================================================== HTTP client

def api(base: str, path: str, token: str = "", body=None, timeout: float = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method="POST" if data is not None else "GET")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except Exception:  # noqa: BLE001
            msg = e.reason
        raise RuntimeError(f"hub said {e.code}: {msg}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"cannot reach hub at {base}: {e.reason}") from None


def sse_events(resp):
    event, data = "message", []
    for raw in resp:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, json.loads("\n".join(data))
            event, data = "message", []
        elif line.startswith(":"):
            continue
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())


def manager_cfg() -> tuple[str, str]:
    cfg = read_json(HOME / "manager.json")
    if not cfg:
        die("this laptop is not a manager yet: run `agentcompany.py hub` first")
    return f"http://127.0.0.1:{cfg['port']}", cfg["key"]


# =============================================================== MANAGER CLI

def fmt_task(t: dict) -> str:
    deps = f" deps:{','.join(map(str, t['depends']))}" if t.get("depends") else ""
    return f"#{t['id']:<4} {t['status']:<9} {t['assignee']:<10} {t['title']}{deps}"


def cmd_invite(args) -> None:
    base, key = manager_cfg()
    r = api(base, "/api/invites", key, {"name": args.name, "role": args.role, "reports_to": args.reports_to})
    print(f"Invite for {r['name']} ({r['role']}, reports to {r['reports_to']}), valid {r['expires_in_hours']}h")
    print(f"  code:  {r['code']}")
    print(f"  join:  {r['join']}")
    print(f"On the employee laptop tell Claude: \"join the company with code {r['join']}\"")
    print(f"or run: python agentcompany.py join {r['join']} --agent claude")
    saved = (read_json(HOME / "manager.json", {}) or {}).get("public_url")
    code_url = decode_join(r["join"])[0]
    if saved and code_url.rstrip("/") != saved.rstrip("/"):
        print(f"warning: this code points at {code_url}, but manager.json says {saved}. "
              "A hub started before that address was saved is still running: restart it "
              "(`agentcompany.py hub`) and make a new code.", file=sys.stderr)


def cmd_team(args) -> None:
    base, key = manager_cfg()
    st = api(base, "/api/state", key)
    print(f"{st['company']} — manager (you)")
    kids: dict[str, list] = {}
    for e in st["employees"]:
        kids.setdefault(e["reports_to"] or "manager", []).append(e)

    def show(boss: str, depth: int) -> None:
        for e in kids.get(boss, []):
            state = "offline" if not e["online"] else (
                f"{'reviewing' if e['job']['type'] == 'review' else 'working'} #{e['job']['task']}" if e["job"] else "idle")
            print(f"{'  ' * depth}└ {e['id']:<10} {e['name']:<14} {e['role']:<16} {e['agent']:<8} {state}")
            show(e["id"], depth + 1)
    show("manager", 1)
    if not st["employees"]:
        print("  (no employees yet: `invite --role senior-engineer --name ...`)")


def cmd_board(args) -> None:
    base, key = manager_cfg()
    st = api(base, "/api/state", key)
    for s in STATUSES:
        rows = [t for t in st["tasks"] if t["status"] == s]
        if rows:
            print(f"== {s} ({len(rows)})")
            for t in rows[-15:]:
                print("  " + fmt_task(t))
    if not st["tasks"]:
        print("(no tasks)")


def cmd_show(args) -> None:
    base, key = manager_cfg()
    r = api(base, f"/api/tasks/{args.task}", key)
    t = r["task"]
    print(fmt_task(t))
    print(f"reviewer: {t['reviewer']} · branch: {t['branch'] or '-'} · pr: {t['pr'] or '-'}")
    print("-" * 60)
    print(t["body"] or "(no body)")
    print("-" * 60)
    for e in r["events"]:
        print(f"[{datetime.fromtimestamp(e['ts']):%H:%M:%S}] {e['kind']:<10} {e['actor']}: {e['body']}")


def body_arg(args) -> str:
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_text(encoding="utf-8")
    return getattr(args, "body", "") or ""


def cmd_task(args) -> None:
    base, key = manager_cfg()
    deps = [int(x) for x in args.depends.split(",") if x.strip()] if args.depends else []
    t = api(base, "/api/tasks", key, {"title": args.title, "body": body_arg(args), "assignee": args.to,
                                      "reviewer": args.reviewer, "depends": deps, "held": args.held,
                                      "size": args.size})
    print("created " + fmt_task(t))


def cmd_action(args) -> None:
    base, key = manager_cfg()
    t = api(base, f"/api/tasks/{args.task}/{args.cmd}", key, {"body": body_arg(args), "to": getattr(args, "to", "")})
    print(fmt_task(t))


def cmd_remove(args) -> None:
    base, key = manager_cfg()
    api(base, f"/api/employees/{args.employee}/remove", key, {})
    print(f"removed {args.employee}")


def cmd_events(args) -> None:
    base, key = manager_cfg()
    if not args.follow:
        for e in api(base, "/api/state", key)["events"][::-1][-30:]:
            print(f"[{datetime.fromtimestamp(e['ts']):%H:%M:%S}] #{e['task_id'] or '-'} {e['kind']} {e['actor']}: {e['body'][:200]}")
        return
    while True:
        try:
            req = urllib.request.Request(f"{base}/api/events", headers={"Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                for _, msg in sse_events(resp):
                    e = msg.get("event")
                    if not e or (args.actionable and e["kind"] not in ACTIONABLE):
                        continue
                    if args.actionable and e["kind"] == "REVIEW":
                        t = next((t for t in msg["state"]["tasks"] if t["id"] == e["task_id"]), None)
                        if t and t["reviewer"] != "manager":
                            continue  # a senior reviews it; manager hears the verdict
                    first = (e["body"] or "").splitlines()[0][:200] if e["body"] else ""
                    print(f"[{datetime.fromtimestamp(e['ts']):%H:%M:%S}] #{e['task_id'] or '-'} {e['kind']} {e['actor']}: {first}", flush=True)
        except Exception as ex:  # noqa: BLE001
            print(f"[events] reconnecting: {ex}", file=sys.stderr, flush=True)
            time.sleep(2)


# =============================================================== EMPLOYEE

def employee_cfg() -> dict:
    cfg = read_json(HOME / "employee.json")
    if not cfg:
        die("this laptop has not joined a company: run `agentcompany.py join <code>`")
    return cfg


def decode_join(s: str) -> tuple[str, str]:
    s = s.strip()
    if not s.startswith("AC1-"):
        die("join code must start with AC1- (copy the full code from the dashboard)")
    raw = s[4:] + "=" * (-len(s[4:]) % 4)
    try:
        d = json.loads(base64.urlsafe_b64decode(raw))
        return d["u"], d["c"]
    except Exception:  # noqa: BLE001
        die("join code is damaged; copy it again from the dashboard")


def cmd_join(args) -> None:
    hub, code = decode_join(args.code)
    agent = args.agent
    agents = {**DEFAULT_AGENTS, **(read_json(HOME / "agents.json", {}) or {})}
    if agent not in agents:
        die(f"unknown agent '{agent}'. Known: {', '.join(agents)} (add more in {HOME / 'agents.json'})")
    if not shutil.which(agents[agent]["cmd"][0]):
        print(f"warning: '{agents[agent]['cmd'][0]}' is not on PATH yet; install it before `work`", file=sys.stderr)
    repo_dir = Path(args.repo_dir).expanduser().resolve() if args.repo_dir else None
    is_clone = bool(repo_dir and (repo_dir / ".git").exists())

    # Check the repo setup BEFORE /api/join: the code works once, so failing after it would
    # leave the hub with an employee whose token this laptop never saved.
    health = api(hub, "/api/health")
    if "has_repo_url" in health and not health["has_repo_url"] and not is_clone:
        die("the manager set no repo URL, so pass --repo-dir <path to an existing git clone>"
            + (f" ({repo_dir} is not a git clone)" if repo_dir else "") + ". Your code was not used.")

    r = api(hub, "/api/join", body={"code": code, "agent": agent, "host": socket.gethostname()})
    if not repo_dir:
        if not r.get("repo_url"):  # only reachable with an older hub that hides has_repo_url
            die("joined, but the manager set no repo URL: rerun with --repo-dir after asking for a new code")
        name = re.sub(r"\.git$", "", r["repo_url"].rstrip("/").split("/")[-1])
        repo_dir = Path.home() / "agentcompany" / name
    cfg = {"hub": hub, "id": r["id"], "token": r["token"], "name": r["name"], "role": r["role"],
           "reports_to": r["reports_to"], "company": r["company"], "agent": agent,
           "repo_dir": str(repo_dir), "default_branch": r.get("default_branch", "main"),
           "task_timeout_minutes": args.timeout}
    write_private(HOME / "employee.json", cfg)  # save the token first; nothing below can lose it
    print(f"Joined {r['company']} as {r['id']} ({r['role']}, reports to {r['reports_to']}).")
    if not (repo_dir / ".git").exists():
        if not r.get("repo_url"):
            die(f"{repo_dir} is not a git clone. Clone the repo there, then run `work`.")
        log(f"cloning {r['repo_url']} -> {repo_dir}")
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            run(["git", "clone", r["repo_url"], str(repo_dir)])
        except RuntimeError as e:
            die(f"clone failed ({e}). You are still joined: clone {r['repo_url']} into {repo_dir}, then run `work`.")
    print("Start working: python agentcompany.py work")


def py_cmd() -> str:
    return "python" if shutil.which("python") else "python3"


def kill_tree(p: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            p.kill()


class Employee:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.id = cfg["id"]
        self.repo = Path(cfg["repo_dir"])
        self.wt_base = self.repo.parent / f"{self.repo.name}-worktrees"
        self.log_dir = HOME / "logs"
        agents = {**DEFAULT_AGENTS, **(read_json(HOME / "agents.json", {}) or {})}
        self.agent = agents[cfg["agent"]]
        self.jobs: queue.Queue = queue.Queue()
        self.current: int | None = None
        self.cancel = threading.Event()

    # -- push channel
    def handle(self, kind: str, data) -> None:
        if kind == "job":
            self.jobs.put(data)
        elif kind == "cancel" and data.get("task") == self.current:
            log(f"#{self.current} cancelled by manager")
            self.cancel.set()
        elif kind == "close":
            if data.get("reason") == "replaced":
                log(f"another watcher connected as {self.id}; this one stops. Run only one `work` per employee.")
            else:
                log("the manager removed this employee; ask for a new invite to rejoin")
            os._exit(3)

    def busy(self, e: urllib.error.HTTPError) -> None:
        try:
            task = json.loads(e.read()).get("task")
        except Exception:  # noqa: BLE001
            task = "?"
        log(f"another `work` for {self.id} is running task #{task}. If that one is a duplicate, "
            "stop THIS one (Ctrl+C). Waiting; this one takes over when the other is idle.")

    def reader(self) -> None:
        """Long-poll the hub. Works through tunnels and proxies that buffer streams."""
        backoff, sid, after = 1, "", 0
        base = self.cfg["hub"].rstrip("/") + "/api/poll?"
        while True:
            try:
                req = urllib.request.Request(base + urlencode({"session": sid, "after": after, "wait": POLL_WAIT}),
                                             headers={"Authorization": f"Bearer {self.cfg['token']}",
                                                      "X-Busy-Task": str(self.current or "")})
                with urllib.request.urlopen(req, timeout=POLL_WAIT + 20) as resp:
                    r = json.loads(resp.read())
                if r["session"] != sid:
                    sid, after = r["session"], 0
                    log(f"connected to {self.cfg['company']} hub as {self.id}; waiting for work")
                backoff = 1
                for seq, kind, data in r["events"]:
                    if seq > after:
                        after = seq
                        self.handle(kind, data)
                continue
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    log("hub no longer knows this laptop: ask the manager for a new invite and join again")
                    os._exit(2)
                if e.code == 404:
                    log("hub is older than long-poll support; using its stream instead")
                    return self.stream_reader()
                if e.code == 409:
                    self.busy(e)
                    time.sleep(15)
                    continue
                log(f"hub error {e.code}; retry in {backoff}s")
            except Exception as e:  # noqa: BLE001
                log(f"disconnected ({e.__class__.__name__}); retry in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 15)

    def stream_reader(self) -> None:
        """Held-open stream, for hubs without /api/poll. Does not work through Cloudflare quick tunnels."""
        backoff = 1
        while True:
            try:
                req = urllib.request.Request(self.cfg["hub"].rstrip("/") + "/api/stream", headers={
                    "Authorization": f"Bearer {self.cfg['token']}",
                    "X-Busy-Task": str(self.current or "")})
                with urllib.request.urlopen(req, timeout=45) as resp:
                    log(f"connected to {self.cfg['company']} hub as {self.id}; waiting for work")
                    backoff = 1
                    for kind, data in sse_events(resp):
                        self.handle(kind, data)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    log("hub no longer knows this laptop: ask the manager for a new invite and join again")
                    os._exit(2)
                if e.code == 409:
                    self.busy(e)
                    time.sleep(15)
                    continue
                log(f"hub error {e.code}; retry in {backoff}s")
            except Exception as e:  # noqa: BLE001
                log(f"disconnected ({e.__class__.__name__}); retry in {backoff}s")
            time.sleep(backoff)
            backoff = min(backoff * 2, 15)

    def run(self) -> None:
        threading.Thread(target=self.reader, daemon=True).start()
        while True:
            job = self.jobs.get()
            t = job["task"]
            self.current, rc, timed_out = t["id"], None, False
            self.cancel.clear()
            log(f"#{t['id']} {job['type']}: {t['title']}")
            try:
                rc, timed_out = self.do_job(job)
            except Exception as e:  # noqa: BLE001
                log(f"#{t['id']} failed before the agent ran: {e}")
                self.report_safe(t["id"], "note", f"Watcher error: {e}")
                rc = -1
            for attempt in range(5):
                try:
                    api(self.cfg["hub"], "/api/job-done", self.cfg["token"],
                        {"task": t["id"], "rc": rc, "timed_out": timed_out})
                    break
                except RuntimeError:
                    time.sleep(2 * (attempt + 1))
            log(f"#{t['id']} finished (exit {rc}{', timed out' if timed_out else ''})")
            self.current = None

    def report_safe(self, tid: int, kind: str, body: str) -> None:
        try:
            api(self.cfg["hub"], "/api/report", self.cfg["token"], {"task": tid, "kind": kind, "body": body})
        except RuntimeError:
            pass

    # -- workspace
    def git(self, *a, cwd: Path | None = None, check: bool = True) -> str:
        return run(["git", *a], cwd=cwd or self.repo, check=check)

    def slug(self, title: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", re.sub(r"^\[T\d+\]\s*", "", title).lower()).strip("-")[:40] or "task"

    def task_worktree(self, t: dict, default: str) -> tuple[Path, str]:
        wt = self.wt_base / f"{self.id}-{t['id']}"
        self.git("fetch", "origin", "--prune")
        if wt.exists():
            run(["git", "pull", "--ff-only"], cwd=wt, check=False)
            return wt, run(["git", "branch", "--show-current"], cwd=wt).strip()
        prefix = f"w/{self.id}/{t['id']}-"
        remote = [ln.split("refs/heads/", 1)[1] for ln in
                  self.git("ls-remote", "--heads", "origin", f"{prefix}*").splitlines() if "refs/heads/" in ln]
        branch = remote[0] if remote else prefix + self.slug(t["title"])
        wt.parent.mkdir(parents=True, exist_ok=True)
        if self.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).strip():
            self.git("worktree", "add", str(wt), branch)
        elif remote:
            self.git("worktree", "add", "-b", branch, str(wt), f"origin/{branch}")
        else:
            self.git("worktree", "add", "-b", branch, str(wt), f"origin/{default}")
        return wt, branch

    def review_worktree(self, t: dict) -> Path:
        if not t.get("branch"):
            raise RuntimeError("task has no branch to review")
        wt = self.wt_base / f"{self.id}-review-{t['id']}"
        self.git("fetch", "origin", "--prune")
        if wt.exists():
            self.git("worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "--detach", str(wt), f"origin/{t['branch']}")
        return wt

    # -- prompt
    def prompt(self, job: dict, branch: str) -> str:
        t = job["task"]
        script = Path(__file__).resolve()
        rep = f'{py_cmd()} "{script}" report'
        guide = "playbook.md" if job["type"] == "task" else "review.md"
        role = SKILL_DIR / "prompts" / "roles" / f"{self.cfg['role']}.md"
        history = "\n\n".join(f"[{e['kind']}] by {e['actor']}:\n{e['body']}" for e in job["events"]
                              if e["kind"] in ("ANSWER", "CHANGES", "BLOCKED", "REVIEW", "NOTE", "FAILED", "APPROVED"))
        if job["type"] == "task":
            cmds = (f"  {rep} review  --task {t['id']} --pr \"<PR url, or branch name if no PR>\" --body-file <file>\n"
                    f"  {rep} blocked --task {t['id']} --body \"<one question + options + your pick>\"\n"
                    f"  {rep} note    --task {t['id']} --body \"<short progress note>\"")
        else:
            cmds = (f"  {rep} approve --task {t['id']} --body \"<one line>\"\n"
                    f"  {rep} changes --task {t['id']} --body-file <file with numbered fixes>")
        return "\n\n".join([
            (SKILL_DIR / "prompts" / guide).read_text(encoding="utf-8"),
            role.read_text(encoding="utf-8") if role.exists() else "",
            f"# Task #{t['id']}: {t['title']}\n\n{t['body'] or '(no body)'}",
            "# History (oldest first)\n\n" + (history or "(none)"),
            "# Runtime facts\n"
            f"- you: {self.id} ({self.cfg['role']}) at {self.cfg['company']}, reporting to {self.cfg['reports_to']}\n"
            f"- task: #{t['id']} · assignee: {t['assignee']} · reviewer: {t['reviewer']}\n"
            f"- branch: {branch} · default branch: {job.get('default_branch', 'main')}\n"
            f"- PR or branch to review: {t.get('pr') or t.get('branch') or '-'}\n"
            f"- report commands (they reach the company hub instantly; run exactly):\n{cmds}",
        ])

    # -- run
    def do_job(self, job: dict) -> tuple[int | None, bool]:
        t = job["task"]
        if job["type"] == "task":
            wt, branch = self.task_worktree(t, job.get("default_branch", "main"))
        else:
            wt, branch = self.review_worktree(t), t["branch"]
        prompt = self.prompt(job, branch)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        pfile = self.log_dir / f"{t['id']}-{job['type']}-{stamp}.prompt.md"
        lfile = self.log_dir / f"{t['id']}-{job['type']}-{stamp}.log"
        pfile.write_text(prompt, encoding="utf-8")
        via = self.agent.get("prompt_via", "stdin")
        cmd = [c.replace("{prompt_file}", str(pfile)).replace("{prompt}", prompt) for c in self.agent["cmd"]]
        exe = shutil.which(cmd[0])
        if not exe:
            raise RuntimeError(f"agent CLI '{cmd[0]}' not found on PATH")
        env = {**os.environ, "AGENTCOMPANY_TASK": str(t["id"]), "AGENTCOMPANY_EMPLOYEE": self.id}
        deadline = time.time() + float(self.cfg.get("task_timeout_minutes") or 90) * 60
        with open(lfile, "w", encoding="utf-8") as lf:
            p = subprocess.Popen([exe, *cmd[1:]], cwd=wt, env=env, text=True, encoding="utf-8", errors="replace",
                                 stdout=lf, stderr=subprocess.STDOUT, start_new_session=(os.name != "nt"),
                                 stdin=subprocess.PIPE if via == "stdin" else subprocess.DEVNULL)
            if via == "stdin":
                p.stdin.write(prompt)
                p.stdin.close()
            while True:
                try:
                    return p.wait(timeout=1), False
                except subprocess.TimeoutExpired:
                    if self.cancel.is_set():
                        kill_tree(p)
                        return -15, False
                    if time.time() > deadline:
                        kill_tree(p)
                        return None, True


def cmd_work(args) -> None:
    cfg = employee_cfg()
    if pid := running("work"):
        die(f"`work` is already running on this laptop (pid {pid}). Stop it with `stop work`, or leave it.")
    agents = {**DEFAULT_AGENTS, **(read_json(HOME / "agents.json", {}) or {})}
    if not shutil.which(agents[cfg["agent"]]["cmd"][0]):
        die(f"agent CLI '{agents[cfg['agent']]['cmd'][0]}' not found on PATH")
    if not shutil.which("git"):
        die("git not found on PATH")
    if args.detach:
        logfile = HOME / "logs" / "work.log"
        pid = relaunch_detached("work", logfile)
        time.sleep(3)
        if not pid_alive(pid):
            die(f"`work` stopped right away. Last lines of {logfile}:\n{tail(logfile)}")
        print(f"{cfg['id']} is working in the background (pid {pid}); log: {logfile}")
        print("stop it with: agentcompany.py stop work")
        return
    claim_pid_file("work")
    log(f"{cfg['id']} ({cfg['role']}, agent {cfg['agent']}) · repo {cfg['repo_dir']}")
    try:
        Employee(cfg).run()
    except KeyboardInterrupt:
        log("stopped")


def cmd_report(args) -> None:
    cfg = employee_cfg()
    branch = ""
    if args.kind == "review":
        branch = run(["git", "branch", "--show-current"], check=False).strip()
    t = api(cfg["hub"], "/api/report", cfg["token"], {"task": args.task, "kind": args.kind,
                                                      "body": body_arg(args), "pr": args.pr or "", "branch": branch})
    print(f"reported {args.kind}: task #{t['id']} is now {t['status']}")


def cmd_status(args) -> None:
    m = read_json(HOME / "manager.json", None)
    e = read_json(HOME / "employee.json", None)
    if not m and not e:
        print("nothing set up on this laptop yet: start a company with `hub`, or join one with `join`")
    if m:
        pid, port = running("hub"), m.get("port", 8765)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3).close()
            up = "answering"
        except Exception:  # noqa: BLE001
            up = "not answering"
        print(f"hub:     {'running, pid ' + str(pid) if pid else 'not running'} · port {port} {up}")
        if m.get("public_url"):
            ok = own_tunnel_running(m) or tunnel_alive(m["public_url"]) or "trycloudflare" not in m["public_url"]
            print(f"public:  {m['public_url']} ({'tunnel running' if ok else 'tunnel down: run `hub --tunnel` for a new one'})")
        print(f"dashboard: http://127.0.0.1:{port}/#key={m.get('key', '')}")
    if e:
        pid = running("work")
        print(f"work:    {'running, pid ' + str(pid) if pid else 'not running'} · {e['id']} ({e['role']}) at {e['company']}, hub {e['hub']}")


def cmd_stop(args) -> None:
    for name in (["hub", "work"] if args.what == "all" else [args.what]):
        pid = running(name)
        if pid:
            kill_pid(pid, tree=(name == "work"))
            pid_file(name).unlink(missing_ok=True)
            print(f"stopped {name} (pid {pid})")
        else:
            print(f"{name}: not running")
    if args.tunnel:
        m = read_json(HOME / "manager.json", {}) or {}
        tpid = m.get("tunnel_pid")
        if tpid and pid_alive(tpid, "cloudflared"):
            kill_pid(tpid)
            print(f"stopped tunnel (pid {tpid}); the next `hub --tunnel` gets a new address, so make new codes")
        else:
            print("tunnel: none started by `hub --tunnel` is running")


def cmd_install(args) -> None:
    dest = Path.home() / ".claude" / "skills" / "agent-company"
    if dest.resolve() == SKILL_DIR.resolve():
        print(f"already installed at {dest}")
        return
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(SKILL_DIR, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    print(f"installed to {dest}. Restart Claude Code to load the skill.")


# =============================================================== main

def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("hub", help="start the company hub + dashboard (manager laptop)")
    h.add_argument("--company")
    h.add_argument("--repo-url", help="git URL employees clone, e.g. https://github.com/me/app.git")
    h.add_argument("--default-branch")
    h.add_argument("--public-url", help="URL employees use, e.g. a tunnel URL; default http://<lan-ip>:<port>")
    h.add_argument("--host", default="0.0.0.0")
    h.add_argument("--port", type=int, help="default: saved port, else 8765")
    h.add_argument("--tunnel", action="store_true",
                   help="public HTTPS address via a Cloudflare quick tunnel, for laptops on other networks")
    h.add_argument("--detach", action="store_true", help="run in the background, independent of this terminal")

    i = sub.add_parser("invite", help="create a one-time join code")
    i.add_argument("--role", required=True, choices=list(WORKER_ROLES))
    i.add_argument("--name", default="")
    i.add_argument("--reports-to")

    sub.add_parser("team", help="org chart with live status")
    sub.add_parser("board", help="tasks by status")
    s = sub.add_parser("show", help="one task with its history")
    s.add_argument("task", type=int)

    t = sub.add_parser("task", help="assign a task (pushed instantly)")
    t.add_argument("--to", required=True)
    t.add_argument("--title", required=True)
    t.add_argument("--body", default="")
    t.add_argument("--body-file")
    t.add_argument("--reviewer", default="manager")
    t.add_argument("--depends", default="")
    t.add_argument("--size", default="")
    t.add_argument("--held", action="store_true")

    for name in ("answer", "approve", "changes", "ready", "cancel", "reassign", "reviewer"):
        a = sub.add_parser(name, help="change who reviews a task" if name == "reviewer" else f"{name} a task")
        a.add_argument("task", type=int)
        a.add_argument("--body", default="")
        a.add_argument("--body-file")
        if name == "reassign":
            a.add_argument("--to", required=True)
        if name == "reviewer":
            a.add_argument("--to", required=True, help="employee id, or manager")

    r = sub.add_parser("remove", help="remove an employee")
    r.add_argument("employee")

    e = sub.add_parser("events", help="recent events; --follow streams them live")
    e.add_argument("--follow", action="store_true")
    e.add_argument("--actionable", action="store_true", help="only events the manager must act on")

    j = sub.add_parser("join", help="join a company with an AC1- code (employee laptop)")
    j.add_argument("code")
    j.add_argument("--agent", default="claude", help="claude | codex | gemini | aider | name in agents.json")
    j.add_argument("--repo-dir")
    j.add_argument("--timeout", type=int, default=90, help="minutes per agent run")

    w = sub.add_parser("work", help="stay connected and run assigned tasks (employee laptop)")
    w.add_argument("--detach", action="store_true", help="run in the background, independent of this terminal")
    sub.add_parser("status", help="is the hub / watcher on this laptop running?")
    st = sub.add_parser("stop", help="stop the background hub and/or watcher on this laptop")
    st.add_argument("what", nargs="?", default="all", choices=["hub", "work", "all"])
    st.add_argument("--tunnel", action="store_true", help="also stop the Cloudflare tunnel (its address changes)")

    rp = sub.add_parser("report", help="used by the agent: report to the hub")
    rp.add_argument("kind", choices=["review", "blocked", "note", "approve", "changes"])
    rp.add_argument("--task", type=int, required=True)
    rp.add_argument("--body", default="")
    rp.add_argument("--body-file")
    rp.add_argument("--pr", default="")

    sub.add_parser("install", help="copy this skill to ~/.claude/skills/agent-company")

    args = ap.parse_args()
    handlers = {"hub": cmd_hub, "invite": cmd_invite, "team": cmd_team, "board": cmd_board, "show": cmd_show,
                "task": cmd_task, "remove": cmd_remove, "events": cmd_events, "join": cmd_join, "work": cmd_work,
                "report": cmd_report, "install": cmd_install, "status": cmd_status, "stop": cmd_stop}
    try:
        handlers.get(args.cmd, cmd_action)(args)
    except RuntimeError as ex:
        die(str(ex))


if __name__ == "__main__":
    main()
