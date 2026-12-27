"""Optional EasyAFK Pro activation and device heartbeat, using only the Python standard library.

Only the short-lived in-memory access decision can enable controls. The on-disk
token must be verified again on every start. No game or account data is read.
"""
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid


CONFIG = Path(__file__).with_name("service-url.txt")
HEARTBEAT = 240
MAX_AGE = 15 * 60  # Existing dashboard only. Fresh launches always verify.
RETRY = 60
KEY = re.compile(r"EAFK(?:-[A-Z2-7]{5}){6}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
ERRORS = ("invalid_key", "inactive", "device_limit", "invalid_token", "rate_limited", "invalid_request")


def service_origin(value):
    if value is None:
        value = os.getenv("EASYAFK_SERVICE_URL")
    if value is None:
        try:
            value = CONFIG.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None  # Community edition. An empty or malformed config never selects it.
    origin = value.strip().removesuffix("/")
    if not re.fullmatch(r"https?://(?:[a-zA-Z0-9.-]+|\[::1\])(?::[0-9]{1,5})?", origin):
        raise ValueError("Use a service origin without a path.")
    parts = urlsplit(origin)
    if parts.port == 0 or (parts.scheme != "https" and parts.hostname not in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("Use HTTPS for remote activation.")
    return origin


def device_name():
    if sys.platform == "darwin":
        return "Mac"
    if sys.platform == "win32" or os.getenv("WSL_DISTRO_NAME"):
        return "Windows PC"
    return "Linux PC"


def windows_token(value, *, protect):
    """DPAPI scoped to the current Windows user. Never fall back to plaintext on failure."""
    import ctypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("data", ctypes.c_void_p)]

    raw = value.encode("ascii") if protect else bytes.fromhex(value)
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.addressof(buffer))
    result = Blob()
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    convert = api.CryptProtectData if protect else api.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN. Both optional descriptions and entropy are null.
    if not convert(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        output = ctypes.string_at(result.data, result.length)
        return output.hex() if protect else output.decode("ascii")
    finally:
        ctypes.memset(result.data, 0, result.length)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def post(origin, action, body, token):
    """No redirects, cookies or ambient proxy credentials. Never relay server text to the UI."""
    parts = urlsplit(origin)
    transport = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = transport(parts.hostname, parts.port, timeout=5)
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        connection.request("POST", f"/api/v1/{action}/", json.dumps(body).encode(), headers)
        response = connection.getresponse()
        if response.headers.get_content_type() != "application/json":
            raise ValueError
        raw = response.read(8193)
        if len(raw) > 8192:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        if response.status in (400, 401, 403, 409, 429) and data.get("error") in ERRORS:
            return {"error": data["error"]}
        if response.status != 200 or "error" in data:
            raise ValueError
        return data
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        return {"error": "unavailable"}
    finally:
        connection.close()


class Subscription:
    def __init__(self, origin=None, path=None):
        self.path = Path(path) if path else Path.home() / ".config" / "easyafk" / "device.json"
        self.updates = None
        self.interrupted = False
        self.lock = threading.Lock()  # Serialize network activity, never block rendering or shutdown.
        self.stop = threading.Event()
        self.next_check = 0
        self.token = ""
        self.device_id = str(uuid.uuid4())
        self.lease = None
        self.status = "unlinked"
        try:
            self.origin = service_origin(origin)
        except (OSError, ValueError):
            self.origin = ""
            self.status = "configuration"
            return
        if self.origin is None:
            self.status = "community"
            return
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("origin") != self.origin:
                return  # Never forward another service's bearer token.
            self.device_id = str(uuid.UUID(str(saved["device_id"])))
            if saved.get("token"):
                token = saved["token"]
                if sys.platform == "win32":
                    token = windows_token(token, protect=False)
                if not TOKEN.fullmatch(token):
                    raise ValueError
                self.token = token
                self.status = "checking"
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError, RecursionError):
            self.status = "storage"

    def _save(self, token):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if token and sys.platform == "win32":
            token = windows_token(token, protect=True)
        # A fresh private file (0600 on Linux and macOS), even when overwriting an older installation.
        draft = tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False, encoding="utf-8")
        try:
            with draft:
                json.dump(dict(origin=self.origin, device_id=self.device_id, token=token), draft)
            os.replace(draft.name, self.path)
        finally:
            Path(draft.name).unlink(missing_ok=True)

    def start(self):
        if self.origin:
            # Only the long-running dashboard checks releases. One-shot launch checks skip it.
            from pro_updates import ProUpdates
            self.updates = ProUpdates(self.path)
            threading.Thread(target=self._heartbeat, daemon=True).start()

    def close(self):
        self.stop.set()

    def _heartbeat(self):
        while not self.stop.is_set():
            if self.token and (time.monotonic() >= self.next_check or self.lease and not self.allowed()):
                self.verify()
            self.stop.wait(1)

    def allowed(self):
        lease = self.lease
        return self.origin is None or (lease is not None and time.monotonic() < lease[0] and time.time() < lease[1])

    def info(self):
        """Only non-sensitive fields may be sent to a loopback UI."""
        lease = self.lease
        active = self.allowed()
        status = self.status if active or not lease else "checking"
        return dict(enabled=self.origin is not None, active=active, linked=bool(self.token), status=status,
                    update=self.updates.latest if active and lease and self.updates else None,
                    offline_until=int(lease[1] * 1000) if self.interrupted and active and lease else None,
                    expires_at=lease[2] if active and lease else None,
                    account=self.origin + "/account/" if self.origin else None)

    def activate(self, key):
        with self.lock:
            if self.token or not self.origin:
                return dict(self.info(), problem="invalid_request")
            if not isinstance(key, str) or not KEY.fullmatch(key.strip().upper()):
                return dict(self.info(), problem="invalid_key")
            try:
                self._save("")  # Retain the same device ID on a lost response or failed final disk write.
            except OSError:
                return dict(self.info(), problem="storage")
            data = post(self.origin, "activate", dict(key=key.strip().upper(), device_id=self.device_id,
                                                      name=device_name()), "")
            return self._accept(data, activating=True)

    def verify(self):
        with self.lock:
            if not self.token:
                return self.info()
            return self._accept(post(self.origin, "verify", {}, self.token), activating=False)

    def _accept(self, data, activating):
        error = data.get("error")
        if not error:
            try:
                status = data["status"]
                iso = data["expires_at"]
                expiry = datetime.fromisoformat(iso.replace("Z", "+00:00"))
                if expiry.tzinfo is None or status not in ("trialing", "active"):
                    raise ValueError
                expiry = expiry.timestamp()
                wall = time.time()
                remaining = expiry - wall
                if remaining <= 0:
                    error = "inactive"
                else:
                    if activating:
                        if not TOKEN.fullmatch(data["token"]):
                            raise ValueError
                        self._save(data["token"])
                        self.token = data["token"]
                    now = time.monotonic()
                    self.next_check = now + min(HEARTBEAT, remaining)
                    self.status = status
                    self.interrupted = False
                    # Some systems pause the monotonic clock during sleep. Bound both elapsed and wall time.
                    self.lease = (now + min(MAX_AGE, remaining), min(wall + MAX_AGE, expiry), iso)
                    if self.updates:
                        self.updates.check(self.origin, self.token, post)
                    return self.info()
            except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
                error = "unavailable"
            except OSError:
                error = "storage"
        if not activating:
            self.next_check = time.monotonic() + RETRY
            # A short network interruption cannot extend the last confirmed lease.
            if error in ("unavailable", "rate_limited") and self.allowed():
                self.interrupted = True
            else:
                self.interrupted = False
                self.lease = None
                self.status = error
                if error == "invalid_token":
                    # Another copy may have just activated and replaced our token on disk.
                    if Subscription(self.origin, self.path).token == self.token:
                        try:
                            self._save("")
                        except OSError:
                            error = "storage"
                    self.token = ""
        return dict(self.info(), problem=error)

    def deactivate(self):
        with self.lock:
            if not self.token:
                return self.info()
            token = self.token
            self.lease = None
            try:
                self._save("")
            except OSError:
                self.status = "storage"
                return dict(self.info(), problem="storage")
            self.token = ""
            self.status = "unlinked"
            data = post(self.origin, "deactivate", {}, token)
            if data.get("ok") is not True and data.get("error") != "invalid_token":
                return dict(self.info(), problem="remove_online")
            return self.info()
