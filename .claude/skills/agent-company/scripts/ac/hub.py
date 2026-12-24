"""The hub: task store, state machine and HTTP server (manager laptop).

Employees and hub do not exchange one-off commands that can get lost. Each `sync` compares facts: the
laptop says which runs it holds, the hub says which run it should hold. Whatever got lost before, a crash,
a dropped reply, a restart on either side, the next sync repairs.

  task  what the manager wants done
  run   one attempt at a task (or its review) by one laptop. Run ids only grow, so a report from an old,
        replaced attempt is recognised and can never overwrite newer work.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import hmac

from .base import ROLES, SKILL_DIR, VERSION, WIN, log, minutes
from .net import Rendezvous, Tunnel, local_ips
from .wire import BadSeal, Box, b64, make_code

POLL_WAIT = 25      # seconds a sync may wait at the hub for news. Proxies cut requests at about 100 s
LINK_EXPIRY = 45    # a laptop not heard from for this long counts as offline
LOST_AFTER = 600    # tell the manager when a laptop is offline this long while it holds a task
MAX_RETRIES = 2     # automatic restarts of a run that was cut off (reboot, crash, closed laptop)
SWEEP = 5
INVITE_TTL = 24 * 3600
MAX_REQUEST = 4_000_000
MAX_TEXT = 200_000
MAX_THREADS = 300   # one per connection; a company needs two per laptop

STATUSES = ["held", "ready", "claimed", "blocked", "review", "changes", "done", "cancelled"]
ACTIONABLE = {"BLOCKED", "REVIEW", "FAILED", "APPROVED", "CHANGES", "JOINED", "ESCALATED", "LATE", "LOST"}
VERDICTS = {"task": ("review", "blocked"), "review": ("approve", "changes")}
ACTIVE = "state in ('offered','running')"

SCHEMA = """
create table employees(id text primary key, name text, role text, reports_to text, agent text, host text,
  joined_at real, last_seen real, key blob, state text not null default 'active', version text, caps text);
create table invites(id text primary key, secret blob not null, name text, role text, reports_to text,
  rejoin text, expires_at real, used_by text, nonce text);
create table tasks(id integer primary key autoincrement, title text, body text, assignee text, reviewer text,
  status text, depends text, size text, branch text, pr text, review_pending integer not null default 0,
  retries integer not null default 0, created_at real, updated_at real);
create table runs(id integer primary key, task_id integer not null, employee text not null, type text not null,
  state text not null, offered_at real, started_at real, ended_at real, outcome text, verdict text, lost_at real);
create unique index one_run_per_employee on runs(employee) where state in ('offered','running');
create unique index one_run_per_task on runs(task_id) where state in ('offered','running');
create index runs_by_task on runs(task_id, id);
create table events(id integer primary key autoincrement, ts real, task_id integer, actor text, kind text, body text);
create index events_by_task on events(task_id, id);
create table receipts(employee text, id text, ts real, result text, primary key(employee, id))
"""


def open_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("pragma journal_mode=wal")
    db.execute("pragma synchronous=full")  # "received" is a promise: it must survive a power cut
    version = db.execute("pragma user_version").fetchone()[0]
    old = db.execute("select 1 from sqlite_master where type='table' and name='employees'").fetchone()
    if version > 2:
        raise RuntimeError(f"{path} was written by a newer agent-company. Update the skill on this laptop.")
    if version == 0:
        if old:
            backup = path.with_name(path.name + ".v1-backup")
            if not backup.exists():
                copy = sqlite3.connect(str(backup))
                db.backup(copy)
                copy.close()
        db.execute("begin immediate")
        try:
            upgrade_v1(db) if old else create(db)
            db.execute("pragma user_version=2")
            db.execute("commit")
        except BaseException:
            db.execute("rollback")
            raise
    return db


def create(db: sqlite3.Connection) -> None:
    for statement in SCHEMA.split(";\n"):
        db.execute(statement)


def upgrade_v1(db: sqlite3.Connection) -> None:
    """Keep people, tasks and history. Employees need a new code once: 1.x stored no key for them."""
    for t in ("employees", "tasks", "events"):
        db.execute(f"alter table {t} rename to v1_{t}")
    db.execute("drop table if exists invites")
    create(db)
    for t, cols in (("employees", "id,name,role,reports_to,agent,host,joined_at,last_seen"),
                    ("tasks", "id,title,body,assignee,reviewer,status,depends,size,branch,pr,review_pending,created_at,updated_at"),
                    ("events", "id,ts,task_id,actor,kind,body")):
        db.execute(f"insert into {t}({cols}) select {cols} from v1_{t}")
        db.execute(f"drop table v1_{t}")
    for r in db.execute("select id, assignee from tasks where status='claimed'").fetchall():
        db.execute("update tasks set status='ready' where id=?", (r["id"],))
        db.execute("insert into events(ts,task_id,actor,kind,body) values(?,?,'manager','RETRY',?)",
                   (time.time(), r["id"], f"hub updated to 2.0 during this run; starts again when {r['assignee']} has rejoined"))


class Link:
    """One live connection of an employee."""

    def __init__(self, session: str, instance: str):
        self.session, self.instance = session, instance
        self.seen, self.turn, self.top, self.via = time.time(), 0, 0, ""
        self.used: set = set()

    def fresh(self, n) -> bool:
        """Every message number counts once, so a recorded message cannot be sent a second time."""
        if not isinstance(n, int) or n <= self.top - 64 or n in self.used:
            return False
        self.top = max(self.top, n)
        self.used = {x for x in self.used | {n} if x > self.top - 64}
        return True


class Hub:
    def __init__(self, cfg: dict, db_path: Path):
        self.cfg, self.db = cfg, open_db(db_path)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.links: dict = {}      # employee id -> Link
        self.pending: dict = {}    # session offered but not used yet -> (employee id, time)
        self.retired: dict = {}    # session replaced by another laptop -> time
        self.version, self.closing = 0, False
        self.since = time.time()   # offline time counts from here: nobody is late right after a start
        self.hubs: list = []
        self.set_hubs(cfg.get("hubs") or [])

    # ---- storage

    def q(self, sql: str, *args) -> list:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    @contextmanager
    def tx(self):
        """All or nothing. Wakes everyone who waits for news once the change is stored."""
        with self.lock:
            if self.db.in_transaction:
                yield
                return
            self.db.execute("begin immediate")
            try:
                yield
            except BaseException:
                self.db.execute("rollback")
                raise
            self.db.execute("commit")
            self.changed()

    def changed(self) -> None:
        with self.cond:
            self.version += 1
            self.cond.notify_all()

    def event(self, tid, actor: str, kind: str, body: str = "") -> None:
        self.db.execute("insert into events(ts,task_id,actor,kind,body) values(?,?,?,?,?)",
                        (time.time(), tid, actor, kind, body))

    def set_task(self, tid: int, **f) -> None:
        f["updated_at"] = time.time()
        self.db.execute(f"update tasks set {', '.join(f'{k}=?' for k in f)} where id=?", (*f.values(), tid))

    def set_run(self, rid: int, **f) -> None:
        self.db.execute(f"update runs set {', '.join(f'{k}=?' for k in f)} where id=?", (*f.values(), rid))

    def set_hubs(self, hubs: list) -> bool:
        if hubs == self.hubs:
            return False
        self.hubs, self.hubs_rev = hubs, hashlib.sha256(json.dumps(hubs).encode()).hexdigest()[:8]
        self.changed()
        return True

    def close(self) -> None:
        with self.cond:
            if self.closing:
                return
            self.closing = True
            self.cond.notify_all()
            self.db.execute("pragma wal_checkpoint(truncate)")
            self.db.close()

    # ---- reads

    def task(self, tid: int) -> dict:
        t = self.one("select * from tasks where id=?", tid)
        if not t:
            raise LookupError(f"no task #{tid}")
        t["depends"] = json.loads(t["depends"] or "[]")
        return t

    def task_events(self, tid: int, limit: int = 14, width: int = MAX_TEXT) -> list:
        return self.q("select id,ts,task_id,actor,kind,substr(body,1,?) as body from events where task_id=? order by id desc limit ?",
                      width, tid, limit)[::-1]

    def employee(self, eid: str) -> dict | None:
        return self.one("select * from employees where id=? and state='active'", eid)

    def need(self, eid: str) -> dict:
        e = self.employee(eid)
        if not e:
            raise ValueError(f"unknown employee {eid}")
        return e

    def active_run(self, eid: str) -> dict | None:
        return self.one(f"select * from runs where employee=? and {ACTIVE}", eid)

    def online(self, eid: str) -> bool:
        link = self.links.get(eid)
        return bool(link) and time.time() - link.seen < LINK_EXPIRY

    def state(self) -> dict:
        with self.lock:
            emps = self.q("select id,name,role,reports_to,agent,host,joined_at,last_seen,version,caps,key is null as needs_code "
                          "from employees where state='active' order by joined_at")
            for e in emps:
                e["online"], e["caps"] = self.online(e["id"]), json.loads(e["caps"] or "{}")
                e["via"] = self.links[e["id"]].via if e["online"] else ""
                e["job"] = self.one(f"select r.task_id as task, t.title, r.type, r.state, coalesce(r.started_at, r.offered_at) as since "
                                    f"from runs r join tasks t on t.id=r.task_id where r.employee=? and r.{ACTIVE}", e["id"])
            tasks = self.q("select id,title,assignee,reviewer,status,depends,size,branch,pr,retries,created_at,updated_at "
                           "from tasks where status!='cancelled' order by id")
            for t in tasks:
                t["depends"] = json.loads(t["depends"] or "[]")
            return {"company": self.cfg.get("company", "Agent Company"), "now": time.time(), "version": VERSION,
                    "employees": emps, "tasks": tasks,
                    "events": self.q("select id,ts,task_id,actor,kind,substr(body,1,1500) as body from events order by id desc limit 80"),
                    "roles": list(ROLES), "hubs": self.hubs}

    # ---- people

    def create_invite(self, name: str, role: str, reports_to: str | None, rejoin: str = "") -> dict:
        if not self.hubs:
            raise ValueError("the hub has no address yet; try again in a few seconds")
        if self.cfg.get("tunnel") and not self.cfg.get("tunnel_url"):
            raise ValueError("the tunnel is not up yet, so a code would only work on this network. Try again in a few seconds, "
                             "or restart the hub with --no-tunnel")
        if rejoin:
            e = self.need(rejoin)
            name, role, reports_to = e["name"], e["role"], e["reports_to"]
        if role not in ROLES:
            raise ValueError(f"role must be one of {', '.join(ROLES)}")
        name = clean(name, 60) or role
        if not reports_to:
            senior = self.one("select id from employees where role='senior-engineer' and state='active' order by joined_at")
            reports_to = senior["id"] if role == "junior-engineer" and senior else "manager"
        if reports_to != "manager":
            self.need(reports_to)
        iid, secret = secrets.token_hex(4), secrets.token_bytes(16)
        with self.tx():
            self.db.execute("insert into invites(id,secret,name,role,reports_to,rejoin,expires_at) values(?,?,?,?,?,?,?)",
                            (iid, secret, name, role, reports_to, rejoin or None, time.time() + INVITE_TTL))
            self.event(None, "manager", "INVITED", f"new code for {rejoin}" if rejoin else f"{name} as {role} (reports to {reports_to})")
        return {"join": make_code(self.cfg["company_id"], iid, secret, self.hubs), "hubs": self.hubs, "role": role, "name": name,
                "reports_to": reports_to, "rejoin": rejoin, "expires_in_hours": INVITE_TTL // 3600}

    def join(self, iid: str, blob: bytes) -> bytes:
        """The request proves knowledge of the code; the reply carries the new key, sealed with the code."""
        with self.lock:
            inv = self.one("select * from invites where id=? and expires_at>?", iid, time.time())
            if not inv:
                raise PermissionError("this code is invalid, used or expired")
            box = Box(inv["secret"], "hub")
            m = box.open("join", blob, bind=iid.encode())
            if inv["used_by"] and inv["nonce"] != m["nonce"]:
                raise PermissionError("this code is invalid, used or expired")
            if inv["used_by"]:  # the same laptop asks again: our first reply got lost
                emp = self.need(inv["used_by"])
            elif not self.cfg.get("repo_url") and not m.get("clone"):
                return box.seal("join", {"error": "the manager set no repo URL, so pass --repo-dir <path to an existing git "
                                                  "clone>. Your code was not used."}, bind=blob[-32:])
            else:
                emp = self.enroll(inv, m)
            return box.seal("join", {
                "id": emp["id"], "key": b64(emp["key"]), "name": emp["name"], "role": emp["role"], "reports_to": emp["reports_to"],
                "company": self.cfg.get("company"), "company_id": self.cfg["company_id"], "beacon_key": self.cfg["beacon_key"],
                "repo_url": self.cfg.get("repo_url"), "default_branch": self.cfg.get("default_branch", "main"),
                "hubs": self.hubs}, bind=blob[-32:])

    def enroll(self, inv: dict, m: dict) -> dict:
        now, agent, host = time.time(), clean(m.get("agent"), 30), clean(m.get("host"), 60)
        with self.tx():
            eid, key = inv["rejoin"], secrets.token_bytes(32)
            if eid:
                self.need(eid)
                self.db.execute("update employees set key=?, agent=?, host=?, last_seen=? where id=?", (key, agent, host, now, eid))
                self.links.pop(eid, None)
            else:
                n = 1
                while self.one("select 1 from employees where id=?", f"{ROLES[inv['role']]}-{n}"):
                    n += 1  # ids of removed employees are never used again
                eid = f"{ROLES[inv['role']]}-{n}"
                self.db.execute("insert into employees(id,name,role,reports_to,agent,host,joined_at,last_seen,key) values(?,?,?,?,?,?,?,?,?)",
                                (eid, inv["name"], inv["role"], inv["reports_to"], agent, host, now, now, key))
            self.db.execute("update invites set used_by=?, nonce=? where id=?", (eid, m["nonce"], inv["id"]))
            self.event(None, eid, "JOINED", f"{inv['name']} {'rejoined' if inv['rejoin'] else 'joined'} as {inv['role']} on {host} with {agent}")
        return self.need(eid)

    def remove_employee(self, eid: str) -> dict:
        with self.tx():
            self.need(eid)
            run = self.active_run(eid)
            if run:
                self.end(run, "superseded")
                t = self.task(run["task_id"])
                if t["status"] == "claimed":
                    self.set_task(t["id"], status="blocked")
                    self.event(t["id"], "manager", "FAILED", f"{eid} was removed while working on this; reassign it")
            self.db.execute("update employees set state='removed' where id=?", (eid,))
            self.db.execute("update tasks set reviewer='manager', review_pending=0 where reviewer=?", (eid,))
            self.db.execute("update employees set reports_to='manager' where reports_to=?", (eid,))
            self.event(None, "manager", "REMOVED", eid)
        left = self.q("select id from tasks where assignee=? and status in ('held','ready','blocked','changes')", eid)
        return {"ok": True, "reassign": [t["id"] for t in left]}

    # ---- manager's actions

    def add_task(self, title: str, body: str, assignee: str, reviewer: str = "manager", depends=None,
                 held: bool = False, size: str = "") -> dict:
        reviewer = reviewer or "manager"
        emp = self.need(assignee)
        if reviewer != "manager":
            self.need(reviewer)
        if reviewer == assignee:
            raise ValueError("reviewer must differ from assignee")
        depends = [self.task(int(d))["id"] for d in depends or []]
        now, title = time.time(), clean(title, 200)
        with self.tx():
            tid = self.db.execute(
                "insert into tasks(title,body,assignee,reviewer,status,depends,size,created_at,updated_at) values(?,?,?,?,?,?,?,?,?)",
                (title, body[:MAX_TEXT], assignee, reviewer, "held" if held else "ready", json.dumps(depends), size, now, now)).lastrowid
            self.event(tid, "manager", "ASSIGNED", f"{title} -> {assignee}" + (" (held)" if held else ""))
        t = self.task(tid)
        caps = json.loads(emp["caps"] or "{}")
        if caps.get("workflow") is False and re.search(r"\.github/workflows|github actions?\b", f"{title}\n{body}", re.I):
            t["warning"] = (f"{assignee}'s GitHub login may not push workflow files. "
                            "On that laptop run: gh auth refresh -s workflow")
        return t

    def act(self, tid: int, action: str, body: str = "", to: str = "") -> dict:
        with self.tx():
            t, body = self.task(tid), body[:MAX_TEXT]
            st, run = t["status"], self.one(f"select * from runs where task_id=? and {ACTIVE}", tid)
            if action == "answer":
                self.event(tid, "manager", "ANSWER", body)
                if st == "blocked":
                    self.set_task(tid, status="ready", retries=0)
            elif action == "ready":
                if st not in ("held", "blocked"):
                    raise ValueError(f"task is {st}; only held or blocked tasks can be set ready")
                self.set_task(tid, status="ready", retries=0)
                self.event(tid, "manager", "READY", body)
            elif action in ("approve", "changes"):
                ok = ("review",) if action == "approve" else ("review", "done")
                if st not in ok:
                    raise ValueError(f"task is {st}, not in review")
                if run and run["type"] == "review":
                    self.end(run, "superseded")  # the manager decided; the senior's review is not needed
                self.set_task(tid, status="done" if action == "approve" else "changes", review_pending=0, retries=0)
                self.event(tid, "manager", "APPROVED" if action == "approve" else "CHANGES",
                           body or ("approved; a human merges" if action == "approve" else ""))
            elif action == "reassign":
                self.need(to)
                if to == t["assignee"]:
                    raise ValueError(f"task is already assigned to {to}")
                if run and (run["type"] == "task" or t["reviewer"] == to):
                    self.end(run, "superseded")
                self.set_task(tid, assignee=to, retries=0, **({"status": "ready"} if st == "claimed" else {}),
                              **({"reviewer": "manager", "review_pending": 0} if t["reviewer"] == to else {}))
                self.event(tid, "manager", "REASSIGNED", f"{t['assignee']} -> {to}")
            elif action == "reviewer":
                to = to or "manager"
                if to != "manager":
                    self.need(to)
                if to == t["assignee"]:
                    raise ValueError("reviewer must differ from assignee")
                if run and run["type"] == "review":
                    self.end(run, "superseded")
                self.set_task(tid, reviewer=to, review_pending=int(st == "review" and to != "manager"))
                self.event(tid, "manager", "REVIEWER", f"-> {to}")
            elif action == "cancel":
                if run:
                    self.end(run, "superseded")
                self.set_task(tid, status="cancelled", review_pending=0)
                self.event(tid, "manager", "CANCELLED", body)
                stuck = [f"#{w['id']}" for w in self.q("select id, depends from tasks where status in ('held','ready')")
                         if tid in json.loads(w["depends"] or "[]")]
                if stuck:
                    return {**self.task(tid), "warning": f"{', '.join(stuck)} waited for this task and will never start now; cancel or recreate"}
            else:
                raise ValueError(f"unknown action {action}")
        return self.task(tid)

    # ---- runs

    def next_job(self, eid: str) -> tuple | None:
        for t in self.q(f"""select * from tasks where id not in (select task_id from runs where {ACTIVE}) and (
                              (assignee=? and status in ('changes','ready')) or
                              (reviewer=? and status='review' and review_pending=1))
                            order by case status when 'review' then 0 when 'changes' then 1 else 2 end, id""", eid, eid):
            if t["status"] == "review":
                return "review", t
            if all((self.one("select status from tasks where id=?", d) or {}).get("status") == "done"
                   for d in json.loads(t["depends"] or "[]")):
                return "task", t
        return None

    def offer(self, eid: str) -> dict | None:
        """Create the next run for an idle employee, if there is work."""
        job = self.next_job(eid)
        if not job:
            return None
        kind, t = job
        with self.tx():
            # Built from the clock, so ids keep growing even after hub.db was restored from a backup.
            rid = max(self.one("select coalesce(max(id),0) as m from runs")["m"] + 1, int(time.time() * 1000))
            self.db.execute("insert into runs(id,task_id,employee,type,state,offered_at) values(?,?,?,?,'offered',?)",
                            (rid, t["id"], eid, kind, time.time()))
            if kind == "task":
                self.set_task(t["id"], status="claimed")
        return self.one("select * from runs where id=?", rid)

    def end(self, run: dict, outcome: str) -> None:
        self.set_run(run["id"], state="ended", ended_at=time.time(), outcome=outcome)

    def receive(self, eid: str, r: dict) -> dict:
        """Handle one report exactly once. The laptop repeats it until it has our answer."""
        rid = str(r.get("id") or "")[:64]
        with self.tx():
            old = self.one("select result from receipts where employee=? and id=?", eid, rid)
            if old:
                return json.loads(old["result"])
            try:
                res = self.apply(eid, r)
            except (LookupError, PermissionError, ValueError, KeyError, TypeError) as e:
                res = {"ok": False, "why": str(e) or type(e).__name__}
            self.db.execute("insert into receipts values(?,?,?,?)", (eid, rid, time.time(), json.dumps(res)))
        return res

    def apply(self, eid: str, r: dict) -> dict:
        kind, body = str(r["kind"]), str(r.get("body") or "")[:MAX_TEXT]
        run = self.one("select * from runs where id=? and employee=?", int(r["run"]), eid)
        if not run:
            raise PermissionError("the hub does not know this run")
        t = self.task(run["task_id"])
        tid, st = t["id"], t["status"]
        if kind == "end":
            self.run_ended(run, t, r)
            return {"ok": True, "status": self.task(tid)["status"]}
        if kind == "note":
            self.event(tid, eid, "NOTE", body)
            return {"ok": True, "status": st}
        if kind not in VERDICTS[run["type"]]:
            raise ValueError(f"a {run['type']} run cannot report `{kind}`")
        if run["verdict"]:
            self.event(tid, eid, "NOTE", f"({kind}, after it already reported {run['verdict']})\n{body}")
            return {"ok": True, "status": st}
        newest = self.one("select max(id) as m from runs where task_id=?", tid)["m"] == run["id"]
        # `blocked` and `ready` count too: the hub may have given up on this run while the laptop was unreachable.
        if run["type"] == "task":
            wanted = newest and t["assignee"] == eid and st in ("claimed", "ready", "blocked")
        else:
            wanted = newest and t["reviewer"] == eid and st == "review"
        if not wanted:
            self.event(tid, eid, "NOTE" if st == "cancelled" else "LATE", f"`{kind}` came in after the task moved on (now {st}, {t['assignee']}). Nothing changed.\n{body}")
            return {"ok": False, "why": f"task #{tid} moved on without this run (now {st}); the manager sees your report as a note"}
        self.set_run(run["id"], verdict=kind)
        if kind == "blocked":
            self.set_task(tid, status="blocked", retries=0)
            self.event(tid, eid, "BLOCKED", body)
        elif kind == "review":
            pr, branch = clean(r.get("pr"), 300), clean(r.get("branch"), 200)
            self.set_task(tid, status="review", pr=pr or t["pr"], branch=branch or t["branch"], retries=0,
                          review_pending=int(t["reviewer"] != "manager"))
            self.event(tid, eid, "REVIEW", (f"PR: {pr}\n" if pr else "") + body)
        else:
            self.set_task(tid, status="done" if kind == "approve" else "changes", review_pending=0, retries=0)
            self.event(tid, eid, "APPROVED" if kind == "approve" else "CHANGES", body)
        return {"ok": True, "status": self.task(tid)["status"]}

    def run_ended(self, run: dict, t: dict, r: dict) -> None:
        if run["state"] == "ended":
            return
        tid, eid, outcome = t["id"], run["employee"], str(r.get("outcome") or "exit")
        self.end(run, outcome)
        open_task = run["type"] == "task" and t["status"] == "claimed"
        open_review = run["type"] == "review" and t["status"] == "review" and t["review_pending"]
        if run["verdict"] or not (open_task or open_review):
            return
        why = clean(r.get("detail"), 500) or f"agent ended ({outcome}) without reporting"
        if outcome == "interrupted" and t["retries"] < MAX_RETRIES:
            self.set_task(tid, retries=t["retries"] + 1, **({"status": "ready"} if open_task else {}))
            self.event(tid, eid, "RETRY", f"{why}; it starts again on the same branch ({t['retries'] + 1} of {MAX_RETRIES})")
            return
        last = str(r.get("tail") or "").strip()[-2000:]
        if open_task:
            self.set_task(tid, status="blocked")
            self.event(tid, eid, "FAILED", why + (f"\nLast output:\n{last}" if last else ""))
        else:
            self.set_task(tid, review_pending=0, reviewer="manager")
            self.event(tid, eid, "ESCALATED", f"review failed ({why}); you review instead" + (f"\nLast output:\n{last}" if last else ""))

    # ---- sync with a laptop

    def sync(self, eid: str, m: dict) -> dict:
        """One round: take the laptop's reports and facts, answer with what it should do now.

        Waits up to m['wait'] seconds when there is nothing to say. Needs a session: the hub picks it, so an
        old recorded message cannot pass, and until it comes back in a new message nothing has any effect.
        """
        session, have = str(m.get("session") or ""), {int(x) for x in (m.get("have") or [])[:20]}
        with self.cond:
            if not self.employee(eid):
                return {"notice": "removed"}
            link = self.links.get(eid)
            if session in self.retired:
                return {"notice": "replaced"}
            if not link or link.session != session:
                if self.pending.get(session, ("",))[0] != eid:
                    return {"session": self.new_session(eid)}
                link = self.take_over(eid, link, session, str(m.get("instance")), have)
                if isinstance(link, int):
                    return {"notice": "standby", "task": link}
            if not link.fresh(m.get("n")):
                return {"again": True}
            self.heard_from(eid, link, m)
            if m.get("bye"):
                del self.links[eid]
                self.changed()
                return {}
            results = {str(r.get("id")): self.receive(eid, r) for r in (m.get("reports") or [])[:50]}
            ended = {int(r["run"]) for r in m.get("reports") or [] if r.get("kind") == "end"}
            wait = min(max(float(m.get("wait") or 0), 0), POLL_WAIT)
            if wait:
                link.turn += 1  # a newer long poll sends the older one home
                self.cond.notify_all()
            turn, deadline = link.turn, time.monotonic() + wait
            while True:
                if self.closing:
                    return {"results": results}
                if self.links.get(eid) is not link:
                    return {"results": results, "again": True}
                if not self.employee(eid):
                    return {"results": results, "notice": "removed"}
                out = self.view(eid, have, ended)
                if m.get("hubs") != self.hubs_rev:
                    out.update(hubs=self.hubs, hubs_rev=self.hubs_rev)
                if results:
                    out["results"] = results
                left = deadline - time.monotonic()
                if out or left <= 0 or link.turn != turn:
                    return out
                self.cond.wait(left)

    def view(self, eid: str, have: set, ended: set) -> dict:
        """What this laptop should do, compared with the runs it says it holds."""
        run, out = self.active_run(eid) or self.offer(eid), {}
        if run and run["id"] in have and run["state"] == "offered":
            with self.tx():
                self.set_run(run["id"], state="running", started_at=time.time())
                self.event(run["task_id"], eid, "CLAIMED" if run["type"] == "task" else "REVIEWING",
                           f"agent {self.employee(eid)['agent']} started")
        if run and run["id"] not in have:
            again = self.one("select 1 from events where task_id=? and kind='CLAIMED'", run["task_id"])
            out["want"] = {"run": run["id"], "type": run["type"], "again": bool(again), "task": self.task(run["task_id"]),
                           "events": self.task_events(run["task_id"], width=20_000), "default_branch": self.cfg.get("default_branch", "main")}
        stop = [x for x in have - ended if not run or x != run["id"]]
        if stop:
            out["stop"] = stop
        return out

    def new_session(self, eid: str) -> str:
        now = time.time()
        self.pending = {s: p for s, p in self.pending.items() if now - p[1] < 120}
        session = secrets.token_urlsafe(12)
        self.pending[session] = (eid, now)
        return session

    def take_over(self, eid: str, old: Link | None, session: str, instance: str, have: set):
        """-> the new Link, or the task number that keeps another live laptop busy."""
        run = self.active_run(eid)
        if old and old.instance != instance and self.online(eid):
            if run and run["state"] == "running" and run["id"] not in have:
                self.pending[session] = (eid, time.time())
                return run["task_id"]
            self.retired[old.session] = time.time()
        del self.pending[session]
        self.links[eid] = link = Link(session, instance)
        self.db.execute("delete from invites where used_by=?", (eid,))  # it has its key; the code is spent
        if run and run["lost_at"]:
            with self.tx():
                self.set_run(run["id"], lost_at=None)
                self.event(run["task_id"], eid, "RESUMED", "laptop is back" + (" and still has the task" if run["id"] in have else ""))
        self.changed()
        return link

    def heard_from(self, eid: str, link: Link, m: dict) -> None:
        now, link.via = time.time(), clean(m.get("via"), 120)
        stale, link.seen = now - link.seen > 20, now
        if m.get("version"):  # sent with the first message of a session
            caps = m["caps"] if isinstance(m.get("caps"), dict) else {}
            self.db.execute("update employees set version=?, caps=?, last_seen=? where id=?",
                            (clean(m["version"], 20), json.dumps({k: bool(caps[k]) for k in ("agent", "gh", "workflow") if k in caps}), now, eid))
        elif stale:
            self.db.execute("update employees set last_seen=? where id=?", (now, eid))

    # ---- housekeeping

    def sweep(self) -> None:
        now = time.time()
        with self.lock:
            for eid, link in list(self.links.items()):
                if now - link.seen >= LINK_EXPIRY:
                    del self.links[eid]
                    self.db.execute("update employees set last_seen=? where id=?", (link.seen, eid))
                    self.changed()
            for r in self.q(f"select r.*, e.last_seen from runs r join employees e on e.id=r.employee where r.{ACTIVE} and r.lost_at is null"):
                gone = now - max(r["last_seen"] or 0, self.since)
                if r["employee"] not in self.links and gone > LOST_AFTER:
                    with self.tx():
                        self.set_run(r["id"], lost_at=now)
                        self.event(r["task_id"], r["employee"], "LOST",
                                   f"laptop offline for {minutes(gone)} while it holds this task. It keeps the task and reports when it "
                                   "is back. To move the task now: reassign")
            self.retired = {s: t for s, t in self.retired.items() if now - t < 3600}
            self.db.execute("delete from invites where expires_at<?", (now,))
            self.db.execute("delete from receipts where ts<?", (now - 30 * 86400,))

    def sweep_forever(self) -> None:
        last = time.time()
        while not self.closing:
            time.sleep(SWEEP)
            now = time.time()
            if now - last > SWEEP + 25:  # this laptop slept; give everyone time to come back
                self.since = now
                with self.lock:
                    for link in self.links.values():
                        link.seen = now
            last = now
            try:
                self.sweep()
            except sqlite3.Error as e:
                if not self.closing:
                    log(f"housekeeping failed: {e}")


def clean(text, limit: int) -> str:
    """One printable line from another laptop."""
    return "".join(c if c.isprintable() else " " for c in str(text or "")).strip()[:limit]


# =============================================================== HTTP

class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    # On Windows SO_REUSEADDR would let a second hub take over the same port without an error.
    allow_reuse_address = not WIN
    QUIET = (ConnectionError, socket.timeout)  # clients that vanish are normal

    def __init__(self, address: tuple, hub: Hub):
        self.hub, self.strikes = hub, {}
        super().__init__(address, Handler)

    def server_bind(self) -> None:
        if WIN:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)  # HTTPServer would look up this laptop's name: half a minute on some Macs
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address) -> None:
        if threading.active_count() > MAX_THREADS:  # a flood from outside must not take this laptop down
            return self.shutdown_request(request)
        return super().process_request(request, client_address)

    def handle_error(self, request, client_address) -> None:
        if not isinstance(sys.exc_info()[1], self.QUIET):
            super().handle_error(request, client_address)

    def strike(self, who: str, add: int) -> bool:
        """Count failed logins per client. False: too many in the last minute."""
        now = time.monotonic()
        if len(self.strikes) > 1000:
            self.strikes = {k: v for k, v in self.strikes.items() if now - v[1] < 60}
        count, start = self.strikes.get(who, (0, now))
        if now - start >= 60:
            count, start = 0, now
        self.strikes[who] = (count + add, start)
        return count + add <= 30


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"
    server_version = "agent-company"
    sys_version = ""
    timeout = 75  # per socket read or write; ends connections that stall

    def log_message(self, *args) -> None:
        pass

    # ---- helpers

    def send(self, code: int, data: bytes, kind: str = "application/json", **headers) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, code: int, obj) -> None:
        self.send(code, json.dumps(obj).encode())

    def body(self) -> bytes:
        """The whole body, or an error. An unread rest would pass for the next request on this connection."""
        sizes = self.headers.get_all("Content-Length") or ["0"]
        if self.headers.get("Transfer-Encoding") or len(sizes) > 1 or not re.fullmatch("[0-9]{1,8}", sizes[0]) or int(sizes[0]) > MAX_REQUEST:
            raise ValueError("bad or too large request body")
        blob = self.rfile.read(int(sizes[0]))
        if len(blob) < int(sizes[0]):
            raise ConnectionError("the client left in the middle of its request")
        return blob

    def client(self) -> str:
        """Who is calling. The tunnel connects from this laptop and names the real client in a header."""
        peer = self.client_address[0]
        return self.headers.get("Cf-Connecting-Ip") or peer if peer == "127.0.0.1" else peer

    def is_local(self) -> bool:
        """From this laptop itself: not through the tunnel, and not a web page that points its own name here."""
        host, own = urlparse("//" + (self.headers.get("Host") or "")).hostname, self.connection.getsockname()[0]
        forwarded = any(self.headers.get(h) for h in ("Cf-Connecting-Ip", "X-Forwarded-For", "Forwarded"))
        return self.client_address[0] in ("127.0.0.1", own) and host in ("127.0.0.1", "localhost", own) and not forwarded

    def failed_login(self) -> None:
        if not self.is_local():  # an old dashboard tab must not lock the manager out
            self.server.strike(self.client(), 1)

    def admin(self) -> bool:
        """The manager key opens everything, so by default it only works on the manager laptop itself."""
        cfg, h = self.server.hub.cfg, self.headers.get("Authorization", "")
        if not (self.is_local() or cfg.get("remote_dashboard")):
            raise PermissionError("the dashboard only opens on the manager laptop (start the hub with --remote-dashboard to change that)")
        given = h[7:].strip() if h.startswith("Bearer ") else parse_qs(urlparse(self.path).query).get("key", [""])[0]
        if hmac.compare_digest(given.encode(), cfg["key"].encode()):
            return True
        self.failed_login()
        self.send_json(401, {"error": "manager key required"})
        return False

    def handle_request(self, route) -> None:
        # Until the request is read to its end the connection counts as broken. Otherwise somebody outside could hide
        # a second request in a body: behind the tunnel it would seem to come from this laptop itself.
        keep, self.close_connection = self.close_connection, True
        try:
            if not self.is_local() and not self.server.strike(self.client(), 0):
                return self.send_json(429, {"error": "too many failed attempts; wait a minute"})
            self.blob = self.body()
            self.close_connection = keep
            route(urlparse(self.path).path)
        except Server.QUIET:
            self.close_connection = True
        except PermissionError as e:
            self.send_json(403, {"error": str(e)})
        except LookupError as e:
            self.send_json(404, {"error": str(e).strip("'")})
        except (ValueError, KeyError, TypeError) as e:
            self.send_json(400, {"error": str(e) if isinstance(e, ValueError) else f"bad request: {e!r}"})
        except Exception:  # noqa: BLE001  keep details in hub.log, not in the answer
            if self.server.hub.closing:
                return self.send_json(503, {"error": "the hub is stopping"})
            log(f"error in {self.command} {urlparse(self.path).path}\n{traceback.format_exc()}")
            self.send_json(500, {"error": "internal error; see hub.log on the manager laptop"})

    def do_GET(self) -> None:
        self.handle_request(self.get)

    def do_POST(self) -> None:
        self.handle_request(self.post)

    # ---- routes

    def get(self, path: str) -> None:
        hub = self.server.hub
        if path == "/v2/ping":
            self.send_json(200, {"company": hub.cfg["company_id"], "protocol": 2, "version": VERSION})
        elif path in ("/", "/index.html"):
            if not (self.is_local() or hub.cfg.get("remote_dashboard")):
                raise PermissionError("the dashboard only opens on the manager laptop")
            self.send(200, (SKILL_DIR / "assets" / "dashboard.html").read_bytes(), "text/html; charset=utf-8",
                      Content_Security_Policy="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                              "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                      Referrer_Policy="no-referrer")
        elif path == "/api/state":
            if self.admin():
                self.send_json(200, hub.state())
        elif path == "/api/events":
            if self.admin():
                self.watch()
        elif re.fullmatch(r"/api/tasks/\d+", path):
            if self.admin():
                tid = int(path.rsplit("/", 1)[1])
                self.send_json(200, {"task": hub.task(tid), "events": hub.task_events(tid, 50)})
        elif path == "/api/health":  # 1.x laptops ask here before they join
            self.send_json(200, {"ok": True, "protocol": 2, "has_repo_url": True})
        elif path in ("/api/poll", "/api/stream"):  # 1.x workers: 401 makes them stop and tell their user
            self.send_json(401, {"error": "this hub needs agent-company 2; update the skill and join with a new code"})
        else:
            self.send_json(404, {"error": "not found"})

    def post(self, path: str) -> None:
        hub, blob = self.server.hub, self.blob
        if path == "/v2/sync":
            eid = self.headers.get("X-AC-Id", "")
            emp = hub.one("select key from employees where id=? and key is not null", eid)  # removed ones too: they get told
            box = Box(emp["key"], "hub") if emp else None
            try:
                m = box.open("sync", blob, bind=eid.encode()) if box else None
            except BadSeal:
                m = None
            if m is None:
                self.failed_login()
                return self.send_json(401, {"error": "unknown employee or wrong key"})
            return self.send(200, box.seal("sync", hub.sync(eid, m), bind=blob[-32:]), "application/octet-stream")
        if path.startswith("/v2/join/"):
            try:
                return self.send(200, hub.join(path[9:], blob), "application/octet-stream")
            except (BadSeal, PermissionError):
                self.failed_login()
                raise PermissionError("this code is invalid, used or expired; ask the manager for a new one") from None
        if path in ("/api/join", "/api/report", "/api/job-done"):
            return self.send_json(426, {"error": "this hub needs agent-company 2: update the skill on this laptop, then join with a new code"})
        if not self.admin():
            return None
        b = json.loads(blob or b"{}")
        if path == "/api/invites":
            return self.send_json(200, hub.create_invite(b.get("name", ""), b.get("role", ""), b.get("reports_to"), b.get("rejoin") or ""))
        if path == "/api/tasks":
            return self.send_json(200, hub.add_task(b["title"], b.get("body", ""), b["assignee"], b.get("reviewer", "manager"),
                                                    b.get("depends"), bool(b.get("held")), b.get("size", "")))
        if m := re.fullmatch(r"/api/tasks/(\d+)/(\w+)", path):
            return self.send_json(200, hub.act(int(m.group(1)), m.group(2), b.get("body", ""), b.get("to", "")))
        if m := re.fullmatch(r"/api/employees/([\w-]+)/remove", path):
            return self.send_json(200, hub.remove_employee(m.group(1)))
        if path == "/api/shutdown":
            self.send_json(200, {"ok": True})
            return threading.Thread(target=self.server.shutdown, daemon=True).start()
        return self.send_json(404, {"error": "not found"})

    def watch(self) -> None:
        """Events and state as they change. `after` (or Last-Event-ID) replays what a client missed."""
        hub, qs = self.server.hub, parse_qs(urlparse(self.path).query)
        last = self.headers.get("Last-Event-ID") or qs.get("after", [""])[0]
        newest = hub.one("select coalesce(max(id),0) as m from events")["m"]
        cursor = min(int(last), newest) if last.isdigit() else newest
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        seen, events = -1, []
        while not hub.closing:
            with hub.cond:
                if hub.version == seen and len(events) < 200:  # a full batch: there is more to catch up with
                    hub.cond.wait(15)
                fresh, seen = hub.version != seen, hub.version
                if hub.closing:
                    return
                events = hub.q("select * from events where id>? order by id limit 200", cursor)
                state = hub.state() if fresh else None
            for e in events:
                cursor = e["id"]
                self.wfile.write(f"id: {cursor}\nevent: event\ndata: {json.dumps(e)}\n\n".encode())
            self.wfile.write(f"event: state\ndata: {json.dumps(state)}\n\n".encode() if fresh else b": ping\n\n")
            self.wfile.flush()


# =============================================================== addresses

class Keeper(threading.Thread):
    """Keeps the hub reachable: watches this laptop's addresses, restarts a dead tunnel, and leaves
    the current addresses at the git remote so that employees find the hub again."""

    def __init__(self, hub: Hub, save, home: Path):
        super().__init__(daemon=True, name="keeper")
        self.hub, self.cfg, self.save, self.home = hub, hub.cfg, save, home
        self.tunnel = Tunnel(self.cfg, save)
        if not (self.cfg.get("tunnel") and self.tunnel.url()):
            self.cfg.pop("tunnel_url", None)  # left over from before a reboot
        self.next_tunnel = self.next_check = self.next_publish = 0.0
        self.tunnel_delay, self.strikes = 15, 0

    def addresses(self) -> list:
        c, port = self.cfg, self.cfg["port"]
        ips = local_ips() or ["127.0.0.1"] if c.get("host", "0.0.0.0") in ("", "0.0.0.0") else [c["host"]]
        return list(dict.fromkeys([f"http://{ip}:{port}" for ip in ips] + [u.rstrip("/") for u in (c.get("public_url"), c.get("tunnel_url")) if u]))

    def tend_tunnel(self) -> None:
        now = time.monotonic()
        if not self.cfg.get("tunnel") or now < self.next_tunnel:
            return
        if self.tunnel.url():
            if now >= self.next_check:
                self.next_check = now + 60
                self.strikes = self.strikes + 1 if self.tunnel.gone() else 0
            if self.strikes < 3:
                return
            log("Cloudflare dropped the tunnel; starting a new one")
        self.tunnel.stop()
        self.strikes = 0
        try:
            log(f"tunnel ready: {self.tunnel.start(self.cfg['port'])}")
            self.tunnel_delay = 15
        except RuntimeError as e:
            log(f"no tunnel: {e}\nThe hub works on this network meanwhile; next try in {self.tunnel_delay} s")
            self.next_tunnel, self.tunnel_delay = time.monotonic() + self.tunnel_delay, min(self.tunnel_delay * 2, 600)

    def publish(self) -> None:
        c, hubs, now = self.cfg, self.hub.hubs, time.monotonic()
        if not (c.get("rendezvous", True) and c.get("repo_url") and (c.get("tunnel_url") or c.get("public_url"))):
            return  # on a LAN only, employees find the hub by broadcast; no reason to touch the remote
        if c.get("published") == [c["repo_url"], *hubs] or now < self.next_publish:
            return
        try:
            Rendezvous(c["company_id"], bytes.fromhex(c["beacon_key"]), c["repo_url"], self.home / "rendezvous.git").publish(hubs)
            c["published"] = [c["repo_url"], *hubs]
            self.save()
            log("left the hub's addresses (sealed) at the git remote, so employees find them after a change")
        except RuntimeError as e:
            self.next_publish = now + 600
            log(f"could not leave the hub's addresses at the git remote: {e}")

    def tick(self) -> None:
        self.tend_tunnel()
        hubs = self.addresses()
        if self.hub.set_hubs(hubs):
            log(f"employees reach the hub at: {', '.join(hubs)}")
        self.publish()

    def run(self) -> None:
        while not self.hub.closing:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001  the hub must live on without its tunnel
                log(f"address check failed: {type(e).__name__}: {e}")
            time.sleep(5)
