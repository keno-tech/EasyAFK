"""Run the dashboard for the Windows launcher and relay saved-account requests to it.

The launcher owns this process's input and output, one JSON line per message:
  out  request {"id": 1, "args": ["session", "42"]}
  in   {"id": 1, "code": 0, "out": "...", "err": ""}   the answer
  in   {"changed": true}                               the saved accounts changed
Sessions stay in pipes and memory. They are never an argument, an environment value or a file.
When the launcher closes the input, clients stop too: Windows shuts down an unused Linux.
"""
import itertools
import json
import os
from pathlib import Path
import queue
import re
import socketserver
import subprocess as sp
import sys
import tempfile
import threading
import time

HELPER = Path(__file__).resolve().parent / "easyafk-accounts"
REQUESTS = re.compile(r"list|add|(session|remove|joined) [1-9][0-9]{0,18}|play [1-9][0-9]{0,18} [1-9][0-9]{0,18}")
CLOSED = {"code": 1, "out": "", "err": "EasyAFK was closed on Windows."}
STOP_SECONDS = 25


class Launcher:
    """The Windows end of the pipe. Any number of requests can wait at once."""
    def __init__(self, changed):
        self.changed = changed
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.waiting = {}
        self.closed = False

    def ask(self, args):
        answer = queue.SimpleQueue()
        with self.lock:
            if self.closed:
                return CLOSED
            number = next(self.ids)
            self.waiting[number] = answer
            print("request " + json.dumps({"id": number, "args": args}), flush=True)
        return answer.get()

    def listen(self, stream):
        """Deliver answers until the launcher closes the pipe."""
        for line in stream:
            try:
                # .NET Framework writes a byte order mark first when Windows uses UTF-8 as its system encoding.
                message = json.loads(line.removeprefix(b"\xef\xbb\xbf"))
            except ValueError:
                continue
            if message.get("changed"):
                self.changed()
                continue
            with self.lock:
                answer = self.waiting.pop(message.get("id"), None)
            if answer:
                answer.put({key: message.get(key, CLOSED[key]) for key in CLOSED})
        with self.lock:
            self.closed = True
            for answer in self.waiting.values():
                answer.put(CLOSED)


class Relay(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            args = json.loads(self.rfile.readline(4096))
            if not REQUESTS.fullmatch(" ".join(args)):
                raise ValueError
        except (TypeError, ValueError):
            return
        try:
            self.wfile.write(json.dumps(self.server.launcher.ask(args)).encode() + b"\n")
        except OSError:
            pass  # The dashboard stopped waiting.


class RelayServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def quiet(*command, timeout=30):
    try:
        return sp.run(command, stdin=sp.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, sp.SubprocessError):
        return None


def stop_clients():
    """Let each client leave its game. Stop any that are left without their launcher."""
    mine = ["-u", str(os.getuid()), "-f", r"dashboard/launch\.py"]
    quiet("pkill", "-TERM", *mine)
    deadline = time.monotonic() + STOP_SECONDS
    while time.monotonic() < deadline:
        found = quiet("pgrep", *mine)
        if not found or found.returncode:
            break
        time.sleep(.5)
    left = quiet("docker", "ps", "-q", "--filter", "label=tonic.dashboard=local")
    if left and left.stdout.split():
        quiet("docker", "stop", "-t", "5", *left.stdout.split(), timeout=60)


def main():
    with tempfile.TemporaryDirectory(prefix="easyafk-") as folder:  # Only this user can open it.
        stamp, address = Path(folder) / "changed", str(Path(folder) / "accounts.sock")
        stamp.touch()
        launcher = Launcher(changed=lambda: os.utime(stamp))
        with RelayServer(address, Relay) as relay:
            relay.launcher = launcher
            threading.Thread(target=relay.serve_forever, daemon=True).start()
            server = sp.Popen(["./scripts/dashboard"], stdin=sp.DEVNULL, env=dict(
                os.environ, EASYAFK_SIGNIN=str(HELPER), EASYAFK_SOCKET=address, EASYAFK_ACCOUNTS=str(stamp)))

            def listen():
                try:
                    # If the dashboard dies first, this thread is still reading.
                    # Keep the interpreter's own stdin free for clean shutdown.
                    with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as stream:
                        launcher.listen(stream)
                finally:
                    server.terminate()

            threading.Thread(target=listen, daemon=True).start()
            code = server.wait()
            relay.shutdown()
        if launcher.closed:
            stop_clients()
    return code


if __name__ == "__main__":
    sys.exit(main())
