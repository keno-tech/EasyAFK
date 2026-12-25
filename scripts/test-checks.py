"""Test security checks completed in the Roblox app. Uses a fake helper and log, never Roblox."""
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import checks
import rejoin
import saved_accounts
import server

LINE = "2026-01-01T00:00:00Z [FLog::GameJoinLoadTime] Report game_join_loadtime: sid:a, placeid:7, userid:{}, universeid:9, \n"


class LogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write(self, text, name="1_Player_a_last.log"):
        with (self.folder / name).open("a") as file:
            file.write(text)

    def test_only_later_joins_count(self):
        self.write(LINE.format(11))
        log = checks.AppLog(self.folder)
        self.assertEqual(log.joined(), set())
        self.write("noise userid:33\n" + LINE.format(22))
        self.write(LINE.format(44), "2_Player_b_last.log")
        self.write(LINE.format(55), "2_Player_b_CrashHandler_last.txt")
        self.assertEqual(log.joined(), {"22", "44"})
        self.assertEqual(log.joined(), set())

    def test_growing_line_is_read_when_whole(self):
        log = checks.AppLog(self.folder)
        line = LINE.format(1234)
        cut = line.index("1234") + 2
        self.write(line[:cut])
        self.assertEqual(log.joined(), set())  # Not account 12.
        self.write(line[cut:])
        self.assertEqual(log.joined(), {"1234"})

    def test_no_roblox_app(self):
        self.assertEqual(checks.AppLog(self.folder / "missing").joined(), set())


class CheckTests(LogTests):
    test_only_later_joins_count = test_growing_line_is_read_when_whole = test_no_roblox_app = None

    def setUp(self):
        super().setUp()
        self.passed = []
        self.checks = checks.Checks(self.passed.append, self.folder)
        for change in (patch.object(checks, "LOOK_EVERY", .02), patch.object(checks.sys, "platform", "darwin"), patch.object(saved_accounts, "helper", self.helper)):
            change.start()
            self.addCleanup(change.stop)
        self.script("exit 0")

    def helper(self):
        return str(self.folder / "helper")

    def script(self, text):
        path = Path(self.helper())
        path.write_text("#!/bin/bash\n" + text)
        path.chmod(0o755)

    def reach(self, state):
        end = time.monotonic() + 5
        while self.checks.status()["state"] != state:
            self.assertLess(time.monotonic(), end, self.checks.status())
            time.sleep(.01)
        return self.checks.status()

    def test_joins_again_after_the_check(self):
        self.script('echo "$*" > "${0%/*}/args"')
        serial = self.checks.open("c1", "42", 777)["serial"]
        self.assertEqual(self.reach("app"), dict(serial=serial, id="c1", state="app"))
        self.assertEqual((self.folder / "args").read_text(), "play 42 777\n")
        self.write(LINE.format(43))
        time.sleep(.1)
        self.assertEqual(self.passed, [])  # Another account in the Roblox app.
        self.write(LINE.format(42))
        self.reach("passed")
        time.sleep(.05)
        self.assertEqual(self.passed, ["c1"])

    def test_the_windows_app_reads_the_log_itself(self):
        self.script('echo "$*" >> "${0%/*}/args"; [[ $1 != joined || ! -f "${0%/*}/in" ]] || echo yes')
        with patch.object(checks.sys, "platform", "linux"):
            self.checks.open("c1", "42", 777)
        self.reach("app")
        time.sleep(.2)
        self.assertEqual(self.passed, [])
        (self.folder / "in").touch()
        self.reach("passed")
        self.assertEqual((self.folder / "args").read_text().splitlines()[:2], ["play 42 777", "joined 42"])

    def test_one_window_at_a_time(self):
        self.script('while [[ ! -f "${0%/*}/go" ]]; do sleep .02; done')
        self.checks.open("c1", "42", 777)
        self.assertEqual(self.checks.status()["state"], "window")
        self.assertIn("error", self.checks.open("c2", "43", 777))
        (self.folder / "go").touch()
        self.reach("app")

    def test_a_newer_check_replaces_the_last(self):
        self.checks.open("c1", "42", 777)
        self.reach("app")
        self.checks.open("c2", "43", 777)
        self.assertEqual(self.reach("app")["id"], "c2")
        time.sleep(.1)
        self.write(LINE.format(42) + LINE.format(43))
        self.reach("passed")
        time.sleep(.1)
        self.assertEqual(self.passed, ["c2"])

    def test_how_it_can_end(self):
        for code, state in ((130, "cancelled"), (3, "expired"), (1, "failed")):
            self.script(f"echo noise >&2; echo 'Install it.' >&2; exit {code}")
            self.checks.open("c1", "42", 777)
            self.assertEqual(self.reach(state).get("error"), "Install it." if code == 1 else None)
        self.script("exit 0")
        with patch.object(checks, "GIVE_UP", 0):
            self.checks.open("c1", "42", 777)
            self.reach("late")
        self.assertEqual(self.passed, [])


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.fleet = server.Fleet([])
        self.worker = server.Worker("c1", "Alice", False)
        self.worker.recent = lambda age: {"state": "running", "place_id": 777}
        self.fleet.workers = {"c1": self.worker}
        self.fleet.checks = unittest.mock.Mock()
        self.fleet.checks.open.return_value = {"ok": True}
        platform = patch.object(server.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)

    def wait_for_check(self):
        self.fleet.supervisor.plans = {"c1": rejoin.Plan("stopped", 0, 777, reason="security")}

    def test_only_a_waiting_client(self):
        body = dict(op="check", id="c1", user="42")
        self.assertIn("error", self.fleet.handle(body))
        self.wait_for_check()
        self.assertTrue(self.fleet.handle(body)["ok"])
        self.fleet.checks.open.assert_called_once_with("c1", "42", 777)
        self.assertIn("error", self.fleet.handle(dict(body, id="gone")))
        for bad in (dict(user="0"), dict(user=42), dict(user="1;ls"), dict(place="7"), dict(id=["c1"])):
            with self.assertRaises(ValueError):
                self.fleet.handle(dict(body, **bad))

    def test_passing_asks_to_join_once(self):
        self.wait_for_check()
        self.fleet.passed("c1")
        plan = self.fleet.supervisor.plans["c1"]
        self.assertEqual((plan.phase, plan.place, plan.asked), ("lost", 777, True))
        self.fleet.passed("c1")  # Already joining, or gone.
        self.assertIs(self.fleet.supervisor.plans["c1"], plan)
        self.fleet.passed("gone")


if __name__ == "__main__":
    unittest.main()
