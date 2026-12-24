"""Whole company with real processes: hub, workers, agents, git remote. Each class is independent and runs in parallel."""
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import SCRIPT, V1, scratch, until
from ac.base import alive, kill_pid, proc_ident

AGENT = Path(__file__).with_name("fake_agent.py")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Company(unittest.TestCase):
    def setUp(self):
        self.dir, self.port = scratch("co"), free_port()
        self.remote, seed = self.dir / "app.git", self.dir / "seed"
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("clone", "-q", str(self.remote), str(seed))
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "start", cwd=seed)
        self.git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.addCleanup(self.stop_all)
        self.homes = {"boss": self.dir / "boss"}

    def git(self, *a, cwd=None) -> str:
        return subprocess.run(["git", *a], cwd=cwd or self.dir, check=True, capture_output=True, text=True).stdout

    def ac(self, who: str, *args, ok=True) -> str:
        env = {**os.environ, "AGENTCOMPANY_HOME": str(self.homes[who])}
        p = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        if ok and p.returncode:
            raise AssertionError(f"{who}: {' '.join(map(str, args))}\n{p.stdout}{p.stderr}")
        return p.stdout + p.stderr

    def stop_all(self):
        for who in self.homes:
            self.ac(who, "stop", ok=False)

    def hub(self, *more, port=None):
        self.ac("boss", "hub", "--detach", "--host", "127.0.0.1", "--port", port or self.port, "--repo-url", self.remote, "--no-tunnel", *more)

    def new_home(self, who: str) -> Path:
        home = self.homes[who] = self.dir / who
        home.mkdir()
        (home / "agents.json").write_text(json.dumps({"fake": {"cmd": [sys.executable, str(AGENT)], "prompt_via": "stdin"}}))
        return home

    def code(self, *invite) -> str:
        return re.search(r"^AC2-\S+", self.ac("boss", "invite", *invite), re.M).group(0)

    def hire(self, who: str, role="senior-engineer"):
        self.new_home(who)
        self.ac(who, "join", self.code("--role", role, "--name", who), "--agent", "fake", "--repo-dir", self.dir / f"{who}-repo")
        self.ac(who, "work", "--detach")

    def listen(self) -> Path:
        """The manager's agent watching `events --follow --actionable`."""
        feed, env = self.dir / "feed.txt", {**os.environ, "AGENTCOMPANY_HOME": str(self.homes["boss"])}
        with open(feed, "wb") as f:
            p = subprocess.Popen([sys.executable, str(SCRIPT), "events", "--follow", "--actionable"], env=env, stdout=f, stderr=f)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return feed

    def status(self, tid=1) -> str:
        return re.search(rf"^\s*#{tid}\s+(\w+)", self.ac("boss", "board"), re.M).group(1)

    def wait(self, status: str, tid=1, seconds=40):
        try:
            until(lambda: self.status(tid) == status, seconds, 0.4)
        except AssertionError:
            logs = "\n".join(f"--- {p}\n{p.read_text(errors='replace')[-1500:]}" for p in self.dir.glob("*/logs/*.log"))
            raise AssertionError(f"task {tid} is {self.status(tid)}, not {status}\n{self.ac('boss', 'show', tid)}\n{logs}") from None

    def pid(self, who: str, name: str) -> int:
        return json.loads((self.homes[who] / f"{name}.pid").read_text())["pid"]

    def starts(self, who: str, tid=1) -> int:
        f = self.dir / f"{who}-repo-worktrees" / f"senior-1-{tid}" / "starts.txt"
        return len(f.read_text().split()) if f.exists() else 0


class HappyPath(Company):
    def test_junior_builds_senior_reviews_manager_hears(self):
        self.hub()
        self.hire("asha")
        self.hire("ravi", "junior-engineer")
        self.ac("boss", "task", "--to", "junior-1", "--title", "[T1] Add page", "--reviewer", "senior-1")
        self.ac("boss", "task", "--to", "senior-1", "--title", "crash please")
        self.wait("done")
        self.wait("blocked", 2)
        self.assertIn("w/junior-1/1-add-page", self.git("branch", "--list", cwd=self.remote))
        story = self.ac("boss", "show", 1)
        for kind in ("CLAIMED", "REVIEW ", "REVIEWING", "APPROVED"):
            self.assertIn(kind, story)
        self.assertIn("No API key found", self.ac("boss", "show", 2))
        self.assertIn("via local network", self.ac("boss", "team"))
        report = self.ac("asha", "doctor", ok=False)
        self.assertIn("the hub accepts this laptop's key", report)
        self.assertIn("git push access", report)
        self.assertNotIn("FAIL", report)


class HubOutage(Company):
    def test_agent_finishes_while_the_hub_is_down(self):
        """What 1.x got wrong: the report could not reach the hub, and finished work showed as blocked."""
        self.hub()
        feed = self.listen()
        self.hire("asha")
        until(lambda: "JOINED" in feed.read_text())
        self.ac("boss", "task", "--to", "senior-1", "--title", "slow 3 job")
        until(lambda: self.starts("asha"))
        kill_pid(self.pid("boss", "hub"), tree=False)  # hard, like a power cut
        log = until(lambda: next((p for p in (self.homes["asha"] / "logs").glob("1-task-*.log") if "saved:" in p.read_text()), None), 40)
        self.assertIn("Do not repeat it", log.read_text())
        self.assertIn("waiting for the hub", self.ac("asha", "status"))
        until(lambda: "HUB DOWN" in feed.read_text())
        self.hub()
        self.wait("review")
        self.assertEqual(self.starts("asha"), 1)
        self.assertNotIn("FAILED", self.ac("boss", "show", 1))
        until(lambda: re.search("HUB UP again.* REVIEW senior-1", feed.read_text(), re.S))


class WorkerCrash(Company):
    def test_agent_survives_its_worker(self):
        self.hub()
        self.hire("asha")
        self.ac("boss", "task", "--to", "senior-1", "--title", "slow 6 job")
        until(lambda: self.starts("asha"))
        kill_pid(self.pid("asha", "work"), tree=False)  # only the worker dies
        self.ac("asha", "work", "--detach")
        until(lambda: "agent is still running" in (self.homes["asha"] / "logs" / "work.log").read_text())
        self.wait("review")
        self.assertEqual(self.starts("asha"), 1, "the same agent finished; no second one was started")


class Reboot(Company):
    def test_task_starts_again_by_itself(self):
        self.hub()
        self.hire("asha")
        self.ac("boss", "task", "--to", "senior-1", "--title", "slow 4 job")
        until(lambda: self.starts("asha"))
        self.assertIn("cut off", self.ac("asha", "stop", "work"))  # like a reboot: worker and agent are gone
        self.ac("asha", "work", "--detach")
        self.wait("review")
        self.assertEqual(self.starts("asha"), 2)
        self.assertIn("RETRY", self.ac("boss", "show", 1))


class HubMoves(Company):
    def test_worker_finds_the_hub_at_a_new_address_without_a_new_code(self):
        """What a quick tunnel does after every reboot."""
        self.hub("--public-url", f"http://localhost:{self.port}")
        self.hire("asha")
        self.ac("boss", "stop", "hub")
        new = free_port()
        self.hub("--public-url", f"http://localhost:{new}", port=new)
        self.ac("boss", "task", "--to", "senior-1", "--title", "after the move")
        self.wait("review", seconds=50)
        self.assertIn("new address at the git remote", (self.homes["asha"] / "logs" / "work.log").read_text())


class UpdateFromVersion1(Company):
    def test_tasks_continue_after_one_new_code(self):
        boss, asha, repo = self.homes["boss"], self.new_home("asha"), self.dir / "asha-repo"
        boss.mkdir()
        (boss / "manager.json").write_text(json.dumps({"key": "old", "company": "Old Co", "port": self.port, "repo_url": str(self.remote),
                                                       "public_url": "https://gone-after-reboot.trycloudflare.com"}))
        db = sqlite3.connect(boss / "hub.db")
        db.executescript(V1)
        db.close()
        self.git("clone", "-q", str(self.remote), str(repo))
        (asha / "employee.json").write_text(json.dumps({"id": "senior-1", "token": "old", "hub": "http://127.0.0.1:1", "agent": "fake", "repo_dir": str(repo)}))
        self.hub()
        self.assertIn("must rejoin: `invite --for senior-1`", self.ac("boss", "team"))
        self.assertIn("invite --for senior-1", self.ac("asha", "work", ok=False))
        self.ac("asha", "join", self.code("--for", "senior-1"))  # keeps agent and folder
        self.ac("asha", "work", "--detach")
        self.wait("review", 2)
        self.assertIn("Old running", self.ac("boss", "show", 2))
        self.assertNotIn("trycloudflare", (boss / "manager.json").read_text())


class Cancel(Company):
    def test_cancel_stops_the_agent_and_frees_the_laptop(self):
        self.hub()
        self.hire("asha")
        self.ac("boss", "task", "--to", "senior-1", "--title", "slow 60 job")
        until(lambda: self.starts("asha"))
        db = sqlite3.connect(self.homes["asha"] / "worker.db")
        pid = until(lambda: db.execute("select pid from runs where state='running'").fetchone())[0]
        db.close()
        ident = proc_ident(pid)
        self.assertTrue(alive(pid, ident))
        self.ac("boss", "cancel", 1)
        until(lambda: not alive(pid, ident), 10)
        self.ac("boss", "task", "--to", "senior-1", "--title", "next")
        self.wait("review", 2)


if __name__ == "__main__":
    unittest.main()
