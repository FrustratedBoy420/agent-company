"""doctor (what is wrong with the connection?) and autostart (come back after a reboot)."""
from __future__ import annotations

import os
import plistlib
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from .base import GIT, GIT_ENV, HOME, SCRIPT, VERSION, WIN, console_python, local_base, minutes, read_json, run, running
from .net import Rendezvous, Tunnel, cloudflared_bin, discover, probe
from .wire import BadSeal
from .worker import Journal, Link, LinkDown, capabilities

# =============================================================== autostart

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _windows(name: str, on: bool | None) -> bool:
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        value = f"agent-company-{name}"
        if on:
            quiet = Path(sys.executable).with_name("pythonw.exe")  # no console window at login
            winreg.SetValueEx(k, value, 0, winreg.REG_SZ, f'"{quiet if quiet.exists() else sys.executable}" "{SCRIPT}" {name} --detach')
        elif on is False:
            try:
                winreg.DeleteValue(k, value)
            except FileNotFoundError:
                pass
        try:
            return bool(winreg.QueryValueEx(k, value)[0])
        except FileNotFoundError:
            return False


def _file(name: str) -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"agent-company.{name}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / f"agent-company-{name}.desktop"


def _unix(name: str, on: bool | None) -> bool:
    path = _file(name)
    if on is False:
        path.unlink(missing_ok=True)
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A login session starts with a short PATH, without the places where agent CLIs usually live.
        env = {"PATH": os.environ.get("PATH", "")}
        if sys.platform == "darwin":
            logfile = str(HOME / "logs" / f"{name}.log")
            (HOME / "logs").mkdir(parents=True, exist_ok=True)
            path.write_bytes(plistlib.dumps({"Label": f"agent-company.{name}", "RunAtLoad": True, "EnvironmentVariables": env,
                                             "ProgramArguments": [console_python(), str(SCRIPT), name],
                                             "StandardOutPath": logfile, "StandardErrorPath": logfile}))
        else:
            words = ["env", f"PATH={env['PATH']}", console_python(), str(SCRIPT), name, "--detach"]
            quoted = " ".join('"' + w.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`").replace("%", "%%") + '"'
                              for w in words)
            path.write_text(f"[Desktop Entry]\nType=Application\nName=agent-company {name}\nExec={quoted}\nTerminal=false\n", encoding="utf-8")
    return path.exists()


def autostart(name: str, on: bool | None = None) -> bool:
    """Turn starting at login on or off (None: leave it). -> is it on now?"""
    return (_windows if WIN else _unix)(name, on)


# =============================================================== doctor

class Report:
    def __init__(self):
        self.bad = 0

    def ok(self, text: str) -> None:
        print(f"  ok    {text}")

    def warn(self, text: str) -> None:
        print(f"  note  {text}")

    def fail(self, text: str) -> None:
        self.bad += 1
        print(f"  FAIL  {text}")


def doctor() -> int:
    m, e, r = read_json(HOME / "manager.json"), read_json(HOME / "employee.json"), Report()
    print(f"agent-company {VERSION}, Python {sys.version.split()[0]}, data in {HOME}")
    if not m and not e:
        r.warn("nothing set up here: start a company with `hub`, or join one with `join <code>`")
    if m:
        check_manager(m, r)
    if e:
        check_employee(e, r)
    print("\nall good" if not r.bad else f"\n{r.bad} problem{'s' if r.bad > 1 else ''} found")
    return 1 if r.bad else 0


def check_manager(m: dict, r: Report) -> None:
    print("\nhub (this laptop is the manager)")
    if not m.get("company_id"):
        return r.fail("set up by agent-company 1.x: run `hub --detach` once to update it")
    pid, base = running("hub"), local_base(m)
    if not pid:
        r.fail("not running: start it with `hub --detach`")
    elif not probe(base, m["company_id"]):
        r.fail(f"process {pid} runs but does not answer on {base}; see {HOME / 'logs' / 'hub.log'}")
    else:
        r.ok(f"running (pid {pid}) and answering on {base}")
    if m.get("tunnel"):
        t = Tunnel(m, lambda: None)
        if not cloudflared_bin():
            r.fail("tunnel wanted, but cloudflared is not installed")
        elif not t.url():
            r.fail("tunnel is not running" + ("; the hub starts it again within a minute" if pid else ""))
        elif t.gone():
            r.fail(f"Cloudflare dropped the tunnel {t.url()}; the hub replaces it within a few minutes")
        else:
            r.ok(f"tunnel {t.url()}")
        if m.get("repo_url") and m.get("rendezvous", True):
            left = (m.get("published") or [""])[1:]
            (r.ok if t.url() and t.url() in left else r.fail)(
                "current address left at the git remote" if t.url() and t.url() in left else
                "the git remote does not have the current address yet: employees elsewhere may not find the hub (does this laptop have push access?)")
    else:
        r.warn("no tunnel: only laptops on this network (or a shared VPN) reach the hub. `hub --tunnel` changes that")
    db = HOME / "hub.db"
    if db.exists():
        c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            good = c.execute("pragma quick_check").fetchone()[0] == "ok"
            (r.ok if good else r.fail)("task database is healthy" if good else f"{db} is damaged")
            for (eid,) in c.execute("select id from employees where state='active' and key is null"):
                r.fail(f"{eid} still has to rejoin after the update: `invite --for {eid}`")
        except sqlite3.Error as err:
            r.fail(f"cannot read {db}: {err}")
        finally:
            c.close()
    start_note("hub", r)


def check_employee(e: dict, r: Report) -> None:
    print(f"\nwork (this laptop is {e['id']})")
    if not e.get("key"):
        return r.fail(f"joined with agent-company 1.x: ask the manager for `invite --for {e['id']}`, then join with that code")
    pid, j = running("work"), Journal(HOME / "worker.db")
    r.ok(f"running (pid {pid})") if pid else r.fail("not running: start it with `work --detach`")
    link, found = Link(e, j), ""
    for url in link.known():
        t = time.monotonic()
        if probe(url, e["company_id"]):
            found = found or url
            r.ok(f"hub answers at {url} ({(time.monotonic() - t) * 1000:.0f} ms)")
        else:
            r.warn(f"no answer at {url}")
    near = discover(e["company_id"], link.beacon_key(), link.ports())
    r.ok(f"hub found by broadcast on this network: {near[0]}") if near else r.warn("no hub on this local network (normal when it is elsewhere)")
    try:
        r.ok(f"git remote knows the hub's addresses: {', '.join(link.from_git())}")
    except (RuntimeError, BadSeal, ValueError, KeyError):
        r.warn("no hub address at the git remote (normal without a tunnel)")
    found = found or (near[0] if near else "")
    if not found:
        r.fail("the hub is not reachable: is the manager laptop on, and its hub running?")
    else:
        try:  # a first message only opens a session; it does not disturb a running worker
            link.send(found, {"session": "", "n": 0}, 10)
            r.ok("the hub accepts this laptop's key")
        except LinkDown as err:
            r.fail(str(err))
    held, waiting = j.runs("accepted", "running", "ended"), j.q("select created from outbox where result is null order by seq")
    r.ok(f"holds task #{held[0]['task']} ({held[0]['state']})" if held else "holds no task")
    if waiting:
        r.warn(f"{len(waiting)} report(s) wait for the hub, the oldest for {minutes(time.time() - waiting[0]['created'])}")
    caps = capabilities(e)
    (r.ok if caps["agent"] else r.fail)(f"agent CLI for `{e['agent']}` {'found' if caps['agent'] else 'is not on PATH'}")
    try:
        run([*GIT, "push", "-q", "--dry-run", "origin", f"HEAD:refs/heads/w/{e['id']}/doctor"], cwd=e["repo_dir"], timeout=60, env=GIT_ENV)
        r.ok("git push access to the company repo (dry run)")
    except RuntimeError as err:
        r.fail(f"no git push access, so every task would fail at hand-in: {err}")
    if caps.get("workflow") is False:
        r.warn("the GitHub login may not push .github/workflows files: gh auth refresh -s workflow")
    elif not shutil.which("gh"):
        r.warn("`gh` is not installed: agents push branches but open no pull requests")
    start_note("work", r)


def start_note(name: str, r: Report) -> None:
    if autostart(name):
        r.ok("starts by itself after a reboot")
    else:
        r.warn("does not start by itself after a reboot: `autostart on` changes that")
