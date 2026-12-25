"""Let the user pass a Roblox security check in Roblox's own Mac app.

The Mac app's helper opens the game's page on roblox.com, signed in as the account. The Play button there
starts the Roblox app, which shows the check to the user. Nothing here sees or answers a check. Once the
Roblox app's log says the account got into a game, the waiting client is told to join again.
"""
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import saved_accounts

LOGS = Path.home() / "Library/Logs/Roblox"
JOINED = re.compile(rb"game_join_loadtime:[^\n]*\buserid:([0-9]+)")
LOOK_EVERY = 1
GIVE_UP = 1800  # Seconds after Play. "Join again" still works afterwards.


class AppLog:
    """Which accounts got into a game in the Roblox app since this was created. Keeps nothing else."""
    def __init__(self, folder):
        self.folder = folder
        self.read = {path: size for path, size in self.files()}

    def files(self):
        for path in self.folder.glob("*_Player_*.log"):
            try:
                yield path, path.stat().st_size
            except OSError:
                pass  # Roblox deletes old logs.

    def joined(self):
        users = set()
        for path, size in self.files():
            start = self.read.get(path, 0)
            if size <= start:
                continue
            try:
                with path.open("rb") as file:
                    file.seek(start)
                    text = file.read(size - start)
            except OSError:
                continue
            whole = text.rfind(b"\n") + 1  # The last line may still be growing.
            self.read = {**self.read, path: start + whole}
            users.update(user.decode() for user in JOINED.findall(text[:whole]))
        return users


class Checks:
    """The one check the user is completing. `passed` is called with the client's ID afterwards."""
    def __init__(self, passed, logs=None):
        self.passed, self.logs = passed, logs
        self.lock = threading.Lock()
        self.proc, self.serial, self.last = None, 0, None

    def open(self, client, user, place):
        path = saved_accounts.helper()
        if not path:
            return {"error": "This needs the EasyAFK app. See the README to install it."}
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return {"error": "Finish or close the open Roblox window first."}
            # A file, because nobody reads a pipe while the window is open and a full one would freeze it.
            errors, log = tempfile.TemporaryFile(), AppLog(self.logs or LOGS)
            try:
                self.proc = subprocess.Popen([path, "play", user, str(place)], stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True)
            except OSError:
                errors.close()
                return {"error": "Could not open the Roblox window."}
            self.serial += 1
            self.last = {"serial": self.serial, "id": client, "state": "window"}
            threading.Thread(target=self.follow, args=(self.proc, errors, log, self.last, user), daemon=True).start()
            return {"ok": True, "serial": self.serial}

    def status(self):
        """window, app, passed, cancelled, expired, failed or late."""
        with self.lock:
            return self.last

    def move(self, check, state, **more):
        """Record progress. False if a newer check has replaced this one."""
        with self.lock:
            if self.last["serial"] != check["serial"]:
                return False
            self.last = {**check, "state": state, **more}
            return True

    def follow(self, proc, errors, log, check, user):
        with errors:
            code = proc.wait()
            errors.seek(0)
            problem = saved_accounts.last_line(errors.read(), "The Roblox window closed unexpectedly.")
        if code:
            states = {saved_accounts.CANCELLED: "cancelled", saved_accounts.REJECTED: "expired"}
            state = states.get(code, "failed")
            self.move(check, state, **({"error": problem} if state == "failed" else {}))
            return
        end = time.monotonic() + GIVE_UP
        while self.move(check, "app"):
            if user in log.joined():
                if self.move(check, "passed"):
                    self.passed(check["id"])
                return
            if time.monotonic() >= end:
                self.move(check, "late")
                return
            time.sleep(LOOK_EVERY)
