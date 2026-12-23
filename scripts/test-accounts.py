"""Test account shortcuts without opening Terminal or contacting Roblox."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import server
import launch
import profile_lock


class AccountTests(unittest.TestCase):
    body = dict(op="launch", name="Test_01", place="1234567890123456789")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = patch.object(profile_lock, "DIRECTORY", Path(folder.name))
        directory.start()
        self.addCleanup(directory.stop)

    @patch.object(server.subprocess, "run")
    def test_busy_label(self, run):
        with profile_lock.reserve("test_01"), profile_lock.reserve("Other"):
            self.assertIn("already", server.open_account(self.body)["error"])
            with self.assertRaises(profile_lock.AlreadyOpen):
                with profile_lock.reserve("TEST_01"):
                    self.fail("duplicate reservation")
        run.assert_not_called()
        with profile_lock.reserve("Test_01"):
            pass

    def test_cancel_releases_label(self):
        with self.assertRaises(KeyboardInterrupt):
            with profile_lock.reserve("Test_01"):
                raise KeyboardInterrupt
        with profile_lock.reserve("Test_01"), profile_lock.reserve(""), profile_lock.reserve(""):
            pass

    @patch.object(server, "docker", return_value="colima-rattle")
    @patch.object(server.subprocess, "Popen")
    def test_launch(self, spawn, docker):
        jobs = server.Launches()
        self.assertTrue(jobs.start(self.body)["ok"])
        args, opts = spawn.call_args
        self.assertEqual(args[0], [sys.executable, str(server.HERE / "launch.py"),
                                   "--dialog", self.body["place"]])
        self.assertTrue(opts["start_new_session"])
        for channel in ("stdin", "stdout", "stderr"):
            self.assertEqual(opts[channel], subprocess.DEVNULL)
        self.assertEqual(opts["env"]["TONIC_ACCOUNT_LABEL"], "Test_01")
        self.assertEqual(opts["env"]["DOCKER_CONTEXT"], "colima-rattle")
        spawn.return_value.poll.return_value = None
        self.assertEqual(jobs.status([])["state"], "pending")
        self.assertIn("error", jobs.start(dict(self.body, name="Other")))
        spawn.assert_called_once()
        spawn.return_value.poll.return_value = 130
        self.assertEqual(jobs.status([])["state"], "cancelled")
        self.assertTrue(jobs.start(self.body)["ok"])
        self.assertIsNone(jobs.status([{"name": "test_01"}]))
        self.assertTrue(jobs.start(self.body)["ok"])
        spawn.return_value.poll.return_value = 1
        self.assertEqual(jobs.status([])["state"], "failed")

    @patch.object(launch.sp, "run")
    def test_private_prompt(self, run):
        run.return_value.stdout = b"\n"
        with self.assertRaises(SystemExit) as cancelled:
            launch.dialog_session("Test", "123")
        self.assertEqual(cancelled.exception.code, 130)
        run.return_value.stdout = b"x" * 3000 + b"\n"
        self.assertEqual(launch.dialog_session("Test", "123"), "x" * 3000)
        self.assertIn("hidden answer", run.call_args.args[0][2])
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    @patch.object(server, "docker")
    def test_validation(self, docker):
        for invalid in [dict(name="a;ls"), dict(name=""), dict(place="0"), dict(place=123),
                        dict(place="123&"), dict(extra=True)]:
            with self.assertRaises(ValueError):
                server.open_account(dict(self.body, **invalid))
        docker.assert_not_called()

    def test_demo_disabled(self):
        with patch.object(server, "open_account") as launch, self.assertRaises(ValueError):
            server.Fleet(["demo"]).handle(self.body)
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
