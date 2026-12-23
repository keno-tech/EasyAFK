"""Exercise the Windows saved-session handoff without WSL, Docker or a credential."""
import os
from pathlib import Path
import stat
import subprocess as sp
import sys
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "windows/session.py"
sys.path[:0] = [str(ROOT / "windows"), str(ROOT / "dashboard")]
import launch
import session

VALUE = "_|WARNING:-DO-NOT-SHARE-THIS.|_" + "A" * 3000


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.token = uuid.uuid4().hex
        self.home = session.folder(self.token)

    def offer(self, value=VALUE):
        process = sp.Popen([sys.executable, str(SCRIPT), "offer", self.token], stdin=sp.PIPE, stdout=sp.PIPE)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.stdin.close)
        process.stdin.write(value.encode() + b"\n")
        process.stdin.flush()
        self.assertEqual(process.stdout.readline(), b"ready\n")
        return process

    def test_session_is_private_and_used_once(self):
        process = self.offer()
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertTrue(stat.S_ISFIFO((self.home / "session").stat().st_mode))
        self.assertEqual(session.take(self.token), VALUE)
        with self.assertRaises(SystemExit):
            session.take(self.token)
        process.stdin.close()
        self.assertEqual(process.wait(10), 0)
        self.assertFalse(self.home.exists())

    def test_closing_the_launcher_withdraws_the_session(self):
        process = self.offer()
        process.stdin.close()
        self.assertEqual(process.wait(10), 0)
        self.assertFalse(self.home.exists())
        with self.assertRaises(SystemExit):
            session.take(self.token)

    def test_byte_order_mark_is_dropped(self):
        self.offer("\ufeffvalue")
        self.assertEqual(session.take(self.token), "value")

    def test_accounts_do_not_mix(self):
        self.offer("first")
        first, self.token = self.token, uuid.uuid4().hex
        self.offer("second")
        self.assertEqual(session.take(self.token), "second")
        self.assertEqual(session.take(first), "first")

    def test_launcher_reads_the_saved_session(self):
        self.offer()
        seen = []
        prompt = launch.read_session
        self.addCleanup(setattr, launch, "read_session", prompt)
        with patch.object(launch, "local", return_value=("image", "state")), \
                patch.object(launch, "launch", lambda *args: seen.append((*args, launch.read_session()))):
            session.use(self.token, "123")
        self.assertEqual(seen, [("image", "state", "123", VALUE)])

    def test_rejects_bad_arguments(self):
        for args in (["offer", "../x"], ["use", self.token, "0"], ["use", self.token, "1; id"], []):
            result = sp.run([sys.executable, str(SCRIPT), *args], stdin=sp.DEVNULL, capture_output=True, cwd=ROOT)
            self.assertEqual(result.returncode, 1, args)
            self.assertNotIn(b"Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
