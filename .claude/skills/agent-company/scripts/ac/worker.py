"""The worker: keeps an employee laptop connected and runs its agent on each task.

Everything that must not get lost is on disk before it counts: the run this laptop holds, the agent process
that works on it, and every report until the hub confirmed it. So the network, the hub or this process can
stop at any moment. The agent keeps working, and the next sync catches up.
"""
from __future__ import annotations

import json
import os
import random
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from .base import GIT, GIT_ENV, HOME, SCRIPT, SKILL_DIR, VERSION, WIN, alive, kill_pid, log, minutes, proc_ident, read_json, run, tail
from .hub import POLL_WAIT
from .net import DEFAULT_PORT, Rendezvous, Unreachable, discover, http_call, probe, race
from .wire import BadSeal, Box, unb64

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
MAX_BACKOFF = 15
GIT_PAUSE, MAX_GIT_PAUSE = 10, 120  # a hub needs about 10 s for a new tunnel; after that, ask the git remote less and less
HISTORY = ("ANSWER", "CHANGES", "BLOCKED", "REVIEW", "NOTE", "FAILED", "APPROVED", "RETRY", "REASSIGNED")


def known_agents() -> dict:
    return {**DEFAULT_AGENTS, **(read_json(HOME / "agents.json", {}) or {})}


# =============================================================== journal

class Journal:
    """This laptop's memory: runs it holds and reports the hub has not confirmed yet (SQLite)."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("pragma synchronous=full")
        for s in ("kv(k text primary key, v text)",
                  "runs(id integer primary key, task integer, type text, job text, state text, pid integer, ident text, "
                  "log text, started real, verdict text)",
                  "outbox(seq integer primary key autoincrement, id text unique, run integer, kind text, data text, created real, result text)"):
            self.db.execute(f"create table if not exists {s}")

    def close(self) -> None:
        self.db.close()

    def q(self, sql: str, *args) -> list:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def get(self, key: str, default=None):
        rows = self.q("select v from kv where k=?", key)
        return json.loads(rows[0]["v"]) if rows else default

    def set(self, key: str, value) -> None:
        self.q("insert or replace into kv values(?,?)", key, json.dumps(value))

    # ---- runs: accepted -> running -> ended -> (hub confirmed) deleted

    def accept(self, job: dict) -> bool:
        """False if we already have this run, or finished it: an old answer can arrive late."""
        with self.lock:
            if job["run"] <= self.get("finished", 0) or self.q("select 1 from runs where id=?", job["run"]):
                return False
            self.q("insert into runs(id,task,type,job,state) values(?,?,?,?,'accepted')",
                   job["run"], job["task"]["id"], job["type"], json.dumps(job))
            return True

    def runs(self, *states: str) -> list:
        return self.q(f"select * from runs where state in ({','.join('?' * len(states))}) order by id", *states)

    def run_of(self, task: int) -> int:
        rows = self.q("select id from runs where task=? order by id desc limit 1", task)
        return rows[0]["id"] if rows else 0

    def update(self, rid: int, **f) -> None:
        self.q(f"update runs set {', '.join(f'{k}=?' for k in f)} where id=?", *f.values(), rid)

    # ---- outbox

    def post(self, rid: int, kind: str, **data) -> str:
        """Store a report. From here on it is safe: the worker repeats it until the hub confirms."""
        oid = secrets.token_hex(12)
        with self.lock:
            self.db.execute("begin immediate")
            try:
                self.db.execute("insert into outbox(id,run,kind,data,created) values(?,?,?,?,?)",
                                (oid, rid, kind, json.dumps(data), time.time()))
                if kind == "end":
                    self.db.execute("update runs set state='ended' where id=?", (rid,))
                elif kind != "note":
                    self.db.execute("update runs set verdict=? where id=?", (kind, rid))
                self.db.execute("commit")
            except BaseException:
                self.db.execute("rollback")
                raise
        return oid

    def unsent(self, limit: int = 20, size: int = 1_000_000) -> list:
        out = []
        for r in self.q("select * from outbox where result is null order by seq limit ?", limit):
            size -= len(r["data"])
            if out and size < 0:
                break  # the rest goes with the next sync
            out.append({**json.loads(r["data"]), "id": r["id"], "run": r["run"], "kind": r["kind"]})
        return out

    def settle(self, results: dict) -> None:
        """The hub confirmed these reports, accepted or not. Only now may we forget them."""
        for oid, res in results.items():
            for r in self.q("select * from outbox where id=? and result is null", oid):
                with self.lock:
                    self.q("update outbox set result=? where id=?", json.dumps(res), oid)
                    if r["kind"] == "end":
                        self.q("delete from runs where id=?", r["run"])
                        self.set("finished", max(r["run"], self.get("finished", 0)))
                if not res.get("ok"):
                    log(f"hub did not take a `{r['kind']}` report: {res.get('why')}")
        self.q("delete from outbox where result is not null and created<?", time.time() - 86400)

    def result(self, oid: str) -> dict | None:
        rows = self.q("select result from outbox where id=?", oid)
        return json.loads(rows[0]["result"]) if rows and rows[0]["result"] else None


# =============================================================== link to the hub

class LinkDown(Exception):
    pass


class Link:
    """Sealed requests to the hub, over whichever of its addresses works right now."""

    def __init__(self, cfg: dict, journal: Journal, caps: dict | None = None):
        self.cfg, self.journal, self.caps = cfg, journal, caps or {}
        self.box, self.instance = Box(unb64(cfg["key"]), "worker"), secrets.token_hex(8)
        self.lock = threading.Lock()
        self.url, self.session, self.n = "", "", 0
        self.greeted = ""          # the session that already carried our version and capabilities
        self.fails: dict = {}      # address -> failures in a row, although it answered the ping
        self.next_git, self.git_pause = 0.0, GIT_PAUSE
        self.next_look = 0.0

    # ---- addresses

    def known(self) -> list:
        """Addresses worth trying, best first."""
        mine = read_json(HOME / "manager.json", {}) or {}
        local = [f"http://127.0.0.1:{mine['port']}"] if mine.get("company_id") == self.cfg["company_id"] else []
        return list(dict.fromkeys(local + [u for u in [self.journal.get("last_url")] if u]
                                  + (self.journal.get("hubs") or []) + self.cfg.get("hubs", [])))

    def beacon_key(self) -> bytes:
        return bytes.fromhex(self.cfg["beacon_key"])

    def ports(self) -> list:
        found = [int(m.group(1)) for u in self.known() if (m := re.fullmatch(r"http://[^/]+:(\d+)", u))]
        return list(dict.fromkeys(found + [DEFAULT_PORT]))

    def from_git(self) -> list:
        return Rendezvous(self.cfg["company_id"], self.beacon_key(), "origin", Path(self.cfg["repo_dir"])).fetch()

    def find(self) -> str:
        company = self.cfg["company_id"]

        def good(url: str) -> bool:
            return probe(url, company)

        def works(urls: list) -> str:  # an address that answers but then fails must not hide a good one
            return race([u for u in urls if self.fails.get(u, 0) < 2], good)
        url = works(self.known()) or works(discover(company, self.beacon_key(), self.ports()))
        if not url and time.monotonic() >= self.next_git:
            self.next_git, self.git_pause = time.monotonic() + self.git_pause, min(self.git_pause * 2, MAX_GIT_PAUSE)
            try:
                hubs = self.from_git()
                url = race([h for h in hubs if h not in self.known()], good)
                if url:
                    self.journal.set("hubs", hubs)
                    log("found the hub's new address at the git remote")
            except (RuntimeError, BadSeal, ValueError, KeyError):
                pass  # no record there, or no network: the next round tries again
        url = url or race([u for u in self.known() if self.fails.get(u, 0) >= 2], good)
        if not url:
            raise LinkDown("no answer from any address of the hub")
        self.journal.set("last_url", url)
        return url

    def prefer_lan(self) -> None:
        """Back home on the hub's network? Then leave the tunnel: the direct way is faster."""
        now = time.monotonic()
        if not self.url.startswith("https://") or now < self.next_look:
            return
        self.next_look = now + 600
        self.fails.clear()
        near = race([u for u in self.known() if u.startswith("http://")], lambda u: probe(u, self.cfg["company_id"], 3), timeout=4)
        if near:
            self.url = near
            self.journal.set("last_url", near)

    # ---- requests

    def call(self, wait: float = 0, **more) -> dict:
        """One sync. Opens a session first when the hub asks for it. LinkDown if the hub cannot be reached."""
        for _ in range(4):
            with self.lock:
                self.url = url = self.url or self.find()
                self.n += 1
                session, n = self.session, self.n
            reports = self.journal.unsent()
            msg = {"session": session, "n": n, "instance": self.instance, "wait": wait, "via": url,
                   "have": [r["id"] for r in self.journal.runs("accepted", "running", "ended")],
                   "hubs": self.journal.get("hubs_rev"), "reports": reports, **more}
            if session and self.greeted != session:
                msg.update(version=VERSION, caps=self.caps)
            reply = self.send(url, msg, wait + 15)
            if "session" in reply:
                with self.lock:
                    if self.session == session:  # another thread may have opened one meanwhile
                        self.session = reply["session"]
                continue
            if reply.get("again") and "results" not in reply:
                continue
            self.greeted = session
            return reply
        raise LinkDown("the hub keeps asking for a new session")

    def send(self, url: str, msg: dict, timeout: float) -> dict:
        blob = self.box.seal("sync", msg, bind=self.cfg["id"].encode())
        why, weight = "", 2
        try:
            status, body = http_call(url + "/v2/sync", blob, {"X-AC-Id": self.cfg["id"], "Content-Type": "application/octet-stream"}, timeout)
            if status == 200:
                reply = self.box.open("sync", body, bind=blob[-32:])
                self.fails.pop(url, None)
                self.next_git, self.git_pause = 0.0, GIT_PAUSE
                return reply
            why = f"{url} answered {status}"
            if status == 401:
                why += (". If this stays so, this laptop's key is no longer valid: ask the manager to run "
                        f"`invite --for {self.cfg['id']}`, then join with that code")
        except Unreachable as e:
            why, weight = str(e), 1
        except (BadSeal, ValueError):
            why = f"{url} answered, but not with this company's key"
        self.fails[url] = self.fails.get(url, 0) + weight
        with self.lock:
            if self.url == url:
                self.url = ""  # look for another way next time
        raise LinkDown(why)


# =============================================================== worker

class Worker:
    def __init__(self, cfg: dict, journal: Journal, link: Link):
        self.cfg, self.journal, self.link, self.id = cfg, journal, link, cfg["id"]
        self.repo = Path(cfg["repo_dir"])
        self.wt_base = self.repo.parent / f"{self.repo.name}-worktrees"
        self.agent = known_agents()[cfg["agent"]]
        self.halted: set = set()          # runs the hub took back
        self.wake, self.stopping = threading.Event(), threading.Event()
        self.ever_connected, self.exit_code = False, 0

    # ---- talking to the hub

    def handle(self, r: dict) -> None:
        j = self.journal
        j.settle(r.get("results") or {})
        if "hubs" in r:
            j.set("hubs", r["hubs"])
            j.set("hubs_rev", r["hubs_rev"])
        for rid in r.get("stop") or []:
            self.halted.add(rid)
            self.wake.set()
        if r.get("want") and j.accept(r["want"]):
            self.wake.set()
        notice = r.get("notice")
        if notice == "standby":
            log(f"another laptop is running task #{r['task']} as {self.id}. If this one is the duplicate, stop it. "
                "Waiting; this one takes over when the other is idle.")
            self.stopping.wait(20)
        elif notice in ("removed", "replaced"):
            log("the manager removed this employee; ask for a new code to join again" if notice == "removed" else
                f"another laptop connected as {self.id}; this one stops. Run only one `work` per employee.")
            self.exit_code = 3
            self.stopping.set()
            self.wake.set()

    def poll_forever(self) -> None:
        """The long poll: always one request waiting at the hub, so news arrives at once."""
        delay, down = 1.0, 0.0
        while not self.stopping.is_set():
            try:
                self.link.prefer_lan()
                r = self.link.call(wait=POLL_WAIT)
                if down or not self.ever_connected:
                    log(f"connected to {self.cfg['company']} as {self.id} via {self.link.url}"
                        + (f" after {minutes(time.time() - down)}" if down else "; waiting for work"))
                self.ever_connected, delay, down = True, 1.0, 0.0
                self.handle(r)
            except LinkDown as e:
                if not down:
                    down = time.time()
                    log(f"hub not reachable ({e}). A running task goes on; reports wait on this laptop")
                self.stopping.wait(random.uniform(delay / 2, delay))  # spread out: not all laptops at once
                delay = min(delay * 2, MAX_BACKOFF)
            except Exception:  # noqa: BLE001  this thread is the laptop's lifeline
                log(f"sync failed, trying again:\n{traceback.format_exc()}")
                self.stopping.wait(5)

    def flush_forever(self) -> None:
        """Send new reports at once instead of with the next long poll."""
        while not self.stopping.wait(0.3):
            try:
                if self.link.url and self.link.session and self.journal.unsent(1):
                    self.handle(self.link.call())
            except LinkDown:
                pass  # poll_forever looks for the hub and takes the reports along
            except Exception:  # noqa: BLE001
                log(f"sending a report failed, trying again:\n{traceback.format_exc()}")
                self.stopping.wait(5)

    # ---- main loop

    def run(self) -> int:
        for f in (self.poll_forever, self.flush_forever):
            threading.Thread(target=f, daemon=True, name=f.__name__).start()
        try:
            self.work()
        except KeyboardInterrupt:
            log("stopping")
            self.stopping.set()
            for r in self.journal.runs("running"):
                if alive(r["pid"], r["ident"]):
                    kill_pid(r["pid"])  # reported as interrupted, and started again, at the next `work`
        if self.link.url:
            try:
                self.link.call(bye=True)  # the dashboard shows `offline` at once
            except LinkDown:
                pass
        return self.exit_code

    def work(self) -> None:
        while not self.stopping.is_set():
            todo = self.journal.runs("running", "accepted")
            if not todo:
                self.wake.wait(1)
                self.wake.clear()
                self.check_stop_request()
                continue
            r = todo[0]
            try:
                self.resume(r) if r["state"] == "running" else self.start(r)
            except Exception as e:  # noqa: BLE001
                log(f"#{r['task']} failed before the agent ran: {e}")
                cut_off = isinstance(e, GitUnreachable)
                self.finish(r, "interrupted" if cut_off else "error", f"could not start the agent: {e}")

    def check_stop_request(self) -> bool:
        """`stop work` asks through the journal: works the same on every system and lets us clean up."""
        if self.journal.get("stop") == os.getpid():
            self.journal.set("stop", 0)
            self.stopping.set()
        return self.stopping.is_set()

    def finish(self, r: dict, outcome: str, detail: str = "") -> None:
        more = {}
        self.halted.discard(r["id"])
        if r.get("log") and outcome != "stopped" and not self.verdict(r):
            more["tail"] = tail(Path(r["log"]), 20)[-2000:]  # the agent's last words, for the manager
        self.journal.post(r["id"], "end", outcome=outcome, detail=detail, **more)
        log(f"#{r['task']} finished: {detail or outcome}")

    def start(self, r: dict) -> None:
        if r["id"] in self.halted:
            return self.finish(r, "stopped", "taken back by the manager before it started")
        job = json.loads(r["job"])
        t = job["task"]
        log(f"#{t['id']} {job['type']}: {t['title']}")
        if job["type"] == "task":
            wt, branch = self.task_worktree(t, job.get("default_branch", "main"), bool(job.get("again")))
        else:
            wt, branch = self.review_worktree(t), t["branch"]
        prompt = self.prompt(job, branch)
        logs, stamp = HOME / "logs", datetime.now().strftime("%Y%m%d-%H%M%S")
        logs.mkdir(parents=True, exist_ok=True)
        pfile, lfile = logs / f"{t['id']}-{job['type']}-{stamp}.prompt.md", logs / f"{t['id']}-{job['type']}-{stamp}.log"
        pfile.write_text(prompt, encoding="utf-8")
        cmd = [c.replace("{prompt_file}", str(pfile)).replace("{prompt}", prompt) for c in self.agent["cmd"]]
        exe = shutil.which(cmd[0])
        if not exe:
            raise RuntimeError(f"agent CLI '{cmd[0]}' not found on PATH")
        via_stdin = self.agent.get("prompt_via", "stdin") == "stdin"
        env = {**os.environ, **GIT_ENV, "AGENTCOMPANY_TASK": str(t["id"]), "AGENTCOMPANY_RUN": str(r["id"]),
               "AGENTCOMPANY_EMPLOYEE": self.id, "AGENTCOMPANY_HOME": str(HOME)}
        with open(lfile, "wb") as lf, open(pfile, "rb") as pf:
            # The agent reads the prompt from the file itself and writes to its own log. It needs no pipe to this
            # process, so it survives when this process stops, and the next one picks it up again.
            p = subprocess.Popen([exe, *cmd[1:]], cwd=wt, env=env, stdout=lf, stderr=subprocess.STDOUT,
                                 stdin=pf if via_stdin else subprocess.DEVNULL, start_new_session=not WIN,
                                 creationflags=0x00000200 if WIN else 0)
        r.update(pid=p.pid, ident=proc_ident(p.pid), log=str(lfile), started=time.time())
        self.journal.update(r["id"], state="running", **{k: r[k] for k in ("pid", "ident", "log", "started")})
        self.attend(r, p)

    def resume(self, r: dict) -> None:
        """This worker started again and finds a run in its journal."""
        if alive(r["pid"], r["ident"]):
            log(f"#{r['task']}: the agent is still running (pid {r['pid']}); watching it again")
            self.attend(r, None)
        elif self.verdict(r):
            self.finish(r, "exit")
        else:
            self.finish(r, "interrupted", "the laptop or its worker stopped while the agent was running")

    def attend(self, r: dict, p: subprocess.Popen | None) -> None:
        """Wait for the agent, or stop it: at the timeout, on the hub's word, or when this worker stops."""
        limit, slept, last = float(self.cfg.get("task_timeout_minutes") or 90) * 60, 0.0, time.time()
        while p.poll() is None if p else alive(r["pid"], r["ident"]):
            if r["id"] in self.halted:
                kill_pid(r["pid"])
                return self.finish(r, "stopped", "stopped: the manager took the task back")
            now = time.time()
            slept, last = slept + (now - last if now - last > 30 else 0), now  # a closed laptop is not a slow agent
            if now - r["started"] - slept > limit:
                kill_pid(r["pid"])
                return self.finish(r, "timeout", f"agent timed out after {minutes(limit)}")
            if self.check_stop_request():
                kill_pid(r["pid"])
                return None  # stays `running` in the journal: the next start reports the interruption
            self.wake.wait(0.5)
            self.wake.clear()
        if self.verdict(r):
            return self.finish(r, "exit")
        return self.finish(r, "exit", f"agent exited with code {p.returncode} without reporting" if p else "agent ended without reporting")

    def verdict(self, r: dict) -> str:
        rows = self.journal.q("select verdict from runs where id=?", r["id"])
        return rows[0]["verdict"] if rows else ""

    # ---- workspace

    def git(self, *a: str, cwd: Path | None = None, check: bool = True) -> str:
        return run([*GIT, *a], cwd=cwd or self.repo, check=check, timeout=600, env=GIT_ENV)

    def fetch(self) -> None:
        for pause in (3, 10, 30, 0):
            try:
                self.git("fetch", "origin", "--prune")
                return
            except RuntimeError as e:
                error = e
                if self.stopping.wait(pause):
                    break
        raise GitUnreachable(str(error))

    def slug(self, title: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", re.sub(r"^\[T\d+\]\s*", "", title).lower()).strip("-")[:40] or "task"

    def task_worktree(self, t: dict, default: str, again: bool) -> tuple:
        """The task's folder and branch. `again`: somebody worked on this task before, so continue that.

        Without `again`, whatever carries this task's number is left over from another company on the same
        repo, because task numbers start at 1 there too. Then take the next free name.
        """
        tid, key, prefix = t["id"], f"work:{t['id']}", f"w/{self.id}/{t['id']}-"
        first = self.wt_base / f"{self.id}-{tid}"
        self.fetch()
        self.git("worktree", "prune")
        known = Path(self.journal.get(key) or first)
        if (again or self.journal.get(key)) and (known / ".git").exists():
            self.git("pull", "--ff-only", cwd=known, check=False)
            return known, self.git("branch", "--show-current", cwd=known).strip()
        local = self.git("for-each-ref", "--format=%(refname:strip=2)", f"refs/heads/{prefix}*").split()
        pushed = self.git("for-each-ref", "--format=%(refname:strip=3)", "--sort=-committerdate",
                          f"refs/remotes/origin/w/*/{tid}-*").split()
        mine = [b for b in pushed if b.startswith(prefix)]
        wt, name, n = first, prefix + self.slug(t["title"]), 2
        while wt.exists():
            wt, n = first.with_name(f"{first.name}-{n}"), n + 1
        wt.parent.mkdir(parents=True, exist_ok=True)
        if again and local:
            branch = local[0]
            self.git("worktree", "add", str(wt), branch)
        else:
            branch, n = mine[0] if again and mine else name, 2
            while branch in local or not again and branch in pushed:
                branch, n = f"{name}-{n}", n + 1
            base = (mine or pushed or [default])[0] if again else default  # `pushed`: the previous assignee's work
            self.git("worktree", "add", "--no-track", "-b", branch, str(wt), f"origin/{base}")
        self.journal.set(key, str(wt))
        return wt, branch

    def review_worktree(self, t: dict) -> Path:
        if not t.get("branch"):
            raise RuntimeError("task has no branch to review")
        wt = self.wt_base / f"{self.id}-review-{t['id']}"
        self.fetch()
        if wt.exists():
            self.git("worktree", "remove", "--force", str(wt), check=False)
            shutil.rmtree(wt, ignore_errors=True)
        self.git("worktree", "prune")
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "--detach", str(wt), f"origin/{t['branch']}")
        return wt

    # ---- prompt

    def prompt(self, job: dict, branch: str) -> str:
        t, task = job["task"], job["type"] == "task"
        rep = f'{"python" if shutil.which("python") else "python3"} "{SCRIPT}" report'
        role = SKILL_DIR / "prompts" / "roles" / f"{self.cfg['role']}.md"
        history = "\n\n".join(f"[{e['kind']}] by {e['actor']}:\n{e['body']}" for e in job["events"] if e["kind"] in HISTORY)
        cmds = (f"  {rep} review  --task {t['id']} --pr \"<PR url, or branch name if no PR>\" --body-file <file>\n"
                f"  {rep} blocked --task {t['id']} --body \"<one question + options + your pick>\"\n"
                f"  {rep} note    --task {t['id']} --body \"<short progress note>\"") if task else (
                f"  {rep} approve --task {t['id']} --body \"<one line>\"\n"
                f"  {rep} changes --task {t['id']} --body-file <file with numbered fixes>")
        return "\n\n".join([
            (SKILL_DIR / "prompts" / ("playbook.md" if task else "review.md")).read_text(encoding="utf-8"),
            role.read_text(encoding="utf-8") if role.exists() else "",
            f"# Task #{t['id']}: {t['title']}\n\n{t['body'] or '(no body)'}",
            "# History (oldest first)\n\n" + (history or "(none)"),
            "# Runtime facts\n"
            f"- you: {self.id} ({self.cfg['role']}) at {self.cfg['company']}, reporting to {self.cfg['reports_to']}\n"
            f"- task: #{t['id']} · assignee: {t['assignee']} · reviewer: {t['reviewer']}\n"
            f"- branch: {branch} · default branch: {job.get('default_branch', 'main')}\n"
            f"- PR or branch to review: {t.get('pr') or t.get('branch') or '-'}\n"
            "- report commands. Run them exactly. Each report is stored on this laptop first and delivered even if the hub "
            f"is offline right now, so run it once and never repeat it:\n{cmds}",
        ])


class GitUnreachable(RuntimeError):
    """The git remote did not answer. Worth another try later, unlike a broken setup."""


def capabilities(cfg: dict) -> dict:
    """What this laptop can do, so the manager hears about a missing login before a task fails on it."""
    agents = known_agents()
    caps = {"agent": bool(shutil.which(agents[cfg["agent"]]["cmd"][0])), "gh": False}
    if shutil.which("gh"):
        try:
            p = subprocess.run([shutil.which("gh"), "auth", "status"], capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
            text = (p.stdout + p.stderr).decode("utf-8", "replace")
            caps["gh"] = p.returncode == 0
            if "Token scopes:" in text:
                caps["workflow"] = "'workflow'" in text
        except (OSError, subprocess.TimeoutExpired):
            pass
    return caps
