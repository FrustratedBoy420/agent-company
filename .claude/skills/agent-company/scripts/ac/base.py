"""Shared pieces: paths, private files, logging and process control."""
from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

VERSION = "2.0.0"
WIN = os.name == "nt"
SCRIPT = Path(__file__).resolve().parent.parent / "agentcompany.py"
SKILL_DIR = SCRIPT.parent.parent
HOME = Path(os.environ.get("AGENTCOMPANY_HOME") or (Path.home() / ".agentcompany"))
ROLES = {"senior-engineer": "senior", "ml-engineer": "ml", "junior-engineer": "junior"}

# Unattended git must fail instead of waiting for a password nobody will type.
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
# git gives up by itself on a stalled connection (under 1 KB/s for 30 s).
GIT = ["git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30"]


def log(msg: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def die(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def minutes(seconds: float) -> str:
    return f"{int(seconds)} s" if seconds < 90 else f"{int(seconds // 60)} min"


# ---------------------------------------------------------------- files

def read_json(path: Path, default=None):
    for attempt in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except PermissionError:  # Windows: another process is replacing the file right now
            if attempt == 4:
                raise
            time.sleep(0.05)
        except ValueError:
            raise RuntimeError(f"{path} is damaged. Restore it from a backup, or delete it and set up again.") from None


def write_private(path: Path, obj) -> None:
    """Write JSON that only this user can read. Atomic: a crash leaves the old file, never half a file."""
    private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the old file open for a moment
            if attempt == 19:
                raise
            time.sleep(0.05)


def private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if not WIN and path == HOME:
        os.chmod(path, 0o700)


def tail(path: Path, n: int = 12) -> str:
    """The last n lines, from the last 64 KB at most: an agent's log can hold anything."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - 65536))
            return "\n".join(f.read().decode("utf-8", "replace").splitlines()[-n:])
    except OSError:
        return ""


def local_base(cfg: dict) -> str:
    """The hub's address on the manager laptop itself."""
    host = cfg.get("host") or "0.0.0.0"
    return f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{cfg['port']}"


def run(cmd: list, cwd=None, check: bool = True, timeout: float | None = None, stdin: str | None = None,
        env: dict | None = None) -> str:
    """Run a command and return its stdout. RuntimeError with the reason if it fails and check is on."""
    exe = shutil.which(cmd[0]) or cmd[0]
    feed = {"input": stdin.encode()} if stdin is not None else {"stdin": subprocess.DEVNULL}
    shown = " ".join(str(c) for c in cmd if not str(c).startswith("http.lowSpeed") and c != "-c")[:80]
    try:
        p = subprocess.run([exe, *map(str, cmd[1:])], cwd=cwd, capture_output=True, timeout=timeout,
                           env={**os.environ, **(env or {})}, **feed)
    except OSError as e:
        raise RuntimeError(f"cannot run `{shown}` in {cwd or '.'}: {cmd[0]} or the folder is missing ({e})") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"`{shown}` took longer than {timeout:.0f} s") from None
    out, err = (b.decode("utf-8", "replace").replace("\r\n", "\n") for b in (p.stdout, p.stderr))  # bytes in, bytes
    if check and p.returncode != 0:  # out: text mode would turn \n into \r\n on Windows and break `git mktree`
        raise RuntimeError(f"`{shown}` failed ({p.returncode}): {(err or out).strip()[:400]}")
    return out


# ---------------------------------------------------------------- processes
# `--detach` starts the hub or the worker as its own process. It keeps running after the terminal or
# agent session that started it closes. Pid files let `status` and `stop` find it again.

def proc_ident(pid) -> str:
    """Identifies one exact process; '' if it is not running.

    A pid alone is not enough: the OS reuses pids, also after a reboot. A pid plus its start time is.
    """
    if not pid:
        return ""
    pid = int(pid)
    if WIN:
        return _win_ident(pid)
    if Path("/proc/self/stat").exists():
        try:
            rest = Path(f"/proc/{pid}/stat").read_text(errors="replace").rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            return ""
        return "" if rest[0] in "ZX" else rest[19]  # field 22: start time in clock ticks since boot
    out = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return "" if not out or out.startswith("Z") else out.split(None, 1)[-1]


def _win_ident(pid: int) -> str:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
            return ""
        t = [wintypes.FILETIME() for _ in range(4)]
        k32.GetProcessTimes(h, *(ctypes.byref(x) for x in t))
        return f"{t[0].dwHighDateTime:x}{t[0].dwLowDateTime:08x}"
    finally:
        k32.CloseHandle(h)


def alive(pid, ident: str) -> bool:
    return bool(ident) and proc_ident(pid) == ident


def command_of(pid) -> str:
    """The command line of a process, '' if unknown. Slow; only used for processes that 1.x started."""
    show = (["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"]
            if WIN else ["ps", "-ww", "-o", "command=", "-p", str(int(pid))])
    try:
        return subprocess.run(show, capture_output=True, timeout=30, stdin=subprocess.DEVNULL).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        return ""


def pid_file(name: str) -> Path:
    return HOME / f"{name}.pid"


def running(name: str) -> int:
    """Pid of the live `hub` or `work` process recorded in its pid file, else 0."""
    rec = read_json(pid_file(name), {}) or {}
    pid, ident = rec.get("pid"), rec.get("ident", "")
    if pid and not ident and "agentcompany" in command_of(pid):
        ident = proc_ident(pid)  # 1.x noted no start time; the command line shows that this is really ours
    return pid if pid != os.getpid() and alive(pid, ident) else 0


def claim_pid_file(name: str) -> None:
    write_private(pid_file(name), {"pid": os.getpid(), "ident": proc_ident(os.getpid()), "started": time.time()})

    def release() -> None:
        try:
            if (read_json(pid_file(name), {}) or {}).get("pid") == os.getpid():
                pid_file(name).unlink()
        except (OSError, RuntimeError):
            pass
    atexit.register(release)


def kill_pid(pid: int, tree: bool = True) -> None:
    """Stop `pid`; tree=True also stops everything it started. Waits until it is gone (up to 5 s)."""
    ident = proc_ident(pid)
    if not ident:
        return
    if WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else []), capture_output=True)
    else:
        send = os.killpg if tree and _leads_group(pid) else os.kill
        for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 0.0)):
            try:
                send(pid, sig)
            except OSError:
                return
            end = time.monotonic() + wait
            while time.monotonic() < end:
                if not alive(pid, ident):
                    return
                time.sleep(0.05)
    for _ in range(50):
        if not alive(pid, ident):
            return
        time.sleep(0.1)


def _leads_group(pid: int) -> bool:
    try:
        return os.getpgid(pid) == pid
    except OSError:
        return False


def console_python() -> str:
    """python.exe rather than pythonw.exe: children of a console-less process would pop up windows."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        return str(exe.with_name("python.exe"))
    return sys.executable


def spawn_detached(argv: list, logfile: Path, append: bool = True) -> int:
    logfile.parent.mkdir(parents=True, exist_ok=True)
    with open(logfile, "a" if append else "w", encoding="utf-8") as out:
        kw: dict = {"stdin": subprocess.DEVNULL, "stdout": out, "stderr": subprocess.STDOUT, "close_fds": True}
        if not WIN:
            return subprocess.Popen(argv, start_new_session=True, **kw).pid
        flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW (a hidden console children share) | NEW_PROCESS_GROUP
        try:  # also leave the starter's job object, so closing that session does not kill it
            return subprocess.Popen(argv, creationflags=flags | 0x01000000, **kw).pid
        except OSError:
            return subprocess.Popen(argv, creationflags=flags, **kw).pid


def relaunch_detached(name: str, argv: list, logfile: Path) -> int:
    logfile.parent.mkdir(parents=True, exist_ok=True)
    with open(logfile, "a", encoding="utf-8") as f:
        f.write(f"\n--- {datetime.now():%Y-%m-%d %H:%M:%S} started detached: {name}\n")
    return spawn_detached([console_python(), str(SCRIPT), *argv], logfile)
