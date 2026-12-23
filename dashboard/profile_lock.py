"""Prevent two launchers on this computer from using the same saved label."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re

PROFILE = r"[A-Za-z0-9_][A-Za-z0-9_-]{0,31}"
DIRECTORY = Path.home() / ".cache" / "tonic-dashboard" / "profiles"


class AlreadyOpen(Exception):
    pass


@contextmanager
def reserve(label):
    if not label:
        # Unlabelled manual launches are independent.
        yield
        return
    if not re.fullmatch(PROFILE, label):
        raise ValueError("Invalid profile label")
    DIRECTORY.mkdir(parents=True, mode=0o700, exist_ok=True)
    key = hashlib.sha256(label.lower().encode()).hexdigest()
    # Leave the empty inode in place so all processes lock the same file.
    descriptor = os.open(DIRECTORY / key, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyOpen(f"{label} is already starting or running. Check the sign-in prompt or dashboard.") from None
        yield
