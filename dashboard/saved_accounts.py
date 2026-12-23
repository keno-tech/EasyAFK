"""Saved Roblox accounts. The Mac or Windows app's helper owns the encrypted store and the sign-in window.

The dashboard only sees usernames and IDs. launch.py reads a session straight from the helper.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

USER = "[1-9][0-9]{0,18}"
REJECTED = 3
CANCELLED = 130
DEFAULT = "/Applications/EasyAFK.app/Contents/Resources/EasyAFK Sign-in.app/Contents/MacOS/EasyAFK Sign-in"
# Changes whenever the saved accounts do.
STORE = Path(os.getenv("EASYAFK_ACCOUNTS") or Path.home() / "Library/Application Support/EasyAFK/accounts.dat")
RETRY_AFTER = 30


def helper():
    """Path of the helper, or None where saved accounts are unavailable."""
    path = os.getenv("EASYAFK_SIGNIN") or (DEFAULT if sys.platform == "darwin" else "")
    return path if os.access(path, os.X_OK) else None


def last_line(text, fallback):
    """The helper ends with one readable line. macOS frameworks may log more before it."""
    lines = text.decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else fallback


def session(user):
    """The current session of a saved account, checked with Roblox. For launch.py only."""
    path = helper()
    if not path or not re.fullmatch(USER, user):
        raise SystemExit("Saved accounts are unavailable. Open the EasyAFK app again.")
    result = subprocess.run([path, "session", user], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=60)
    if result.returncode == REJECTED:
        raise SystemExit(REJECTED)
    if result.returncode:
        raise SystemExit("Could not check the saved account with Roblox. Try again.")
    return result.stdout.removesuffix(b"\n").decode("ascii")


class SavedAccounts:
    """What the dashboard may know about saved accounts, and the one open sign-in window."""
    def __init__(self):
        self.lock = threading.Lock()
        self.items, self.seen, self.checked = [], None, 0.0
        self.problem = None  # Why saved accounts could not be read, until they can be.
        self.proc, self.serial, self.last = None, 0, None
        self.errors = None

    def stamp(self):
        try:
            info = STORE.stat()
            return info.st_mtime_ns, info.st_ino
        except OSError:
            return None

    def accounts(self):
        path = helper()
        with self.lock:
            stamp = self.stamp()
            if not path or stamp is None:
                self.items, self.seen = [], None
            elif stamp != self.seen and time.monotonic() >= self.checked:
                fallback = "Could not read the saved sign-ins." + (" Unlock your login keychain." if sys.platform == "darwin" else "")
                try:
                    result = subprocess.run([path, "list"], stdin=subprocess.DEVNULL, capture_output=True, timeout=8)
                    if result.returncode:
                        raise ValueError(last_line(result.stderr, fallback))
                    self.items, self.seen, self.problem = json.loads(result.stdout), stamp, None
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    # For example a locked keychain. Do not ask again on every refresh.
                    self.checked = time.monotonic() + RETRY_AFTER
                    self.problem = str(error) if type(error) is ValueError else fallback
            return self.items

    def sign_in(self):
        path = helper()
        if not path:
            return {"error": "Saved accounts need the EasyAFK app. See the README to install it."}
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return {"error": "Finish or close the open Roblox sign-in window first."}
            try:
                # A file, because nobody reads a pipe while the window is open and a full one would freeze it.
                self.errors = tempfile.TemporaryFile()
                self.proc = subprocess.Popen([path, "add"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=self.errors, start_new_session=True)
            except OSError:
                return {"error": "Could not open the Roblox sign-in window."}
            self.serial += 1
            return {"ok": True, "serial": self.serial}

    def status(self):
        """The latest sign-in: pending, saved, cancelled or failed."""
        with self.lock:
            if self.proc:
                if self.proc.poll() is None:
                    return {"serial": self.serial, "state": "pending"}
                # The helper prints one short line at the very end.
                output, _ = self.proc.communicate()
                self.errors.seek(0)
                problem = self.errors.read()
                self.errors.close()
                self.seen, self.checked = None, 0.0
                code, self.proc = self.proc.returncode, None
                self.last = {"serial": self.serial, "state": "cancelled" if code == CANCELLED else "failed"}
                if code == 0:
                    self.last = {"serial": self.serial, "state": "saved", "account": json.loads(output)}
                elif code != CANCELLED:
                    self.last["error"] = last_line(problem, "The sign-in window closed unexpectedly.")
            return self.last

    def forget(self, body):
        user, path = body.get("user"), helper()
        if set(body) != {"op", "user"} or not isinstance(user, str) or not re.fullmatch(USER, user):
            raise ValueError
        if not path:
            return {"error": "Saved accounts need the EasyAFK app. See the README to install it."}
        result = subprocess.run([path, "remove", user], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10)
        return {"ok": True} if result.returncode == 0 else {"error": "Could not remove the saved sign-in."}
