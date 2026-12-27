"""Optional, version-only Pro notices. Never fetch an installer or accept a URL."""
from contextlib import closing
from pathlib import Path
import re
import threading
import time


VERSION = Path(__file__).with_name("version.txt")
DAY = 24 * 60 * 60


def _parts(value):
    if isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", value):
        return tuple(map(int, value.split(".")))
    return ()


class ProUpdates:
    def __init__(self, device_path):
        self.cache = Path(device_path).with_name("pro-updates.sqlite3")
        self.latest = None
        self._next = 0

    def check(self, origin, token, post):
        """Called under the subscription lock, only after a confirmed grant."""
        now = time.time()
        if not origin or not token or now < self._next:
            return
        self._next = now + DAY
        try:
            worker = threading.Thread(target=self._check, args=(origin, token, post), daemon=True)
            worker.start()
        except (OSError, RuntimeError):
            return  # Activation must work even during shutdown or resource exhaustion.
        return worker

    def _check(self, origin, token, post):
        self.latest = None
        try:
            import sqlite3
        except ImportError:
            return  # Minimal Python installations can still verify a subscription.
        try:
            local = _parts(VERSION.read_text(encoding="utf-8-sig").strip())
            if not local:
                return
            with closing(sqlite3.connect(self.cache, timeout=1)) as db:
                # Claim the next 24 hours before making a request, across restarts
                # and simultaneous launchers. The cache never contains credentials.
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS checks "
                           "(origin TEXT PRIMARY KEY, checked REAL, version TEXT)")
                row = db.execute("SELECT checked, version FROM checks WHERE origin=?", (origin,)).fetchone()
                now = time.time()
                if row and now < row[0] + DAY:
                    self._next = row[0] + DAY
                    version = row[1]
                else:
                    self._next = now + DAY
                    db.execute("INSERT OR REPLACE INTO checks VALUES (?, ?, NULL)", (origin, now))
                    db.commit()
                    data = post(origin, "updates", {}, token)
                    if not isinstance(data, dict) or "error" in data:
                        return
                    version = data.get("version")
                    if not _parts(version):
                        return
                    db.execute("UPDATE checks SET version=? WHERE origin=?", (version, origin))
                    db.commit()
                if _parts(version) > local:
                    self.latest = version
        except (OSError, ValueError, TypeError, sqlite3.Error):
            pass  # A missing version, damaged cache or failed request leaves Pro unchanged.
