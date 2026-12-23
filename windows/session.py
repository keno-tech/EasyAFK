"""Hand one saved session from the Windows launcher to one client terminal.

The session waits in a pipe, so it stays in kernel memory. It is never an argument,
an environment value or a file. Runs beside the pinned checkout, not inside it.
"""
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys

LIMIT = 16384


def folder(token):
    if not re.fullmatch("[0-9a-f]{32}", token):
        raise SystemExit("Invalid handoff.")
    return Path("/dev/shm") / ("easyafk-" + token)


def offer(token):
    """Hold the session from stdin until a client takes it or the launcher closes stdin."""
    home = folder(token)
    session = sys.stdin.buffer.readline(LIMIT + 1)
    # .NET Framework writes this mark first when Windows uses UTF-8 as its system encoding.
    session = session.removeprefix(b"\xef\xbb\xbf")
    if not session.endswith(b"\n"):
        raise SystemExit("Invalid session.")
    home.mkdir(mode=0o700)
    try:
        os.mkfifo(home / "session", 0o600)
        # Read-write, so opening does not wait for the client and the data stays queued.
        pipe = os.open(home / "session", os.O_RDWR)
        os.write(pipe, session)
        print("ready", flush=True)
        sys.stdin.buffer.read()
    finally:
        shutil.rmtree(home, ignore_errors=True)


def take(token):
    """Read an offered session once."""
    path = folder(token) / "session"
    data = b""
    try:
        pipe = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            path.unlink()
            while not data.endswith(b"\n"):
                chunk = os.read(pipe, LIMIT)
                if not chunk:
                    raise OSError
                data += chunk
        finally:
            os.close(pipe)
    except OSError:
        raise SystemExit("The saved session is no longer available. Start the client from EasyAFK again.")
    return data[:-1].decode("ascii")


def use(token, place):
    """Run the normal launcher, with the saved session in place of its hidden prompt."""
    sys.path.insert(0, "dashboard")
    import launch
    launch.read_session = lambda: take(token)
    image, state = launch.local()
    launch.launch(image, state, place)


if __name__ == "__main__":
    def terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGHUP, terminate)
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "offer":
            offer(sys.argv[2])
        elif len(sys.argv) == 4 and sys.argv[1] == "use" and re.fullmatch("[1-9][0-9]{0,18}", sys.argv[3]):
            use(sys.argv[2], sys.argv[3])
        else:
            raise SystemExit("Start clients from the EasyAFK window.")
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (subprocess.SubprocessError, OSError, ValueError):
        raise SystemExit("Launch failed. Check local Docker, installation integrity and available resources.")
