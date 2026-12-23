"""Test the Mac app's startup script with fake Docker, Colima and dashboard commands."""
from pathlib import Path
import os
import signal
import socket
import subprocess
import tempfile
import time
import unittest

START = Path(__file__).resolve().parents[1] / "mac" / "start.sh"

DOCKER = """#!/bin/bash
[[ $DOCKER_CONTEXT == colima-rattle && -z ${DOCKER_HOST:-} ]] || exit 9
case "$1" in
  info) [[ ! -f "$FAKE/docker-hangs" ]] || exec sleep 60; [[ -f "$FAKE/vm-up" ]] ;;
  image) [[ ! -f "$FAKE/no-image" ]] ;;
esac
"""
COLIMA = """#!/bin/bash
echo "$*" >> "$FAKE/colima-calls"
[[ ! -f "$FAKE/vm-broken" ]] || exit 1
touch "$FAKE/vm-up"
"""
DASHBOARD = """#!/bin/bash
echo $$ >> "$FAKE/servers"
[[ ! -f "$FAKE/dashboard-broken" ]] || { echo "Traceback: boom" >&2; exit 1; }
cd "$FAKE/site"
exec python3 -m http.server --bind 127.0.0.1 "$2"
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StartTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        # A space in the path catches missing quotes.
        self.fake = Path(folder.name) / "fake files"
        for name, text in (("bin/docker", DOCKER), ("bin/colima", COLIMA),
                           ("repo/scripts/dashboard", DASHBOARD)):
            path = self.fake / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755)
        (self.fake / "site").mkdir()
        self.page("<title>EasyAFK clients</title>")
        self.port = free_port()
        self.addCleanup(self.stop_servers)

    def page(self, text):
        (self.fake / "site/index.html").write_text(text)

    def servers(self):
        path = self.fake / "servers"
        return [int(line) for line in path.read_text().split()] if path.exists() else []

    def stop_servers(self):
        for pid in self.servers():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def start(self, step):
        # Finder gives apps a minimal PATH, so this test does too.
        env = dict(HOME=str(self.fake), PATH="/usr/bin:/bin:/usr/sbin:/sbin", FAKE=str(self.fake),
                   EASYAFK_BIN=str(self.fake / "bin"), EASYAFK_PORT=str(self.port),
                   EASYAFK_PROBE_SECONDS="2",
                   DOCKER_HOST="tcp://192.0.2.1:2375")
        return subprocess.run([str(START), step, str(self.fake / "repo")], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_vm_starts_only_when_stopped(self):
        self.assertEqual(self.start("vm").returncode, 0)
        self.assertEqual(self.start("vm").returncode, 0)
        self.assertEqual((self.fake / "colima-calls").read_text(), "start rattle\n")

    def test_vm_failure_is_readable(self):
        (self.fake / "vm-broken").touch()
        result = self.start("vm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker VM did not start", result.stderr)

    def test_frozen_docker_does_not_hang(self):
        (self.fake / "docker-hangs").touch()
        result = self.start("vm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("colima restart rattle", result.stderr)

    def test_missing_image_names_the_setup_command(self):
        (self.fake / "vm-up").touch()
        (self.fake / "no-image").touch()
        result = self.start("vm")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scripts/offline setup", result.stderr)

    def test_second_start_reuses_the_server(self):
        for _ in range(2):
            result = self.start("dashboard")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.servers()), 1)

    def test_server_outlives_the_app(self):
        self.assertEqual(self.start("dashboard").returncode, 0)
        pid = self.servers()[0]
        self.assertEqual(os.getsid(pid), pid)
        os.kill(pid, 0)

    def test_dashboard_crash_is_reported_quickly(self):
        (self.fake / "dashboard-broken").touch()
        started = time.monotonic()
        result = self.start("dashboard")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("boom", result.stderr)
        self.assertLess(time.monotonic() - started, 15)

    def test_other_program_on_the_port(self):
        self.page("<title>Something else</title>")
        other = subprocess.Popen(["python3", "-m", "http.server", "--bind", "127.0.0.1", str(self.port)],
                                 cwd=self.fake / "site", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        for _ in range(50):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    break
            time.sleep(.1)
        result = self.start("dashboard")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Another program", result.stderr)
        self.assertEqual(self.servers(), [])

    def test_missing_repo(self):
        (self.fake / "repo/scripts/dashboard").unlink()
        result = self.start("dashboard")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("mac/build.sh", result.stderr)


if __name__ == "__main__":
    unittest.main()
