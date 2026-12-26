"""Test the Linux side of the Windows app with a fake launcher and dashboard. Needs no WSL, Docker or account."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import checks
import saved_accounts
import server

SECRET = "_|WARNING:-DO-NOT-SHARE-THIS.|_" + "A" * 3000
# Reports the environment the real dashboard would get, then waits like it does.
DASHBOARD = r"""#!/usr/bin/env python3
import os
from pathlib import Path
import time

Path("env.tmp").write_text("".join(f"{k}={v}\n" for k, v in os.environ.items() if k.startswith("EASYAFK_")))
Path("env.tmp").rename("env")
while not Path("crash").exists():
    time.sleep(.05)
raise SystemExit(1)
"""
DOCKER = """#!/bin/bash
echo "$*" >> "$FAKE/docker-calls"
[[ $1 != ps ]] || echo abc
"""
PROCESS_TOOL = """#!/bin/bash
echo "${0##*/} $*" >> "$FAKE/process-calls"
[[ ${0##*/} == pkill ]]
"""


@unittest.skipUnless(sys.platform == "linux", "The Windows launcher runs its dashboard in Linux")
class WindowsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        for name, text in (("scripts/dashboard", DASHBOARD), ("bin/docker", DOCKER),
                           ("bin/pkill", PROCESS_TOOL), ("bin/pgrep", PROCESS_TOOL),
                           ("easyafk-accounts", (ROOT / "windows/accounts.py").read_text())):
            path = self.home / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        # The real shutdown commands target every client owned by this user. Never fall back to the host PATH.
        (self.home / "bin/python3").symlink_to(sys.executable)
        shutil.copy(ROOT / "windows/host.py", self.home / "dashboard-host.py")
        self.host = sp.Popen([sys.executable, "-u", "dashboard-host.py"], cwd=self.home, stdin=sp.PIPE, stdout=sp.PIPE,
                             env=dict(os.environ, FAKE=str(self.home), PATH=str(self.home / "bin")))
        self.addCleanup(self.stop)
        self.wait(self.home / "env")
        env = dict(line.split("=", 1) for line in (self.home / "env").read_text().splitlines())
        store = patch.object(saved_accounts, "STORE", Path(env["EASYAFK_ACCOUNTS"]))
        for change in (patch.dict("os.environ", env), store):
            change.start()
            self.addCleanup(change.stop)

    def stop(self):
        if not self.host.stdin.closed:
            self.host.stdin.close()
        self.host.wait(30)
        self.host.stdout.close()

    def wait(self, path):
        for _ in range(200):
            if path.exists():
                return
            time.sleep(.05)
        self.fail(f"{path} never appeared")

    def request(self):
        line = self.host.stdout.readline()
        self.assertTrue(line.startswith(b"request "), line)
        return json.loads(line[8:])

    def answer(self, request, code=0, out="", err="", mark=b""):
        reply = dict(id=request["id"], code=code, out=out, err=err)
        self.host.stdin.write(mark + json.dumps(reply).encode() + b"\n")
        self.host.stdin.flush()

    def helper(self, *args):
        process = sp.Popen([saved_accounts.helper(), *args], stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE)
        self.addCleanup(process.communicate)
        return process

    def test_a_session_reaches_only_the_client_that_asked(self):
        first, second = self.helper("session", "1"), None
        one = self.request()
        second = self.helper("session", "2")
        two = self.request()
        self.assertEqual((one["args"], two["args"]), (["session", "1"], ["session", "2"]))
        self.answer(two, out="other", mark=b"\xef\xbb\xbf")
        self.answer(one, out=SECRET)
        self.assertEqual(first.communicate(timeout=10)[0].decode(), SECRET + "\n")
        self.assertEqual(second.communicate(timeout=10)[0], b"other\n")

    def test_rejected_and_cancelled_keep_their_codes(self):
        for code, text in ((saved_accounts.REJECTED, "Sign in again."), (saved_accounts.CANCELLED, "")):
            process = self.helper("add")
            self.answer(self.request(), code=code, err=text)
            self.assertEqual(process.communicate(timeout=10)[1].decode().strip(), text)
            self.assertEqual(process.returncode, code)

    def test_security_check_goes_through_windows(self):
        passed = []
        security = checks.Checks(passed.append)
        with patch.object(checks, "LOOK_EVERY", .05):
            self.assertTrue(security.open("c1", "42", 777)["ok"])
            play = self.request()
            self.assertEqual(play["args"], ["play", "42", "777"])
            self.answer(play)
            for said in ("", "yes"):
                look = self.request()
                self.assertEqual(look["args"], ["joined", "42"])
                self.assertEqual(passed, [])
                self.answer(look, out=said)
            for _ in range(100):
                if passed:
                    break
                time.sleep(.05)
        self.assertEqual((passed, security.status()["state"]), (["c1"], "passed"))

    def test_dashboard_sees_accounts_without_sessions(self):
        saved = saved_accounts.SavedAccounts()
        self.assertEqual(server.sys.platform, "linux")
        with patch.object(server.Fleet, "snapshot", return_value=[]):
            fleet = server.Fleet([])
            self.addCleanup(fleet.pool.shutdown)
            fleet.saved = saved
            with patch.object(saved, "accounts", return_value=[]):
                listed = fleet.handle(dict(op="list"))
        self.assertTrue(listed["canLaunch"] and listed["nativePrompt"] and listed["canSignIn"] and listed["canCheck"])

    def test_dashboard_reads_the_list_again_after_a_change(self):
        from concurrent.futures import ThreadPoolExecutor
        saved = saved_accounts.SavedAccounts()
        with ThreadPoolExecutor(1) as pool:
            for name in ("Alice", "Bob"):
                reading = pool.submit(saved.accounts)
                self.answer(self.request(), out=json.dumps([dict(id="42", name=name, expired=False)]))
                self.assertEqual(reading.result(10)[0]["name"], name)
                self.assertEqual(saved.accounts()[0]["name"], name)  # Unchanged, so not asked again.
                before = saved.stamp()
                self.host.stdin.write(b'{"changed": true}\n')
                self.host.stdin.flush()
                for _ in range(100):
                    if saved.stamp() != before:
                        break
                    time.sleep(.05)

    def test_unexpected_requests_never_reach_windows(self):
        for args in (["session", "0"], ["session", "1; id"], ["session"], ["put"], [],
                     ["play", "1"], ["play", "1", "0"], ["play", "1", "2", "3"], ["joined"]):
            process = self.helper(*args)
            process.communicate(timeout=10)
            self.assertEqual(process.returncode, 1, args)
        process = self.helper("list")
        self.assertEqual(self.request()["args"], ["list"])
        self.host.stdin.close()
        self.assertIn(b"closed", process.communicate(timeout=10)[1])

    def test_closing_the_launcher_stops_the_clients(self):
        self.host.stdin.close()
        self.host.wait(30)
        match = rf"-u {os.getuid()} -f dashboard/launch\.py"
        self.assertEqual((self.home / "process-calls").read_text().splitlines(),
                         [f"pkill -TERM {match}", f"pgrep {match}"])
        self.assertEqual((self.home / "docker-calls").read_text().splitlines()[-1], "stop -t 5 abc")

    def test_a_crashed_dashboard_leaves_the_clients(self):
        (self.home / "crash").touch()
        self.assertGreater(self.host.wait(10), 0)  # Exit with a failure code, not a Python abort.
        self.assertFalse((self.home / "process-calls").exists())
        self.assertFalse((self.home / "docker-calls").exists())


class SetupTests(unittest.TestCase):
    def test_the_launcher_can_find_the_pinned_version(self):
        setup = (ROOT / "windows/setup.sh").read_text()
        self.assertEqual(len(re.findall("revision=([0-9a-f]{40})", setup)), 1)
        self.assertRegex((ROOT / "windows/Program.cs").read_text(), re.escape('"revision=([0-9a-f]{40})"'))


if __name__ == "__main__":
    unittest.main()
