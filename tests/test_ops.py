import os
import subprocess
import sys
import unittest
from unittest import mock

from helpers import SCRIPT, scratch
from ac import base, net, ops


class Autostart(unittest.TestCase):
    def setUp(self):
        self.home = scratch("login")
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config")})
        env.start()
        self.addCleanup(env.stop)
        if sys.platform == "win32":
            import winreg
            key = r"Software\agent-company-test-%d" % os.getpid()  # never the real login items
            patched = mock.patch.object(ops, "RUN_KEY", key)
            patched.start()
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key)
            self.addCleanup(patched.stop)

    def entry(self, name: str) -> str:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ops.RUN_KEY) as k:
                return winreg.QueryValueEx(k, f"agent-company-{name}")[0]
        return ops._file(name).read_text(encoding="utf-8")

    def test_on_and_off(self):
        self.assertFalse(ops.autostart("hub"))
        self.assertTrue(ops.autostart("hub", True))
        self.assertTrue(ops.autostart("hub"))
        self.assertFalse(ops.autostart("work"), "each has its own switch")
        self.assertIn(str(SCRIPT), self.entry("hub"))
        self.assertFalse(ops.autostart("hub", False))
        self.assertFalse(ops.autostart("hub", False), "off twice is fine")


class ProcessesFromVersion1(unittest.TestCase):
    """1.x wrote pid files without a start time. A pid alone may belong to a stranger by now."""

    def sleeper(self, *words) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", *words])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        base.write_private(base.pid_file("hub"), {"pid": p.pid, "started": 1})
        self.addCleanup(base.pid_file("hub").unlink)
        return p

    def test_old_hub_is_found(self):
        old = self.sleeper("agentcompany.py")
        self.assertEqual(base.running("hub"), old.pid)

    def test_stranger_is_left_alone(self):
        self.sleeper()
        self.assertEqual(base.running("hub"), 0)


class TunnelProcess(unittest.TestCase):
    def test_hub_stopping_in_the_middle_of_a_tunnel_start_leaves_a_trace(self):
        """Otherwise cloudflared keeps running and nothing knows about it."""
        cfg, saved = {}, {}
        tunnel = net.Tunnel(cfg, lambda: saved.update(cfg))
        started = []

        def spawn(*a, **k):
            started.append(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]))
            return started[0].pid
        with mock.patch.object(net, "cloudflared_bin", lambda: "x"), mock.patch.object(net, "spawn_detached", spawn), \
                mock.patch.object(net, "tail", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            tunnel.start(1)
        self.assertEqual(tunnel.url(), "")
        self.assertTrue(net.Tunnel(saved, lambda: None).stop())
        self.assertIsNotNone(started[0].wait(10))


class Install(unittest.TestCase):
    def test_copy_works_and_an_update_leaves_no_old_files(self):
        home = scratch("home")
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "AGENTCOMPANY_HOME": str(home / "data")}

        def run(script, *args):
            return subprocess.run([sys.executable, str(script), *args], env=env, capture_output=True, text=True, check=True).stdout
        dest = home / ".claude" / "skills" / "agent-company"
        dest.mkdir(parents=True)
        (dest / "from-1.x.py").write_text("old")
        self.assertIn("installed 2.", run(SCRIPT, "install"))
        self.assertFalse((dest / "from-1.x.py").exists())
        self.assertEqual([p.name for p in dest.parent.iterdir()], ["agent-company"], "no temporary folders stay")
        self.assertIn("already installed", run(dest / "scripts" / "agentcompany.py", "install"))


if __name__ == "__main__":
    unittest.main()
