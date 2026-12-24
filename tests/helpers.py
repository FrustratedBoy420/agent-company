"""Shared test tools. Import this first: it points agent-company at a scratch folder, never at ~/.agentcompany."""
import atexit
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix="agentcompany-test-")).resolve()
os.environ["AGENTCOMPANY_HOME"] = str(SCRATCH / "home")
atexit.register(shutil.rmtree, SCRATCH, ignore_errors=True)
ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".claude" / "skills" / "agent-company" / "scripts" / "agentcompany.py"
sys.path.insert(0, str(SCRIPT.parent))

from ac import hub as hub_mod  # noqa: E402
from ac.wire import Box, read_code  # noqa: E402

CFG = {"company": "Test Co", "company_id": "c0" * 8, "beacon_key": "ab" * 32, "key": "manager-key", "port": 8765,
       "host": "127.0.0.1", "repo_url": "https://example.invalid/app.git", "default_branch": "main"}


# What an agent-company 1.x hub left on disk.
V1 = """
create table employees(id text primary key, name text, role text, reports_to text, agent text, host text, token_hash text, joined_at real, last_seen real);
create table invites(code text primary key, name text, role text, reports_to text, expires_at real, used_by text);
create table tasks(id integer primary key autoincrement, title text, body text, assignee text, reviewer text, status text, depends text, size text,
  branch text, pr text, job_lock text, job_type text, review_pending integer default 0, created_at real, updated_at real);
create table events(id integer primary key autoincrement, ts real, task_id integer, actor text, kind text, body text);
insert into employees values('senior-1','Asha','senior-engineer','manager','claude','pc','hash',1,1);
insert into tasks(title,assignee,reviewer,status,depends,job_lock,job_type) values('Old done','senior-1','manager','done','[]',null,null);
insert into tasks(title,assignee,reviewer,status,depends,job_lock,job_type) values('Old running','senior-1','manager','claimed','[1]','senior-1','task');
insert into events(ts,task_id,actor,kind,body) values(1,2,'senior-1','CLAIMED','x');
"""


def scratch(name: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=f"{name}-", dir=SCRATCH))


def new_hub(folder=None, **cfg):
    h = hub_mod.Hub({**CFG, **cfg}, (folder or scratch("hub")) / "hub.db")
    h.set_hubs(["http://127.0.0.1:1"])
    return h


def hire(h, role="senior-engineer", name="Asha", rejoin="") -> dict:
    """Join like a real laptop: with a code. -> the hub's answer (id, key, ...)"""
    _, invite, secret, _ = read_code(h.create_invite(name, role, None, rejoin)["join"])
    box = Box(secret, "worker")
    blob = box.seal("join", {"nonce": name + rejoin, "agent": "fake", "host": "pc", "clone": True}, bind=invite.encode())
    return box.open("join", h.join(invite, blob), bind=blob[-32:])


class Laptop:
    """Speaks the sync protocol by hand, so tests can lose, repeat and delay messages."""

    def __init__(self, h, eid: str, instance="one"):
        self.h, self.id, self.instance, self.session, self.n, self.have = h, eid, instance, "", 0, []

    def message(self, **more) -> dict:
        self.n += 1
        return {"session": self.session, "n": self.n, "instance": self.instance, "have": list(self.have), "wait": 0,
                "hubs": self.h.hubs_rev, **more}

    def sync(self, **more) -> dict:
        r = self.h.sync(self.id, self.message(**more))
        while "session" in r:
            self.session = r["session"]
            r = self.h.sync(self.id, self.message(**more))
        return r

    def take(self) -> dict:
        """Get the next run and confirm it."""
        want = self.sync()["want"]
        self.have.append(want["run"])
        self.sync()
        return want

    def report(self, want: dict, kind: str, rid="", **data) -> dict:
        rid = rid or f"{self.id}-{want['run']}-{kind}-{time.time_ns()}"
        return self.sync(reports=[{"id": rid, "run": want["run"], "kind": kind, **data}])["results"][rid]

    def end(self, want: dict, outcome="exit", **data) -> dict:
        r = self.report(want, "end", outcome=outcome, **data)
        self.have.remove(want["run"])
        return r


def kinds(h, task=None) -> list:
    return [e["kind"] for e in h.q("select kind, task_id from events order by id") if task is None or e["task_id"] == task]


class FlakyProxy:
    """Sits between laptop and hub. mode: ok | down | lose_reply (the hub acts, the laptop never hears) | corrupt"""

    def __init__(self, port: int):
        self.target, self.mode, self.hits = port, "ok", 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self) -> None:
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c, self.mode), daemon=True).start()

    def serve(self, c: socket.socket, mode: str) -> None:
        self.hits += 1
        with c:
            if mode == "down":
                return
            with socket.create_connection(("127.0.0.1", self.target)) as up:
                asking = threading.Thread(target=self.pump, args=(c, up), daemon=True)
                asking.start()
                reply = b""
                while chunk := up.recv(65536):
                    reply += chunk
            if mode == "lose_reply":
                return
            if mode == "corrupt":
                reply = reply[:-40] + bytes([reply[-40] ^ 1]) + reply[-39:]
            c.sendall(reply)
            c.shutdown(socket.SHUT_WR)
            asking.join(5)  # closing while another thread reads would reset the connection on Windows

    @staticmethod
    def pump(a: socket.socket, b: socket.socket) -> None:
        try:
            while chunk := a.recv(65536):
                b.sendall(chunk)
        except OSError:
            pass


def until(check, seconds=20.0, every=0.05):
    """Wait for check() to be true and return its value. Fails loudly instead of hanging."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(every)
    raise AssertionError(f"not true within {seconds} s")
