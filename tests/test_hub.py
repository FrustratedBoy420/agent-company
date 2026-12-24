import json
import sqlite3
import time
import unittest
from unittest import mock

from helpers import V1, Laptop, hire, hub_mod, kinds, new_hub, scratch


class Flow(unittest.TestCase):
    def setUp(self):
        self.h = new_hub()
        self.addCleanup(self.h.close)
        self.pc = Laptop(self.h, hire(self.h)["id"])

    def status(self, tid=1):
        return self.h.task(tid)["status"]

    def test_task_from_assignment_to_done(self):
        self.h.add_task("Build it", "body", "senior-1")
        want = self.pc.take()
        self.assertEqual((want["task"]["title"], want["again"], self.status()), ("Build it", False, "claimed"))
        self.assertTrue(self.pc.report(want, "review", body="done", pr="https://x/1", branch="w/a")["ok"])
        self.pc.end(want)
        self.h.act(1, "approve")
        self.assertEqual(self.status(), "done")
        self.assertEqual(kinds(self.h, 1), ["ASSIGNED", "CLAIMED", "REVIEW", "APPROVED"])

    def test_dependent_task_waits_and_held_task_waits(self):
        self.h.add_task("A", "", "senior-1")
        self.h.add_task("B", "", "senior-1", depends=[1])
        self.h.add_task("C", "", "senior-1", held=True)
        want = self.pc.take()
        self.pc.report(want, "review")
        self.pc.end(want)
        self.assertNotIn("want", self.pc.sync())
        self.h.act(1, "approve")
        self.assertEqual(self.pc.sync()["want"]["task"]["title"], "B")

    def test_blocked_answer_restarts_with_history(self):
        self.h.add_task("A", "", "senior-1")
        want = self.pc.take()
        self.pc.report(want, "blocked", body="which db?")
        self.pc.end(want)
        self.assertEqual(self.status(), "blocked")
        self.h.act(1, "answer", "postgres")
        want = self.pc.take()
        self.assertTrue(want["again"])
        self.assertIn("postgres", [e["body"] for e in want["events"]])

    def test_senior_reviews_junior(self):
        junior = Laptop(self.h, hire(self.h, "junior-engineer", "Ravi")["id"])
        self.h.add_task("A", "", "junior-1", reviewer="senior-1")
        want = junior.take()
        junior.report(want, "review", branch="w/j")
        self.assertNotIn("want", self.pc.sync(), "the review must wait until the junior's agent has ended")
        junior.end(want)
        look = self.pc.take()
        self.assertEqual((look["type"], look["task"]["branch"]), ("review", "w/j"))
        self.pc.report(look, "changes", body="1. fix")
        self.pc.end(look)
        self.assertEqual(self.status(), "changes")
        want = junior.take()
        junior.report(want, "review")
        junior.end(want)
        look = self.pc.take()
        self.h.act(1, "approve")  # the manager is faster
        self.assertEqual(self.pc.sync()["stop"], [look["run"]])
        self.assertEqual(self.status(), "done")

    def test_failed_agent_blocks_the_task_and_shows_its_last_words(self):
        self.h.add_task("A", "", "senior-1")
        want = self.pc.take()
        self.pc.end(want, detail="agent exited with code 1 without reporting", tail="No API key")
        self.assertEqual(self.status(), "blocked")
        self.assertIn("No API key", self.h.task_events(1)[-1]["body"])

    def test_cancelling_a_task_names_the_tasks_that_wait_for_it(self):
        self.h.add_task("A", "", "senior-1", held=True)
        self.h.add_task("B", "", "senior-1", depends=[1])
        self.assertIn("#2", self.h.act(1, "cancel")["warning"])
        self.assertNotIn("warning", self.h.act(2, "cancel"))

    def test_workflow_scope_warning_before_the_task_fails(self):
        self.pc.sync(version="2", caps={"workflow": False})
        self.assertIn("workflow", self.h.add_task("CI", "add .github/workflows/ci.yml", "senior-1")["warning"])
        self.assertNotIn("warning", self.h.add_task("Docs", "write docs", "senior-1"))


class Trouble(unittest.TestCase):
    """What used to lose tasks and reports."""

    def setUp(self):
        self.dir = scratch("hub")
        self.h = new_hub(self.dir)
        self.addCleanup(lambda: self.h.close())
        self.pc = Laptop(self.h, hire(self.h)["id"])
        self.h.add_task("A", "", "senior-1")

    def status(self, tid=1):
        return self.h.task(tid)["status"]

    def test_lost_reply_offers_the_same_run_again(self):
        first = self.pc.sync()["want"]["run"]
        self.assertEqual(self.pc.sync()["want"]["run"], first)
        self.assertEqual(self.h.one("select count(*) as n from runs")["n"], 1)

    def test_repeated_report_counts_once(self):
        want = self.pc.take()
        a = self.pc.report(want, "review", rid="r1", body="x")
        b = self.pc.report(want, "review", rid="r1", body="x")
        self.assertEqual(a, b)
        self.assertEqual(kinds(self.h, 1).count("REVIEW"), 1)

    def test_hub_restart_during_a_run_changes_nothing(self):
        want = self.pc.take()
        self.h.close()
        self.h = self.pc.h = new_hub(self.dir)
        self.assertEqual(self.pc.sync(), {})
        self.assertTrue(self.pc.report(want, "review")["ok"])
        self.pc.end(want)
        self.assertEqual(self.status(), "review")
        self.assertNotIn("FAILED", kinds(self.h))

    def test_report_after_a_long_outage_still_counts(self):
        want = self.pc.take()
        self.h.links.clear()
        self.h.db.execute("update tasks set status='blocked' where id=1")  # as if someone had given up on it
        self.assertTrue(self.pc.report(want, "review")["ok"])
        self.assertEqual(self.status(), "review")

    def test_cut_off_run_restarts_twice_then_asks_the_manager(self):
        for n in range(hub_mod.MAX_RETRIES):
            self.pc.end(self.pc.take(), "interrupted", detail="reboot")
            self.assertEqual((self.status(), self.h.task(1)["retries"]), ("claimed", n + 1))  # offered again in the same reply
        self.pc.end(self.pc.take(), "interrupted", detail="reboot")
        self.assertEqual(self.status(), "blocked")
        self.assertEqual(kinds(self.h, 1).count("RETRY"), 2)

    def test_reassigned_task_ignores_the_old_laptop(self):
        other = Laptop(self.h, hire(self.h, name="Ben")["id"])
        want = self.pc.take()
        self.h.act(1, "reassign", to="senior-2")
        new = other.take()
        self.assertGreater(new["run"], want["run"])
        late = self.pc.report(want, "review", body="old work")
        self.assertFalse(late["ok"])
        self.assertEqual((self.status(), kinds(self.h, 1)[-1]), ("claimed", "LATE"))
        self.assertEqual(self.pc.sync()["stop"], [want["run"]])

    def test_reassign_to_the_reviewer_does_not_create_a_self_review(self):
        hire(self.h, name="Ben")
        self.h.act(1, "reviewer", to="senior-2")
        self.assertEqual(self.h.act(1, "reassign", to="senior-2")["reviewer"], "manager")

    def test_cancel_reaches_a_laptop_that_was_offline(self):
        want = self.pc.take()
        self.h.links.clear()
        self.h.act(1, "cancel")
        self.assertEqual(self.pc.sync()["stop"], [want["run"]])

    def test_offline_laptop_keeps_its_task_and_the_manager_hears_once(self):
        want = self.pc.take()
        self.h.links.clear()
        self.h.since = 0
        self.h.db.execute("update employees set last_seen=?", (time.time() - hub_mod.LOST_AFTER - 1,))
        self.h.sweep()
        self.h.sweep()
        self.assertEqual((self.status(), kinds(self.h, 1).count("LOST")), ("claimed", 1))
        self.pc.sync()
        self.assertEqual(kinds(self.h, 1)[-1], "RESUMED")
        self.assertTrue(self.pc.report(want, "review")["ok"])

    def test_nobody_is_lost_right_after_a_hub_start(self):
        self.pc.take()
        self.h.db.execute("update employees set last_seen=0")
        self.h.links.clear()
        self.h.sweep()
        self.assertNotIn("LOST", kinds(self.h))

    def test_worker_that_lost_its_memory_gets_the_run_again(self):
        want = self.pc.take()
        fresh = Laptop(self.h, "senior-1", "two")
        self.h.links.clear()
        again = fresh.sync()["want"]
        self.assertEqual((again["run"], again["again"]), (want["run"], True))

    def test_second_laptop_waits_while_the_first_is_busy_and_takes_over_when_idle(self):
        want, twin = self.pc.take(), Laptop(self.h, "senior-1", "two")
        self.assertEqual(twin.sync(), {"notice": "standby", "task": 1})
        self.pc.report(want, "review")
        self.pc.end(want)
        self.assertEqual(twin.sync(), {})
        self.assertEqual(self.pc.sync(), {"notice": "replaced"})

    def test_removed_employee(self):
        want = self.pc.take()
        hire(self.h, "junior-engineer", "Ravi")
        self.h.remove_employee("senior-1")
        self.assertEqual(self.pc.sync(), {"notice": "removed"})
        self.assertEqual((self.status(), self.h.employee("junior-1")["reports_to"]), ("blocked", "manager"))
        self.assertEqual(hire(self.h)["id"], "senior-2", "ids are not used twice")
        self.assertTrue(want)

    def test_only_one_run_at_a_time_is_a_database_rule(self):
        self.pc.take()
        for eid, task in (("senior-1", 99), ("other", 1)):
            with self.assertRaises(sqlite3.IntegrityError):
                self.h.db.execute("insert into runs(id,task_id,employee,type,state) values(1,?,?,'task','offered')", (task, eid))


class Attacks(unittest.TestCase):
    def setUp(self):
        self.h = new_hub()
        self.addCleanup(self.h.close)
        self.pc = Laptop(self.h, hire(self.h)["id"])
        self.h.add_task("A", "", "senior-1")

    def test_recorded_message_cannot_be_sent_again(self):
        want = self.pc.take()
        msg = self.pc.message(reports=[{"id": "n1", "run": want["run"], "kind": "note", "body": "hi"}])
        self.h.sync("senior-1", dict(msg))
        self.assertEqual(self.h.sync("senior-1", dict(msg)), {"again": True})
        self.assertEqual(kinds(self.h).count("NOTE"), 1)

    def test_recording_from_an_old_session_does_not_disturb_the_live_one(self):
        self.pc.sync()
        old = self.pc.message(instance="old", bye=True)
        self.h.links.clear()
        self.pc.sync()
        live = self.h.links["senior-1"]
        self.assertEqual(list(self.h.sync("senior-1", old)), ["session"])
        self.assertIs(self.h.links["senior-1"], live)

    def test_employee_cannot_report_on_a_colleagues_run(self):
        want, other = self.pc.take(), Laptop(self.h, hire(self.h, name="Ben")["id"])
        self.assertFalse(other.report(want, "review")["ok"])
        self.assertFalse(self.pc.report(want, "approve")["ok"], "nobody approves their own task")
        self.assertEqual(self.h.task(1)["status"], "claimed")

    def test_code_works_once_but_the_same_laptop_may_ask_twice(self):
        from ac.wire import Box, read_code
        _, invite, secret, _ = read_code(self.h.create_invite("Eve", "ml-engineer", None)["join"])
        box = Box(secret, "worker")

        def ask(nonce):
            blob = box.seal("join", {"nonce": nonce, "agent": "x", "host": "y"}, bind=invite.encode())
            return box.open("join", self.h.join(invite, blob), bind=blob[-32:])
        first = ask("laptop-a")
        self.assertEqual(ask("laptop-a")["key"], first["key"])
        with self.assertRaises(PermissionError):
            ask("laptop-b")
        Laptop(self.h, first["id"]).sync()
        with self.assertRaises(PermissionError):
            ask("laptop-a")  # spent for good once the laptop has connected

    def test_strange_facts_from_a_laptop_do_not_break_the_dashboard(self):
        for caps in (["x"], "x", {"agent": {"a": [1]}, "evil": "<script>"}, {"workflow": "y" * 9000}):
            self.pc.sync(version="2\n<b>", caps=caps)
            e = self.h.state()["employees"][0]
            self.assertLessEqual(set(e["caps"]), {"agent", "gh", "workflow"})
            self.assertTrue(all(isinstance(v, bool) for v in e["caps"].values()))

    def test_expired_code(self):
        with mock.patch.object(hub_mod, "INVITE_TTL", -1), self.assertRaises(PermissionError):
            hire(self.h, name="Late")


class UpdateFromVersion1(unittest.TestCase):
    def test_tasks_history_and_people_survive(self):
        folder = scratch("v1")
        db = sqlite3.connect(folder / "hub.db")
        db.executescript(V1)
        db.close()
        h = new_hub(folder)
        self.assertTrue((folder / "hub.db.v1-backup").exists())
        self.assertEqual([(t["title"], t["status"]) for t in h.state()["tasks"]], [("Old done", "done"), ("Old running", "ready")])
        self.assertTrue(h.state()["employees"][0]["needs_code"])
        self.assertEqual(hire(h, rejoin="senior-1")["id"], "senior-1")
        want = Laptop(h, "senior-1").take()
        self.assertEqual((want["task"]["title"], want["again"]), ("Old running", True))
        h.close()
        h = new_hub(folder)  # the second start must not migrate again
        self.assertEqual(h.task(2)["status"], "claimed")
        self.assertEqual(json.loads(json.dumps(h.state()))["employees"][0]["needs_code"], 0)
        h.close()


if __name__ == "__main__":
    unittest.main()
