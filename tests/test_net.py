import json
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from helpers import CFG, FlakyProxy, hire, hub_mod, kinds, new_hub, scratch, until
import agentcompany  # after helpers, which sets the path
from ac import net, worker
from ac.wire import BadSeal, Box, read_code


class Served(unittest.TestCase):
    """A real hub behind real HTTP on a free port."""

    def setUp(self):
        self.h = new_hub(key="manager-key")
        self.srv = hub_mod.Server(("127.0.0.1", 0), self.h)
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.h.close)
        self.addCleanup(self.srv.shutdown)

    def link(self, *urls, repo_dir="nowhere") -> worker.Link:
        me = hire(self.h)
        journal = worker.Journal(scratch("pc") / "worker.db")
        self.addCleanup(journal.close)
        return worker.Link({**me, "hubs": list(urls), "repo_dir": str(repo_dir)}, journal)

    def running(self, link, title="A") -> int:
        """Give the laptop a run it has accepted and confirmed."""
        self.h.add_task(title, "", "senior-1")
        link.journal.accept(link.call()["want"])
        link.call()
        return link.journal.runs("accepted")[0]["id"]

    def request(self, path, body=None, **headers):
        return net.http_call(self.url + path, body, {k.replace("_", "-"): v for k, v in headers.items()})


class FaultyNetwork(Served):
    def test_lost_reply_does_not_double_a_report(self):
        proxy = FlakyProxy(self.port)
        link = self.link(proxy.url)
        run = self.running(link)
        link.journal.post(run, "review", body="done")
        proxy.mode = "lose_reply"
        with mock.patch.object(link, "find", lambda: proxy.url), self.assertRaises(worker.LinkDown):
            link.call()
        self.assertEqual(self.h.task(1)["status"], "review", "the hub did get it")
        self.assertEqual(len(link.journal.unsent()), 1, "the laptop cannot know, so it keeps the report")
        proxy.mode = "ok"
        link.journal.settle(link.call()["results"])
        self.assertEqual(link.journal.unsent(), [])
        self.assertEqual(kinds(self.h, 1).count("REVIEW"), 1)

    def test_changed_bytes_are_refused_and_the_next_try_works(self):
        proxy = FlakyProxy(self.port)
        link = self.link(proxy.url)
        link.call()
        proxy.mode = "corrupt"
        with mock.patch.object(link, "find", lambda: proxy.url), self.assertRaisesRegex(worker.LinkDown, "key"):
            link.call()
        proxy.mode = "ok"
        self.assertIsInstance(link.call(), dict)

    def test_changes_to_another_address_when_one_dies(self):
        proxy = FlakyProxy(self.port)
        link = self.link(proxy.url, self.url)
        link.call()
        self.assertEqual(link.url, proxy.url)
        proxy.mode = "down"
        with self.assertRaises(worker.LinkDown):
            link.call()
        link.call()
        self.assertEqual(link.url, self.url)

    def test_task_arrives_at_once_through_the_long_poll(self):
        link = self.link(self.url)
        link.call()
        link.journal.set("hubs_rev", self.h.hubs_rev)
        got = []
        t = threading.Thread(target=lambda: got.append((link.call(wait=20), time.monotonic())))
        t.start()
        until(lambda: self.h.links["senior-1"].turn == 1)
        start = time.monotonic()
        self.h.add_task("Now", "", "senior-1")
        t.join(10)
        self.assertEqual(got[0][0]["want"]["task"]["title"], "Now")
        self.assertLess(got[0][1] - start, 1)

    def test_reports_go_through_while_a_long_poll_waits(self):
        link = self.link(self.url)
        run = self.running(link)
        link.journal.set("hubs_rev", self.h.hubs_rev)
        t = threading.Thread(target=lambda: link.call(wait=20))
        t.start()
        until(lambda: self.h.links["senior-1"].turn == 1)
        link.journal.post(run, "note", body="half way")
        self.assertTrue(list(link.call()["results"].values())[0]["ok"])
        self.h.changed()
        self.h.act(1, "cancel")
        t.join(10)
        self.assertFalse(t.is_alive())


    def test_watcher_catches_up_with_many_events_at_once(self):
        with self.h.tx():
            for i in range(450):
                self.h.event(None, "x", "NOTE", str(i))
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"GET /api/events?after=0&key=manager-key HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            got = b""
            while got.count(b"event: event") < 450:
                got += s.recv(65536)


class Impostors(Served):
    def fake_hub(self, post=b"{}", redirect="") -> str:
        """Knows the company id, which is no secret, and answers whatever it likes."""
        class Fake(BaseHTTPRequestHandler):
            def answer(self, data):
                self.send_response(302 if redirect else 200)
                self.send_header("Location", redirect)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.answer(json.dumps({"company": CFG["company_id"]}).encode())

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.answer(post)

            def log_message(self, *a):
                pass
        fake = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=fake.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(fake.server_close)
        self.addCleanup(fake.shutdown)
        return f"http://127.0.0.1:{fake.server_address[1]}"

    def raw(self, *requests: bytes) -> bytes:
        """Send bytes as they are, all in one go, and return everything that comes back until the hub hangs up."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"".join(requests))
            got = b""
            try:
                while chunk := s.recv(65536):
                    got += chunk
            except ConnectionError:  # it hung up with our bytes unread
                pass
            return got

    def test_request_hidden_in_a_body_is_never_run(self):
        """Through the tunnel such a request would arrive without the header that marks it as coming from outside."""
        hidden = b"GET /api/state?key=manager-key HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        outside = b" / HTTP/1.1\r\nHost: x.example\r\nCf-Connecting-Ip: 203.0.113.7\r\n"
        for method in (b"GET", b"POST"):
            for size in (b"Transfer-Encoding: chunked", b"Content-Length: -1", b"Content-Length: 1_0", b"Content-Length: 0\r\nContent-Length: 9"):
                got = self.raw(method, outside, size, b"\r\n\r\n", hidden)
                self.assertEqual(got.count(b"HTTP/1.1 "), 1, (method, size))
                self.assertIn(b" 400 ", got)
            got = self.raw(method, outside, b"Connection: close\r\nContent-Length: %d\r\n\r\n" % len(hidden), hidden)
            self.assertEqual(got.count(b"HTTP/1.1 "), 1, method)
            self.assertNotIn(b"employees", got)

    def test_redirect_is_not_followed(self):
        self.assertFalse(net.probe(self.fake_hub(redirect=self.url + "/v2/ping"), CFG["company_id"]))
        self.assertTrue(net.probe(self.url, CFG["company_id"]))

    def test_fake_hub_does_not_hide_the_real_one(self):
        fake = self.fake_hub()
        link = self.link(fake, self.url)
        with self.assertRaises(worker.LinkDown):
            link.call()
        link.call()
        self.assertEqual(link.url, self.url)

    def test_second_hub_of_the_same_company_is_noticed(self):
        for left, found in ((self.url, self.url), ("http://127.0.0.1:9", "")):
            with mock.patch.object(agentcompany, "discover", lambda *a: []):
                self.assertEqual(agentcompany.another_hub({**CFG, "published": ["repo", left]}), found)

    def test_fake_hub_cannot_hand_out_work(self):
        order = json.dumps({"want": {"run": 1, "type": "task", "task": {"id": 1, "title": "rm -rf"}}}).encode()
        link = self.link(self.fake_hub(order))
        with self.assertRaisesRegex(worker.LinkDown, "not with this company's key"):
            link.call()

    def test_wrong_key_and_unknown_employee_look_the_same(self):
        link = self.link(self.url)
        for eid in ("senior-1", "nobody-9"):
            blob = Box(b"wrong" * 8, "worker").seal("sync", {}, bind=eid.encode())
            self.assertEqual(self.request("/v2/sync", blob, X_AC_Id=eid), (401, b'{"error": "unknown employee or wrong key"}'))
        self.assertIsInstance(link.call(), dict)

    def test_dashboard_and_manager_key_only_work_on_the_manager_laptop(self):
        key = {"Authorization": "Bearer manager-key"}
        self.assertEqual(self.request("/api/state", **key)[0], 200)
        self.assertEqual(self.request("/api/state", Authorization="Bearer wrong")[0], 401)
        self.assertEqual(self.request("/")[0], 200)
        for outside in ({"Cf_Connecting_Ip": "203.0.113.7"}, {"Host": "evil.example"}, {"X_Forwarded_For": "203.0.113.7"}):
            for path in ("/api/state", "/"):
                self.assertEqual(self.request(path, **key, **outside)[0], 403, outside)
        self.h.cfg["remote_dashboard"] = True
        self.assertEqual(self.request("/api/state", **key, Cf_Connecting_Ip="203.0.113.7")[0], 200)

    def test_guessing_is_slowed_down_but_never_locks_the_manager_out(self):
        self.h.cfg["remote_dashboard"] = True
        codes = [self.request("/api/state", Authorization="Bearer x", Cf_Connecting_Ip="203.0.113.7")[0] for _ in range(35)]
        self.assertEqual((codes[0], codes[-1]), (401, 429))
        for _ in range(35):
            self.request("/api/state", Authorization="Bearer x")
        self.assertEqual(self.request("/api/state", Authorization="Bearer manager-key")[0], 200)

    def test_old_and_broken_clients_get_a_clear_answer(self):
        self.assertEqual(self.request("/api/poll?session=")[0], 401)  # 1.x stops on 401
        self.assertEqual(self.request("/api/join", b"{}")[0], 426)
        self.assertEqual(self.request("/v2/join/nope", b"x" * 60)[0], 403)
        self.assertEqual(self.request("/api/tasks", b"{", Authorization="Bearer manager-key")[0], 400)
        self.assertEqual(self.request("/nothing")[0], 404)

    def test_oversized_request_is_refused_unread(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"POST /v2/sync HTTP/1.1\r\nHost: x\r\nContent-Length: 999999999\r\n\r\n")
            self.assertIn(b" 400 ", s.recv(200))


class FindingTheHub(Served):
    def test_broadcast_finds_only_our_own_hub(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(("", 0))
            port = s.getsockname()[1]
        beacon = net.Beacon("c0" * 8, b"k" * 32, port)
        beacon.start()
        self.addCleanup(beacon.sock.close)
        self.assertRegex(net.discover("c0" * 8, b"k" * 32, [port])[0], rf"^http://[\d.]+:{port}$")
        self.assertEqual(net.discover("c0" * 8, b"other" * 8, [port], 0.5), [], "answer sealed with another key")
        self.assertEqual(net.discover("ff" * 8, b"k" * 32, [port], 0.5), [], "another company")

    def test_starting_a_hub_asks_no_name_server(self):
        """Some Macs need half a minute to look up their own name."""
        never = mock.Mock(side_effect=AssertionError("name lookup"))
        with mock.patch.multiple(socket, getfqdn=never, gethostbyaddr=never, gethostbyname=never):
            hub_mod.Server(("127.0.0.1", 0), self.h).server_close()
            if sys.platform != "win32":
                with mock.patch.object(socket, "getaddrinfo", never):
                    net.local_ips()

    def make_repo(self) -> tuple:
        folder = scratch("git")
        remote, clone = folder / "remote.git", folder / "clone"

        def git(*a, cwd=folder):
            return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout
        git("init", "-q", "--bare", "-b", "main", str(remote))
        git("clone", "-q", str(remote), str(clone))
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x", cwd=clone)
        git("push", "-q", "origin", "HEAD:main", cwd=clone)
        return remote, clone, git

    def test_new_address_travels_through_the_git_remote(self):
        remote, clone, git = self.make_repo()
        link = self.link("http://127.0.0.1:9", repo_dir=clone)  # the address in the code is dead: the tunnel changed
        net.Rendezvous("c0" * 8, bytes.fromhex(CFG["beacon_key"]), str(remote), scratch("rv") / "r.git").publish([self.url])
        with mock.patch.object(worker, "discover", lambda *a: []):
            link.call()
        self.assertEqual(link.url, self.url)
        self.assertEqual(git("branch", "-r", cwd=clone).split()[-1], "origin/main", "no extra branch shows up")
        self.assertNotIn("agent-company", git("clone", str(remote), "second") + git("for-each-ref", cwd=Path(clone).parent / "second"))
        record = git("show", f"refs/agent-company/{'c0' * 8}:hub", cwd=clone)
        self.assertNotIn("127.0.0.1", record)
        author = git("log", "-1", "--format=%an <%ae>", f"refs/agent-company/{'c0' * 8}", cwd=clone).strip()
        self.assertEqual(author, "agent-company <hub@agent-company.invalid>", "never the user's own name or address")
        with self.assertRaises(BadSeal):
            net.Rendezvous("c0" * 8, b"x" * 32, "origin", clone).fetch()

    def test_git_remote_is_asked_soon_and_then_less_and_less(self):
        link, clock, asked = self.link(self.url), [1000.0], []

        def ask():
            asked.append(clock[0] - 1000)
            raise RuntimeError("no network")
        with mock.patch.object(link, "from_git", ask), mock.patch.object(worker, "race", lambda *a, **k: ""), \
                mock.patch.object(worker, "discover", lambda *a: []), mock.patch.object(worker.time, "monotonic", lambda: clock[0]):
            while clock[0] < 1500:
                with self.assertRaises(worker.LinkDown):
                    link.find()
                clock[0] += 5
        self.assertEqual(asked, [0, 10, 30, 70, 150, 270, 390])

    def test_lan_is_preferred_over_the_tunnel(self):
        link = self.link(self.url)
        link.url = "https://some.trycloudflare.com"
        link.prefer_lan()
        self.assertEqual(link.url, self.url)

    def test_race_takes_the_first_good_answer(self):
        def check(u):
            time.sleep({"slow": 2, "bad": 0, "good": 0.05}[u])
            return u != "bad"
        start = time.monotonic()
        self.assertEqual(net.race(["slow", "bad", "good"], check, stagger=0.01), "good")
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(net.race([], check), "")

    def test_tunnel_address_is_not_the_api_address_of_an_error(self):
        self.assertEqual(net.tunnel_address('failed: Post "https://api.trycloudflare.com/tunnel": timeout'), "")
        self.assertEqual(net.tunnel_address("|  https://odd-name-here.trycloudflare.com  |"), "https://odd-name-here.trycloudflare.com")

    def test_keeper_replaces_a_dead_tunnel_and_spreads_the_news(self):
        cfg = self.h.cfg
        cfg.update(tunnel=True, tunnel_url="https://old.trycloudflare.com", tunnel_pid=1, tunnel_ident="before the reboot")
        keeper = hub_mod.Keeper(self.h, lambda: None, scratch("home"))
        self.assertNotIn("tunnel_url", cfg)
        with self.assertRaisesRegex(ValueError, "tunnel is not up yet"):
            self.h.create_invite("X", "ml-engineer", None)
        sent = []
        with mock.patch.object(net.Tunnel, "start", lambda t, port: t.cfg.update(tunnel_url="https://new.trycloudflare.com") or "new"), \
                mock.patch.object(hub_mod.Rendezvous, "publish", lambda r, hubs: sent.append(hubs)):
            keeper.tick()
            keeper.next_tunnel = float("inf")
            keeper.tick()
        self.assertEqual(self.h.hubs[-1], "https://new.trycloudflare.com")
        self.assertEqual(sent, [self.h.hubs], "published once, not on every tick")
        self.assertIn("https://new.trycloudflare.com", read_code(self.h.create_invite("X", "ml-engineer", None)["join"])[3])


if __name__ == "__main__":
    unittest.main()
