"""Test the Mac account helper against a fake Roblox. Uses a throwaway folder and keychain entry.

The sign-in and security check windows open briefly. Add --no-window to skip it.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid

SOURCE = Path(__file__).resolve().parents[1] / "mac/signin"
WINDOW = "--no-window" not in sys.argv
PREFIX = "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you.|_"
ALICE, BOB = PREFIX + "A" * 3000, PREFIX + "B" * 900


class Roblox(BaseHTTPRequestHandler):
    users = {}
    replace = {}
    status = None

    def log_message(self, *_):
        pass

    def do_GET(self):
        cookie = self.headers.get("Cookie", "")
        value = cookie.partition(".ROBLOSECURITY=")[2].partition(";")[0]
        page = b"<title>login</title><h1>Fake sign-in page</h1>"
        if self.path == "/login":
            # A session that is not signed in yet. The real one comes after a popup reports back.
            return self.reply(200, page + b"<script>setTimeout(()=>open('/popup'),1500)</script>", "not-signed-in")
        if self.path == "/popup":
            return self.reply(200, page + b"<script>opener.location='/home';close()</script>")
        if self.path == "/games/777":
            # Like Roblox: only a signed-in page has Play, which opens the app's link from a frame.
            play = b"<script>location='http://localhost:1/away';setTimeout(()=>{let f=document.createElement('iframe');" \
                   b"f.src='roblox-player:1+cookie:'+document.cookie.includes('ROBLOSECURITY');document.body.append(f)},1500)</script>"
            return self.reply(200, page + (play if value in self.users else b""), self.replace.get("page"))
        if self.path == "/home":
            return self.reply(200, page, ALICE)
        if self.status:
            return self.reply(self.status, b"{}")
        if value not in self.users:
            return self.reply(401, b"{}")
        self.reply(200, json.dumps(self.users[value]).encode(), self.replace.get(value))

    def reply(self, code, body, session=None):
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "other=1; path=/")
        if session:
            self.send_header("Set-Cookie", f".ROBLOSECURITY={session}; path=/; HttpOnly; expires=Fri, 01 Jan 2055 00:00:00 GMT")
        self.end_headers()
        self.wfile.write(body)


class SignInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(build.cleanup)
        cls.program = Path(build.name) / "signin"
        subprocess.run(["swiftc", "-swift-version", "5", "-D", "TESTING", "-o", cls.program,
                        *sorted(SOURCE.glob("*.swift"))], check=True)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "saved"
        self.service = "EasyAFK test " + uuid.uuid4().hex
        self.addCleanup(self.forget_key)
        self.roblox = type("Fake", (Roblox,), dict(users={ALICE: dict(id=11, name="Alice"), BOB: dict(id=22, name="bob")},
                                                   replace={}))
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.roblox)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}"

    def forget_key(self):
        subprocess.run(["security", "delete-generic-password", "-s", self.service], capture_output=True)

    def run_helper(self, *args, text=""):
        return subprocess.run([self.program, *args], input=text, capture_output=True, text=True, timeout=40,
                              env=dict(HOME=str(Path.home()), TEST_FOLDER=str(self.folder), TEST_SERVICE=self.service,
                                       TEST_ROBLOX=self.url))

    def put(self, session):
        result = self.run_helper("put", text=session + "\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def names(self):
        return [a["name"] for a in json.loads(self.run_helper("list").stdout)]

    def test_save_list_use_and_remove(self):
        self.assertEqual(self.run_helper("list").stdout, "[]\n")
        self.assertEqual(self.put(ALICE), dict(id="11", name="Alice", expired=False))
        self.put(".ROBLOSECURITY=" + BOB + ";")
        self.assertEqual(self.names(), ["Alice", "bob"])
        self.assertEqual(self.run_helper("session", "11").stdout, ALICE + "\n")
        self.assertEqual(self.run_helper("session", "22").stdout, BOB + "\n")
        self.assertNotIn("WARNING", self.run_helper("list").stdout)
        self.assertEqual(self.run_helper("remove", "11").returncode, 0)
        self.assertEqual(self.names(), ["bob"])
        self.assertEqual(self.run_helper("session", "11").returncode, 3)

    def test_file_is_private_and_encrypted(self):
        self.put(ALICE)
        data = (self.folder / "accounts.dat").read_bytes()
        for secret in (b"Alice", b"WARNING", b"AAAA"):
            self.assertNotIn(secret, data)
        self.assertEqual(stat.S_IMODE((self.folder / "accounts.dat").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual({p.name for p in self.folder.iterdir()}, {"accounts.dat", "accounts.lock"})

    def test_same_account_updates_the_entry(self):
        self.put(ALICE)
        self.roblox.users["newer"] = dict(id=11, name="Alice2")
        self.put("newer")
        self.assertEqual(self.names(), ["Alice2"])
        self.assertEqual(self.run_helper("session", "11").stdout, "newer\n")

    def test_replacement_session_is_kept(self):
        self.put(ALICE)
        self.roblox.replace[ALICE] = PREFIX + "C"
        self.roblox.users[PREFIX + "C"] = dict(id=11, name="Alice")
        self.assertEqual(self.run_helper("session", "11").stdout, PREFIX + "C\n")
        del self.roblox.users[ALICE]
        self.assertEqual(self.run_helper("session", "11").stdout, PREFIX + "C\n")

    def test_rejected_session_needs_a_new_sign_in(self):
        self.put(ALICE)
        person = self.roblox.users.pop(ALICE)
        result = self.run_helper("session", "11")
        self.assertEqual((result.returncode, result.stdout), (3, ""))
        self.assertTrue(json.loads(self.run_helper("list").stdout)[0]["expired"])
        self.roblox.users[ALICE] = person
        self.assertFalse(self.put(ALICE)["expired"])

    def test_roblox_trouble_does_not_expire_the_session(self):
        self.put(ALICE)
        self.roblox.status = 503
        result = self.run_helper("session", "11")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("503", result.stderr)
        self.assertFalse(json.loads(self.run_helper("list").stdout)[0]["expired"])

    def test_invalid_values(self):
        for value in ("", "has space", "a;b", "a,b", "x" * 16384):
            self.assertEqual(self.run_helper("put", text=value + "\n").returncode, 1, value[:20])
        for args in ([], ["session", "0"], ["session", "-5"], ["session", "x"], ["remove"], ["put", "extra"],
                     ["play", "11"], ["play", "11", "0"], ["play", "11", "x"], ["play", "x", "777"]):
            self.assertEqual(self.run_helper(*args).returncode, 1, args)

    def test_unreadable_file_is_set_aside(self):
        self.put(ALICE)
        (self.folder / "accounts.dat").write_bytes(b"damaged")
        result = self.run_helper("list")
        aside = list(self.folder.glob("accounts.dat.unreadable-*"))
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(aside[0]), result.stderr)
        self.assertEqual(self.names(), [])
        self.assertEqual([p.read_bytes() for p in aside], [b"damaged"])
        self.put(BOB)
        self.assertEqual(self.names(), ["bob"])

    def test_concurrent_changes_are_all_kept(self):
        for i in range(8):
            self.roblox.users[f"user-{i}"] = dict(id=100 + i, name=f"User{i}")
        threads = [threading.Thread(target=self.put, args=(f"user-{i}",)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.names(), [f"User{i}" for i in range(8)])

    @unittest.skipUnless(WINDOW, "window skipped")
    def test_window_saves_after_sign_in(self):
        result = self.run_helper("add")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(id="11", name="Alice", expired=False))
        self.assertEqual(self.run_helper("session", "11").stdout, ALICE + "\n")

    @unittest.skipUnless(WINDOW, "window skipped")
    def test_play_opens_the_app_signed_in_and_keeps_a_new_session(self):
        self.put(ALICE)
        self.roblox.replace["page"] = PREFIX + "C"
        self.roblox.users[PREFIX + "C"] = dict(id=11, name="Alice")
        result = self.run_helper("play", "11", "777")
        # The page's scripts cannot read the session, and leaving Roblox in this window is refused.
        self.assertEqual((result.returncode, result.stdout), (0, "opened roblox-player:1+cookie:false\n"), result.stderr)
        self.assertEqual(self.run_helper("session", "11").stdout, PREFIX + "C\n")

    def test_play_needs_a_working_session(self):
        self.put(ALICE)
        self.roblox.users.pop(ALICE)
        self.assertEqual(self.run_helper("play", "11", "777").returncode, 3)
        self.assertEqual(self.run_helper("play", "22", "777").returncode, 3)


if __name__ == "__main__":
    unittest.main(argv=[a for a in sys.argv if a != "--no-window"])
