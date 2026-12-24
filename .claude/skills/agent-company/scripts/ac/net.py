"""How laptops find the hub, and find it again after its address changed.

A laptop hub has no fixed address: Wi-Fi hands out a new one, a quick tunnel gets a new name after every
reboot. So an employee never depends on one address. It tries, in this order:

  1. every address it knows, all at once; the first that answers wins (LAN, Tailscale, tunnel)
  2. a broadcast on the local network ("where is company X?")
  3. the shared git remote, where the hub leaves its current addresses, sealed, in a hidden ref

Every laptop can already reach the git remote, because the work itself goes through it. No step needs to
be trusted: whoever answers must still hold this laptop's key (see wire.py), or nothing happens.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import queue
import re
import secrets
import select
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from .base import GIT, GIT_ENV, HOME, WIN, alive, kill_pid, proc_ident, run, spawn_detached, tail
from .wire import BadSeal, Box, b64, unb64

MAX_BODY = 8_000_000
DEFAULT_PORT = 8765


class Unreachable(OSError):
    """No usable answer from this address."""


# ---------------------------------------------------------------- HTTP client

def _is_private(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost"
    return ip.is_private or ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")  # 100.64/10: Tailscale


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A hub never redirects. Somebody else who answers must not send this laptop to other addresses."""

    def redirect_request(self, *args, **kw):
        return None


_direct = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
_proxied = urllib.request.build_opener(_NoRedirect)


def http_call(url: str, data: bytes | None = None, headers: dict | None = None, timeout: float = 10.0) -> tuple:
    """-> (status, body). Local addresses never go through a system proxy; public ones do."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https"):
        raise Unreachable(f"not an http address: {url[:80]}")
    req = urllib.request.Request(url, data=data, method="GET" if data is None else "POST",
                                 headers={"User-Agent": "agent-company/2", **(headers or {})})
    try:
        with (_direct if _is_private(parts.hostname or "") else _proxied).open(req, timeout=timeout) as r:
            return r.status, r.read(MAX_BODY)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read(65536)
    except (OSError, http.client.HTTPException) as e:
        raise Unreachable(f"{parts.netloc}: {getattr(e, 'reason', None) or e or type(e).__name__}") from None


def probe(url: str, company_id: str, timeout: float = 6.0) -> bool:
    try:
        status, body = http_call(url.rstrip("/") + "/v2/ping", timeout=timeout)
        return status == 200 and json.loads(body).get("company") == company_id
    except (Unreachable, ValueError, AttributeError):
        return False


def race(urls: list, check, stagger: float = 0.2, timeout: float = 8.0) -> str:
    """Check every address at once, a little apart so that earlier ones win ties. '' if none is good."""
    answers: queue.Queue = queue.Queue()

    def one(url: str, delay: float) -> None:
        time.sleep(delay)
        try:
            answers.put(url if check(url) else "")
        except Exception:  # noqa: BLE001  a broken address must not stop the others
            answers.put("")
    for i, u in enumerate(urls):
        threading.Thread(target=one, args=(u, i * stagger), daemon=True).start()
    end = time.monotonic() + timeout + len(urls) * stagger
    for _ in urls:
        try:
            url = answers.get(timeout=max(0.0, end - time.monotonic()))
        except queue.Empty:
            break
        if url:
            return url
    return ""


# ---------------------------------------------------------------- this laptop's addresses

def _source_ip(target: str) -> str:
    """The local address packets to `target` would leave from. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect((target, 9))
            return s.getsockname()[0]
        except OSError:
            return ""


def local_ips(limit: int = 5) -> list:
    """IPv4 addresses other laptops may reach: default route first, then Tailscale, then the rest."""
    found = [_source_ip("10.255.255.255"), _source_ip("8.8.8.8")]
    tailscale = _source_ip("100.100.100.100")
    if tailscale.startswith("100."):
        found.append(tailscale)
    if WIN:  # answers from the network adapters. Other systems ask DNS for our own name: half a minute on some Macs
        try:
            found += [i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            pass
    good = [ip for ip in found if ip and not ip.startswith(("127.", "169.254.", "0."))]
    return list(dict.fromkeys(good))[:limit]


# ---------------------------------------------------------------- LAN discovery

ASK, HERE, ASK_SIZE = b"AC2?", b"AC2!", 128  # a question is longer than its answer: useless for amplification


class Beacon(threading.Thread):
    """Hub side: answers "where is company X?" broadcasts, sealed, so nobody can pose as the hub."""

    def __init__(self, company_id: str, key: bytes, port: int):
        super().__init__(daemon=True, name="beacon")
        self.company, self.port, self.box = company_id.encode(), port, Box(key, "hub")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", port))

    def run(self) -> None:
        while True:
            try:
                data, sender = self.sock.recvfrom(512)
            except OSError:  # Windows reports here that an earlier answer was refused; not our problem
                if self.sock.fileno() < 0:
                    return
                time.sleep(0.1)
                continue
            head = ASK + self.company
            if len(data) != ASK_SIZE or not data.startswith(head):
                continue
            nonce = data[len(head):len(head) + 16]
            try:
                self.sock.sendto(HERE + self.box.seal("here", {"port": self.port}, bind=nonce), sender)
            except OSError:
                pass


def discover(company_id: str, key: bytes, ports: list, wait: float = 2.0) -> list:
    """Ask the local network for the hub. -> addresses that proved they belong to this company."""
    nonce, box, socks, found = secrets.token_bytes(16), Box(key, "worker"), [], []
    ask = (ASK + company_id.encode() + nonce).ljust(ASK_SIZE, b"\0")
    for ip in ["", *local_ips()]:  # one socket per interface: a broadcast leaves through one interface only
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((ip, 0))
            socks.append(s)
        except OSError:
            s.close()
    try:
        for s in socks:
            for port in dict.fromkeys(ports):
                for target in ("255.255.255.255", "127.0.0.1"):
                    try:
                        s.sendto(ask, (target, port))
                    except OSError:
                        pass
        end = time.monotonic() + wait
        while socks and not found and time.monotonic() < end:
            for s in select.select(socks, [], [], max(0.0, end - time.monotonic()))[0]:
                try:
                    data, sender = s.recvfrom(512)
                    if data.startswith(HERE):
                        port = int(box.open("here", data[len(HERE):], bind=nonce)["port"])
                        found.append(f"http://{sender[0]}:{port}")
                except (OSError, BadSeal, ValueError, KeyError):
                    continue
    finally:
        for s in socks:
            s.close()
    return found


# ---------------------------------------------------------------- git rendezvous

class Rendezvous:
    """The hub's current addresses, sealed, in the hidden ref refs/agent-company/<company id>.

    A ref outside refs/heads and refs/tags shows up in no branch list, starts no CI run and is not
    fetched by a normal clone. The hub pushes it only when an address changes.
    """
    WHO = {k: v for who in ("AUTHOR", "COMMITTER") for k, v in
           ((f"GIT_{who}_NAME", "agent-company"), (f"GIT_{who}_EMAIL", "hub@agent-company.invalid"))}

    def __init__(self, company_id: str, key: bytes, remote: str, repo: Path):
        self.company, self.key, self.remote, self.repo = company_id, key, remote, repo
        self.ref = f"refs/agent-company/{company_id}"

    def git(self, *args: str, stdin: str | None = None, timeout: float = 60) -> str:
        return run([*GIT, *args], cwd=self.repo, stdin=stdin, timeout=timeout, env={**GIT_ENV, **self.WHO})

    def publish(self, hubs: list) -> None:
        if not (self.repo / "HEAD").exists():
            self.repo.mkdir(parents=True, exist_ok=True)
            self.git("init", "-q", "--bare")
        note = Box(self.key, "hub").seal("where", {"hubs": hubs}, bind=self.company.encode())
        blob = self.git("hash-object", "-w", "--stdin", stdin=b64(note)).strip()
        tree = self.git("mktree", stdin=f"100644 blob {blob}\thub\n").strip()
        commit = self.git("commit-tree", tree, "-m", "agent-company: hub address (sealed)").strip()
        self.git("push", "-q", "--force", self.remote, f"{commit}:{self.ref}")

    def fetch(self) -> list:
        self.git("fetch", "-q", "--no-tags", self.remote, f"+{self.ref}:{self.ref}")
        note = unb64(self.git("cat-file", "blob", f"{self.ref}:hub").strip())
        return [str(h) for h in Box(self.key, "worker").open("where", note, bind=self.company.encode())["hubs"]]


# ---------------------------------------------------------------- tunnel

CLOUDFLARED_HINT = """cloudflared is not installed. Install it, then start the hub again:
  Windows:  winget install --id Cloudflare.cloudflared
  macOS:    brew install cloudflared
  Linux:    https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"""


def cloudflared_bin() -> str:
    for c in (shutil.which("cloudflared"), r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
              r"C:\Program Files\cloudflared\cloudflared.exe", "/opt/homebrew/bin/cloudflared",
              "/usr/local/bin/cloudflared"):
        if c and Path(c).exists():
            return c
    return ""


class Tunnel:
    """A free Cloudflare quick tunnel: a public HTTPS address for the hub, no account needed.

    cloudflared runs as its own process and outlives hub restarts, so its address stays the same. When it
    does stop (a reboot), the hub starts a new one, and employees find the new address by themselves.
    """

    def __init__(self, cfg: dict, save):
        self.cfg, self.save = cfg, save

    def up(self) -> bool:
        return alive(self.cfg.get("tunnel_pid"), self.cfg.get("tunnel_ident", ""))

    def url(self) -> str:
        return self.cfg.get("tunnel_url", "") if self.up() else ""

    def start(self, port: int) -> str:
        exe = cloudflared_bin()
        if not exe:
            raise RuntimeError(CLOUDFLARED_HINT)
        logfile = HOME / "logs" / "tunnel.log"
        pid = spawn_detached([exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"], logfile, append=False)
        ident, end = proc_ident(pid), time.monotonic() + 45
        self.cfg.pop("tunnel_url", None)
        self.cfg.update(tunnel_pid=pid, tunnel_ident=ident)
        self.save()  # before the address is known: if the hub stops right now, `stop --tunnel` still finds this process
        while time.monotonic() < end:
            m = tunnel_address(tail(logfile, 200))
            if m:
                self.cfg["tunnel_url"] = m
                self.save()
                return m
            if not alive(pid, ident):
                break
            time.sleep(0.5)
        kill_pid(pid)
        raise RuntimeError(f"cloudflared gave no address. Its log ({logfile}) ends with:\n{tail(logfile, 5)}")

    def gone(self) -> bool:
        """Cloudflare says this address has no tunnel any more. A network error on our side is not that."""
        try:
            return http_call(self.cfg["tunnel_url"] + "/v2/ping", timeout=10)[0] == 530
        except Unreachable:
            return False

    def stop(self) -> bool:
        c = self.cfg
        was = self.up()
        if was:
            kill_pid(c["tunnel_pid"])
        for k in ("tunnel_pid", "tunnel_ident", "tunnel_url"):
            c.pop(k, None)
        self.save()
        return was


def tunnel_address(text: str) -> str:
    """The tunnel's address in cloudflared's log. api.trycloudflare.com appears there in error messages."""
    m = re.search(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", text)
    return m.group(0) if m else ""
