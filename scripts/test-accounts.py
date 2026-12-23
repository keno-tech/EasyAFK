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
import saved_accounts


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

    @patch.object(server, "docker", return_value="colima-rattle")
    @patch.object(server.subprocess, "Popen")
    def test_launch_saved_account(self, spawn, docker):
        jobs = server.Launches()
        self.assertTrue(jobs.start(dict(self.body, user="42"))["ok"])
        self.assertEqual(spawn.call_args.args[0][2:], ["--account", "42", self.body["place"]])
        spawn.return_value.poll.return_value = saved_accounts.REJECTED
        self.assertEqual(jobs.status([])["state"], "expired")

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
                        dict(place="123&"), dict(extra=True), dict(user="0"), dict(user=5), dict(user="1;ls"), dict(user=None)]:
            with self.assertRaises(ValueError):
                server.open_account(dict(self.body, **invalid))
        docker.assert_not_called()

    def fake_helper(self, script):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "Sign in"
        path.write_text("#!/bin/bash\n" + script)
        path.chmod(0o755)
        store = Path(folder.name) / "accounts.dat"
        for change in (patch.dict("os.environ", EASYAFK_SIGNIN=str(path)), patch.object(saved_accounts, "STORE", store),
                       patch.object(saved_accounts.sys, "platform", "darwin")):
            change.start()
            self.addCleanup(change.stop)
        return Path(folder.name)

    def finish(self, saved):
        saved.proc.wait(10)
        return saved.status()

    def test_session_goes_only_to_the_launcher(self):
        self.fake_helper('[[ "$*" == "session 42" ]] && echo secret-value')
        self.assertEqual(saved_accounts.session("42"), "secret-value")
        with self.assertRaises(SystemExit):
            saved_accounts.session("42; id")

    def test_session_problems(self):
        for code in (3, 1):
            self.fake_helper(f"echo partial; exit {code}")
            with self.assertRaises(SystemExit) as stopped:
                saved_accounts.session("42")
            self.assertEqual(stopped.exception.code == saved_accounts.REJECTED, code == 3)

    def test_sign_in_window(self):
        folder = self.fake_helper('while [[ ! -f "${0%/*}/go" ]]; do sleep .05; done; echo \'{"id": "42", "name": "Alice"}\'')
        saved = saved_accounts.SavedAccounts()
        self.assertIsNone(saved.status())
        serial = saved.sign_in()["serial"]
        self.assertEqual(saved.status(), dict(serial=serial, state="pending"))
        self.assertIn("error", saved.sign_in())
        (folder / "go").touch()
        self.assertEqual(self.finish(saved), dict(serial=serial, state="saved", account=dict(id="42", name="Alice")))
        self.assertGreater(saved.sign_in()["serial"], serial)
        self.finish(saved)

    def test_sign_in_cancelled_or_failed(self):
        self.fake_helper("exit 130")
        saved = saved_accounts.SavedAccounts()
        saved.sign_in()
        self.assertEqual(self.finish(saved)["state"], "cancelled")
        self.fake_helper("echo 'Could not reach Roblox.' >&2; exit 1")
        saved.sign_in()
        self.assertEqual(self.finish(saved)["error"], "Could not reach Roblox.")

    def test_list_is_read_only_after_a_change(self):
        folder = self.fake_helper('echo x >> "${0%/*}/calls"; echo \'[{"id": "42", "name": "Alice", "expired": false}]\'')
        saved = saved_accounts.SavedAccounts()
        self.assertEqual(saved.accounts(), [])
        self.assertFalse((folder / "calls").exists())
        (folder / "accounts.dat").touch()
        for _ in range(3):
            self.assertEqual(saved.accounts()[0]["name"], "Alice")
        self.assertEqual((folder / "calls").read_text(), "x\n")

    def test_list_problem_is_shown_and_retried_after_sign_in(self):
        folder = self.fake_helper('[[ $1 == add ]] && { rm "${0%/*}/locked"; echo "{}"; exit; }\n'
                                  '[[ -f "${0%/*}/locked" ]] && { echo noise >&2; echo "Unlock it." >&2; exit 1; }\necho "[1]"')
        saved = saved_accounts.SavedAccounts()
        (folder / "accounts.dat").touch()
        (folder / "locked").touch()
        self.assertEqual((saved.accounts(), saved.problem), ([], "Unlock it."))
        saved.sign_in()
        self.finish(saved)
        self.assertEqual((saved.accounts(), saved.problem), ([1], None))

    def test_forget(self):
        folder = self.fake_helper('echo "$*" > "${0%/*}/args"')
        saved = saved_accounts.SavedAccounts()
        self.assertTrue(saved.forget(dict(op="forget", user="42"))["ok"])
        self.assertEqual((folder / "args").read_text(), "remove 42\n")
        for bad in (dict(op="forget"), dict(op="forget", user="-1"), dict(op="forget", user="42", x=1)):
            with self.assertRaises(ValueError):
                saved.forget(bad)

    def test_launcher_uses_the_saved_session(self):
        with patch.object(launch, "capacity"), patch.object(launch, "prepare", return_value="v"), \
                patch.object(launch, "read_session") as prompt, patch.object(launch, "dialog_session") as dialog, \
                patch.object(saved_accounts, "session", side_effect=SystemExit(3)) as session, \
                tempfile.TemporaryDirectory() as folder, self.assertRaises(SystemExit) as stopped:
            launch.launch("image", Path(folder) / "state", "123", account="42")
        self.assertEqual(stopped.exception.code, 3)
        session.assert_called_once_with("42")
        prompt.assert_not_called()
        dialog.assert_not_called()

    def test_demo_disabled(self):
        with patch.object(server, "open_account") as launch, self.assertRaises(ValueError):
            server.Fleet(["demo"]).handle(self.body)
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
