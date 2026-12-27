"""Loopback-only UI for explicitly attached local EasyAFK sessions."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import threading
import time
import sys
from urllib.parse import quote

import budget
import checks
import cloud_preferences
import lane
import raids
import subscription
import supervisor
import watch
import profile_lock
import saved_accounts
from profile_lock import PROFILE

HERE = Path(__file__).resolve().parent
BRIDGE = (HERE / "bridge.py").read_text()
LABEL = "tonic.dashboard"
# Seconds without server traffic before giving a parked client its budget back,
# and before reporting the connection as lost. Roblox tolerates short gaps.
RESCUE_AFTER = 10
LOST_AFTER = 30
# Synced controls. The first client is the one on screen. Once it has an input, the
# others get this long before the next input is accepted. Slower ones catch up alone.
MAX_SYNC = 50
SYNC_WAIT = 0.05
TUNE_WAIT = 10  # Under the browser's own limit, so it always learns which clients changed.
SETTLE_WAIT = 3
STOP_GRACE = 20  # Seconds for a client to leave its game before Docker stops it.
# What an idle client is doing shows only in its picture. It draws for a moment, behind everybody else.
SAVER = {"op": "set_tuning", "mode": "minimal", "fps": 1}
LOOK = {"op": "set_tuning", "mode": "cpu-render", "fps": 4, "background": True}
LOOK_WAITS = (2.5, 1, 1)  # Seconds until the picture shows the game as it is now, and before asking a slow client again.
PICTURES = ("frame", "screenshot")
INPUTS = ("send_key", "send_mouse", "send_text")
MODIFIERS = 1 | 0x100000  # Android's Shift and Caps Lock.
MAX_TEXT = 2000  # Bytes of UTF-8 in one message.
# A live view asks for the next frame while the last one is still on its way.
FRAME_STREAMS = 2
# Side by side gets the pictures of all screens that are not steered over one connection.
WATCH_GAP = 1 / 60  # Seconds between two pictures of one client. Its own pace can be slower.
WATCH_RETRY = 1
IMAGES = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}
STATIC = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript"), "/split.js": ("split.js", "text/javascript"),
          "/modes.js": ("modes.js", "text/javascript"), "/raids.js": ("raids.js", "text/javascript"),
          "/subscription.js": ("subscription.js", "text/javascript"),
          "/preferences.js": ("preferences.js", "text/javascript"),
          "/pro_updates.js": ("pro_updates.js", "text/javascript"),
          "/locale.js": ("locale.js", "text/javascript")}


def docker(*args, timeout=10):
    return subprocess.check_output(["docker", *args], timeout=timeout, text=True).strip()


def force_stop(cid):
    """Sessions have no time limit, so a client that hangs while closing would stay forever."""
    try:
        docker("stop", "-t", "3", cid, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass  # Normal: it already closed and its container is gone.


def image_type(data):
    return next((mime for start, mime in IMAGES.items() if data.startswith(start)), None)


class Frame(bytes):
    """An image, and the text box being typed in at that moment. The game leaves that text out of the image."""
    text_box = None

    @classmethod
    def read(cls, data):
        head, _, image = data[1:].partition(b"\n") if data.startswith(b"\0") else (None, None, data)
        frame = cls(image)
        if head:
            frame.text_box = json.loads(head)
        return frame if image_type(frame) else None


def number(v, lo, hi):
    return type(v) in (float, int) and lo <= v <= hi


def command(body):
    op = body.get("op")
    if op == "frame":
        return {"op": op}
    if op == "shutdown":
        return {"op": op}
    if op == "tune":
        mode, fps, background = body.get("mode"), body.get("fps"), body.get("background", False)
        if mode in ("minimal", "cpu-render") and type(fps) is int and 1 <= fps <= 60 and type(background) is bool:
            return {"op": "set_tuning", "mode": mode, "fps": fps, "background": background}
    if op == "send_key":
        key, down, held = body.get("evdev_code"), body.get("down"), body.get("modifiers", 0)
        if (type(key) is int and 1 <= key <= 767 and type(down) is bool
                and type(held) is int and held & MODIFIERS == held):
            return {"op": op, "evdev_code": key, "down": down, "modifiers": held}
    if op == "send_text":
        text, submit = body.get("text"), body.get("submit", False)
        if (isinstance(text, str) and 0 < len(text.encode()) <= MAX_TEXT and "\0" not in text
                and type(submit) is bool):
            return {"op": op, "text": text, "submit": submit}
    if op == "send_mouse":
        a, x, y = body.get("action"), body.get("x"), body.get("y")
        b, w = body.get("button", 0), body.get("wheel", 0)
        if (a in ("move", "wheel", "button-down", "button-up")
                and number(x, 0, 1280) and number(y, 0, 720)
                and type(b) is int and b in (0, 1, 2, 4) and number(w, -1200, 1200)):
            return dict(op=op, action=a, x=x, y=y, button=b, wheel=w)
    raise ValueError


class Bridge:
    def __init__(self, cid):
        self.id = cid
        self.lock = threading.Lock()
        self.proc = None

    def close(self):
        if self.proc:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.proc = None

    def call(self, cmd):
        with self.lock:
            try:
                if not self.proc or self.proc.poll() is not None:
                    self.close()
                    self.proc = subprocess.Popen(
                        ["docker", "exec", "-i", "--user", "1000:1000", self.id,
                         "python3", "-I", "-u", "-c", BRIDGE],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                p = self.proc
                p.stdin.write(json.dumps(cmd).encode() + b"\n")
                p.stdin.flush()
                if not select.select([p.stdout], [], [], 11)[0]:
                    raise TimeoutError
                length = int.from_bytes(p.stdout.read(4), "big")
                if not 0 < length <= 8388608:
                    raise ValueError
                data = p.stdout.read(length)
                if len(data) != length:
                    raise ValueError
                frame = Frame.read(data) if cmd["op"] in PICTURES else None
                if frame:
                    return frame
                return json.loads(data)
            except (OSError, ValueError):
                self.close()
                return {"error": "Client disconnected."}


class Worker:
    def __init__(self, cid, name, demo, endpoint="", place=None):
        self.id, self.name, self.demo = cid, name, demo
        self.place = place  # The game it was started for. The client only knows the one it is in.
        self.meter = watch.Meter(endpoint, cid)
        self.budget_lock = threading.Lock()
        self.tune_lock = threading.Lock()
        self.cancel = threading.Event()
        self.parking = None
        self.control = Bridge(cid)
        self.frames = [Bridge(cid) for _ in range(FRAME_STREAMS)]  # Each starts when first needed.
        self.lane = lane.Lane(self.call)
        self.last = {}
        self.background = False  # On screen, but somebody controls another client.
        self.looking = None  # The settings to go back to, while it draws a picture that nobody asked to see.
        self.meter_lock = threading.Lock()
        self.seen = (float("-inf"), {})

    def close(self):
        self.cancel.set()
        self.lane.close()
        for bridge in (self.control, *self.frames):
            with bridge.lock:
                bridge.close()

    def call(self, cmd):
        if cmd["op"] in PICTURES:
            return next((b for b in self.frames if not b.lock.locked()), self.frames[0]).call(cmd)
        return self.control.call(cmd)

    def restore(self, shares=budget.NORMAL):
        """Give the client its full budget, stopping any squeeze in progress."""
        self.cancel.set()
        with self.budget_lock:
            budget.restore(self.id, shares)

    def park(self, cancel):
        with self.budget_lock:
            if not cancel.is_set():
                budget.park(self.id, self.last.get("swap_free_kib"), cancel.is_set)

    def tune(self, cmd):
        with self.tune_lock:
            self.looking = None  # Somebody chose a setting, so the look must not undo it.
            if cmd["mode"] == "minimal":
                self.lane.settle(SETTLE_WAIT)
            return self.apply(cmd)

    def apply(self, cmd):
        self.background = cmd.get("background", False)
        cmd = {key: cmd[key] for key in ("op", "mode", "fps")}  # The client has no use for the rest.
        if self.demo:
            return self.call(cmd)
        self.restore(budget.priority(cmd["mode"], cmd["fps"], self.background))
        result = self.call(cmd)
        if result.get("ok") and self.last:
            self.last = dict(self.last, mode=cmd["mode"], fps=cmd["fps"])
        if cmd["mode"] == "minimal" and result.get("ok") and self.last.get("state") == "in_game":
            self.start_parking()
        return result

    def begin_look(self, calm_fps=0):
        """Start drawing, unless somebody uses this client. A preview of up to calm_fps is fine. It still counts as idle. Always call end_look() after."""
        client = self.recent(supervisor.EVERY)
        with self.tune_lock:
            # The last settings are newer: somebody may have picked it up since the status arrived.
            idle = all(seen.get("mode") == "minimal" or seen.get("mode") and (seen.get("fps") or 0) <= calm_fps
                       for seen in (client, self.last))
            if self.demo or self.looking or client.get("state") != "in_game" or not idle:
                return {"error": "This client is not idle in a game."}
            self.looking = dict(SAVER, mode=self.last["mode"], fps=self.last["fps"], background=self.background)
            result = self.apply(LOOK)
            if "error" in result:
                self.stop_looking()
            return result

    def look(self):
        """One picture of an idle client. It goes back to idle, unless somebody picks it up meanwhile."""
        result = self.begin_look()
        if "error" in result:
            return result
        try:
            for wait_s in LOOK_WAITS:
                time.sleep(wait_s)
                result = self.call({"op": "frame"}) if self.looking else {"error": "Somebody picked it up."}
                if isinstance(result, bytes) or not self.looking:
                    break
            return result
        finally:
            self.end_look()

    def hurry(self, fps):
        """Draw faster during a look, so that every click is noticed."""
        with self.tune_lock:
            if self.looking:
                self.apply(dict(LOOK, fps=fps))

    def stop_looking(self):
        if "error" in self.apply(self.looking):
            self.apply(self.looking)  # Left drawing, it would use processor time that nobody asked for.
        self.looking = None

    def end_look(self):
        with self.tune_lock:
            if self.looking:
                self.stop_looking()

    def start_parking(self):
        self.cancel.set()  # An older squeeze must not outlive its only way to be stopped.
        self.cancel = threading.Event()
        self.parking = threading.Thread(target=self.park, args=(self.cancel,), daemon=True)
        self.parking.start()

    def repark(self):
        """Shrink a client again after a rejoin. If somebody is using it, give it back its priority instead."""
        with self.tune_lock:
            if self.last.get("state") != "in_game":
                return
            if self.last.get("mode") == "minimal":
                self.start_parking()
            else:
                self.restore(budget.priority(self.last.get("mode"), self.last.get("fps") or 0, self.background))

    def why(self):
        """What ended the last game, or None if the client cannot say."""
        result = self.call({"op": "why"})
        return None if "error" in result else result

    def join(self, place):
        self.restore()  # Loading a game on a parked budget would time out.
        return self.call({"op": "launch", "place_id": place})

    def shown(self, data):
        if data.get("state") == "in_game" and data.get("quiet_s", 0) >= LOST_AFTER:
            data = dict(data, state="connection_lost")
        if self.place and not data.get("place_id"):
            data = dict(data, place_id=self.place)
        looking = self.looking
        if looking:
            data = dict(data, mode=looking["mode"], fps=looking["fps"], parked=looking["mode"] == "minimal")
        return dict(data, id=self.id, name=self.name, demo=self.demo,
                    background=looking["background"] if looking else self.background)

    def recent(self, age):
        """The last status if it is fresh enough, so an open page does not double the work."""
        at, data = self.seen
        return data if time.monotonic() - at < age else self.status()

    def status(self):
        data = self.measure()
        self.seen = (time.monotonic(), data)
        return data

    def measure(self):
        with self.meter_lock:
            outside = {} if self.demo else self.meter.sample()
        if outside.get("parked"):
            if outside["quiet_s"] >= RESCUE_AFTER:
                self.restore()
            if not self.last:
                # This dashboard started after the client was parked. Ask it once.
                with self.budget_lock, budget.full_speed(self.id):
                    data = self.call({"op": "status"})
                self.last = {} if "error" in data else data
            return self.shown(dict({"state": "starting"}, **dict(self.last, **outside)))
        data = self.call({"op": "status"})
        data.update(outside)
        if "error" in data:
            data = dict(self.last, state="starting")
        else:
            self.last = data
            for bridge in self.frames if data.get("mode") == "minimal" else ():
                if bridge.lock.acquire(blocking=False):
                    try:
                        bridge.close()
                    finally:
                        bridge.lock.release()
        return self.shown(data)


def open_account(body):
    name, place, user = body.get("name"), body.get("place"), body.get("user")
    if (set(body) - {"user"} != {"op", "name", "place"} or not isinstance(name, str)
            or not re.fullmatch(PROFILE, name) or not isinstance(place, str)
            or not re.fullmatch("[1-9][0-9]{0,18}", place)
            or "user" in body and not (isinstance(user, str) and re.fullmatch(saved_accounts.USER, user))):
        raise ValueError
    # Early feedback for an existing window. The launcher owns the actual
    # lifetime lock, including races between requests from different tabs.
    try:
        with profile_lock.reserve(name):
            pass
    except profile_lock.AlreadyOpen as error:
        return {"error": str(error)}
    context = docker("context", "show")
    # No shell, terminal or inherited dashboard streams. A running game
    # survives a dashboard restart and is rediscovered through Docker.
    return subprocess.Popen(
        [sys.executable, str(HERE / "launch.py"), *(["--account", user] if user else ["--dialog"]), place],
        cwd=HERE.parent, start_new_session=True,
        env=dict(os.environ, DOCKER_CONTEXT=context, TONIC_ACCOUNT_LABEL=name),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Launches:
    """Keep interactive launches separate, without opening stacked dialogs."""
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = None
        self.last = None

    def start(self, body):
        with self.lock:
            if self.pending:
                return {"error": "Finish or cancel the current sign-in before starting another account."}
            try:
                proc = open_account(body)
            except OSError:
                return {"error": "Unable to start the local launcher. Check Docker and Python."}
            if isinstance(proc, dict):
                return proc
            self.pending = (body["name"], proc)
            self.last = None
            return {"ok": True}

    def status(self, clients):
        with self.lock:
            if self.pending:
                name, proc = self.pending
                if any(c["name"].lower() == name.lower() for c in clients):
                    threading.Thread(target=proc.wait, daemon=True).start()
                else:
                    code = proc.poll()
                    if code is None:
                        return {"name": name, "state": "pending"}
                    states = {saved_accounts.CANCELLED: "cancelled", saved_accounts.REJECTED: "expired"}
                    self.last = {"name": name, "state": states.get(code, "failed")}
                self.pending = None
            return self.last


def several(ids):
    """Client IDs from a request that names more than one."""
    if (not isinstance(ids, list) or not 0 < len(ids) <= MAX_SYNC or len(set(map(str, ids))) != len(ids)
            or not all(isinstance(cid, str) and re.fullmatch("[0-9a-f]{64}", cid) for cid in ids)):
        raise ValueError
    return ids


class Fleet:
    def __init__(self, demos, endpoint="", access=None):
        self.demos, self.endpoint = demos, endpoint
        self.launches = Launches()
        self.saved = saved_accounts.SavedAccounts()
        self.workers = {}
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=10)
        self.serial = 0
        self.look_lock = threading.Lock()
        self.scan_pool = ThreadPoolExecutor(max_workers=1)
        self.scan = None
        self.last_scan = 0.0
        self.access = access or subscription.Subscription()
        self.supervisor = supervisor.Supervisor(self.snapshot, allowed=self.access.allowed)
        self.checks = checks.Checks(self.passed)
        self.raids = raids.Keeper(self.calm, self.look_lock, allowed=self.access.allowed)

    def listed(self, worker):
        return self.described(worker, worker.status())

    def described(self, worker, client):
        extra = {"rejoin": self.supervisor.summary(worker.id), "raid": self.raids.summary(worker)}
        return {**client, **{key: value for key, value in extra.items() if value}}

    def calm(self):
        """Every client with its status, for work that nobody waits for."""
        return [(worker, self.described(worker, worker.recent(supervisor.EVERY))) for worker in self.snapshot()]

    def raid(self, body):
        """Always keep an account in a raid. Without a boss it is left alone again."""
        with self.lock:
            worker = self.workers.get(body.get("id"))
        choice = {key: body.get(key) for key in ("boss", "difficulty")}
        off = set(body) == {"op", "id"}
        if not off and (set(body) != {"op", "id", "boss", "difficulty"} or not raids.valid(choice)):
            raise ValueError
        if worker is None or worker.demo:
            return {"error": "Select a connected client."}
        if not re.fullmatch(PROFILE, worker.name):
            return {"error": "This client has no account name, so its raid cannot be saved."}
        try:
            self.raids.choose(worker, None if off else choice)
        except OSError:
            return {"error": "Unable to save the raid. Check that your disk is not full."}
        return {"ok": True}

    def snapshot(self):
        # Refresh container membership asynchronously while the UI is active.
        # Worker status itself is always fetched live.
        with self.lock:
            now = time.monotonic()
            if self.scan is not None and self.scan.done() and self.scan.exception():
                failed, self.scan = self.scan, None
                return failed.result()
            if self.scan is None or (self.scan.done() and now - self.last_scan >= 1):
                self.scan = self.scan_pool.submit(self.discover)
                self.last_scan = now
            scan = self.scan
            current = list(self.workers.values())
        if not current or scan.done() or any(w.control.proc is None for w in current):
            return scan.result()
        return current

    def discover(self):
        lines = docker("ps", "--no-trunc", "--filter", "label=" + LABEL,
                       "--format", '{{.ID}} {{.Label "tonic.dashboard"}} {{.Label "tonic.place"}} {{.Label "tonic.account"}}').splitlines()
        active = {}
        for row in reversed(lines):
            cid, _, tag = row.partition(" ")
            tag, _, alias = tag.partition(" ")
            place, _, alias = alias.partition(" ")
            if not re.fullmatch("[0-9a-f]{64}", cid) or tag not in ("local", "demo"):
                continue
            if self.demos:
                if cid not in self.demos or tag != "demo":
                    continue
            elif tag != "local":
                continue
            worker = self.workers.get(cid)
            if worker is None:
                self.serial += 1
                name = alias if re.fullmatch(PROFILE, alias) else f"Client {self.serial:02}"
                worker = Worker(cid, name, tag == "demo", self.endpoint,
                                int(place) if re.fullmatch("[1-9][0-9]{0,18}", place) else None)
            active[cid] = worker
        # Input must never wait on Docker discovery or departed workers.
        with self.lock:
            old, self.workers = self.workers, active
        for cid in old.keys() - active.keys():
            old[cid].close()
        return list(active.values())

    def together(self, cmd, body):
        """Send one input or setting to several clients at the same moment."""
        ids = several(body["ids"])
        if cmd["op"] not in (*INPUTS, "set_tuning") or "id" in body:
            raise ValueError
        with self.lock:
            workers = {cid: self.workers[cid] for cid in ids if cid in self.workers}
        if cmd["op"] == "set_tuning":
            pending = {cid: self.pool.submit(worker.tune, cmd) for cid, worker in workers.items()}
            wait(pending.values(), timeout=TUNE_WAIT)
        else:
            pending = {cid: worker.lane.push(cmd) for cid, worker in workers.items()}
            if ids[0] in pending:
                wait([pending[ids[0]]])
            wait(pending.values(), timeout=SYNC_WAIT)
        behind = [cid for cid in pending if not pending[cid].done()]
        failed = [cid for cid in ids if cid not in pending
                  or cid not in behind and (pending[cid].exception() or "error" in pending[cid].result())]
        if cmd["op"] == "set_tuning":  # Unfinished means the outcome is unknown.
            failed, behind = failed + behind, []
        return {"ok": True, "failed": failed, "behind": behind}

    def watch(self, body, send):
        """Pass on the pictures of several clients, each at its own pace, until send() fails or all are gone."""
        gone, turn = threading.Event(), threading.Lock()
        order, newest = itertools.count(1), {}  # The latest request whose picture was sent, for each client

        def picture(worker):
            # In Saver there is nothing to see, and asking costs a parked client its little processor time.
            if worker.last.get("mode") == "minimal" and not worker.demo:
                return b""
            try:
                frame = worker.call({"op": "frame"})
            except (OSError, ValueError):
                return b""
            return frame if isinstance(frame, bytes) else b""

        def follow(cid):
            while not gone.is_set() and self.access.allowed() and (worker := self.workers.get(cid)):
                asked, number = time.monotonic(), next(order)
                image = picture(worker)
                with turn:
                    if gone.is_set():  # Nothing may follow a picture that was cut short.
                        return
                    if number < newest.get(cid, 0):  # A newer one overtook it.
                        continue
                    newest[cid] = number
                    try:
                        send(cid.encode() + len(image).to_bytes(4, "big") + image)
                    except OSError:  # The page left or stopped reading.
                        return gone.set()
                gone.wait(max(0, (WATCH_GAP * FRAME_STREAMS if image else WATCH_RETRY) - (time.monotonic() - asked)))

        # Like a live view, each client is asked for its next picture while the last one is still on its way.
        followers = [threading.Thread(target=follow, args=(cid,), daemon=True)
                     for cid in body["ids"] for _ in range(FRAME_STREAMS)]
        for thread in followers:
            thread.start()
        for thread in followers:
            thread.join()

    def look(self, body):
        """Show what an idle client is doing. One at a time, because drawing needs the processor."""
        if set(body) != {"op", "id"}:
            raise ValueError
        with self.lock:
            worker = self.workers.get(body["id"])
        if worker is None or self.supervisor.summary(worker.id):
            return {"error": "Select a connected client."}
        if not self.look_lock.acquire(blocking=False):
            return {"busy": True}
        try:
            return worker.look()
        finally:
            self.look_lock.release()

    def rejoin(self, body):
        with self.lock:
            worker = self.workers.get(body.get("id"))
        if worker is None or worker.demo:
            return {"error": "Select a connected client."}
        return self.supervisor.request(worker, worker.recent(supervisor.EVERY))

    def needs_check(self, cid):
        return (self.supervisor.summary(cid) or {}).get("reason") == "security"

    def check(self, body):
        """Open the waiting client's game as its account, so the user can complete the check in the Roblox app."""
        cid, user = body.get("id"), body.get("user")
        if set(body) != {"op", "id", "user"} or not isinstance(cid, str) or not isinstance(user, str) or not re.fullmatch(saved_accounts.USER, user):
            raise ValueError
        with self.lock:
            worker = self.workers.get(cid)
        if worker is None or not self.needs_check(cid):
            return {"error": "This account does not need a security check now."}
        place = worker.recent(supervisor.EVERY).get("place_id")
        return self.checks.open(cid, user, place) if place else {"error": "Its game is not known. Start it again."}

    def passed(self, cid):
        """The account got into a game in the Roblox app. The user may have asked to join again already."""
        if self.access.allowed() and self.needs_check(cid):
            self.rejoin({"id": cid})

    def handle(self, body):
        if body == {"op": "license"}:
            return self.access.info()
        if body == {"op": "license_check"}:
            return self.access.verify()
        if body == {"op": "license_deactivate"}:
            return self.access.deactivate()
        if body.get("op") == "preferences":
            return cloud_preferences.handle(self.access, body)
        if body.get("op") == "license_activate" and set(body) == {"op", "key"}:
            return self.access.activate(body["key"])
        if not self.access.allowed() and not cleanup_operation(body):
            return {"error": "Activate EasyAFK Pro to continue.", "license": self.access.info()}
        can_launch = not self.demos and bool(sys.platform == "darwin" or saved_accounts.helper())
        if body.get("op") == "launch" and can_launch:
            return self.launches.start(body)
        if body == {"op": "signin"} and can_launch:
            return self.saved.sign_in()
        if body.get("op") == "forget" and can_launch:
            return self.saved.forget(body)
        if body.get("op") == "list":
            clients = list(self.pool.map(self.listed, self.snapshot()))
            result = {"canLaunch": can_launch, "clients": clients, "launch": self.launches.status(clients),
                      "nativePrompt": can_launch, "canSignIn": bool(can_launch and saved_accounts.helper())}
            if self.access.origin is not None:
                result["license"] = self.access.info()
            if result["canSignIn"]:
                result.update(signin=self.saved.status(), accounts=self.saved.accounts(),
                              accountsProblem=self.saved.problem, canCheck=True, check=self.checks.status())
            return result
        if body.get("op") == "check" and can_launch:
            return self.check(body)
        if body.get("op") == "rejoin":
            return self.rejoin(body)
        if body.get("op") == "look":
            return self.look(body)
        if body.get("op") == "raid":
            return self.raid(body)
        cmd = command(body)
        if "ids" in body:
            return self.together(cmd, body)
        with self.lock:
            worker = self.workers.get(body.get("id"))
        if worker is None:
            return {"error": "Select a connected client."}
        if cmd["op"] == "set_tuning":
            return worker.tune(cmd)
        if cmd["op"] == "shutdown" and not worker.demo:
            worker.looking = None  # Going back to idle would slow it down while it leaves.
            worker.restore()  # A throttled client cannot leave the game in time.
        if cmd["op"] in INPUTS:
            return worker.lane.push(cmd).result()
        result = worker.call(cmd)
        if cmd["op"] == "shutdown" and result.get("ok"):
            timer = threading.Timer(STOP_GRACE, force_stop, [worker.id])
            timer.daemon = True
            timer.start()
            with self.lock:
                self.last_scan = 0
        return result


def cleanup_operation(body):
    """Stopping, forgetting a login and releasing held inputs must work even after expiry."""
    op = body.get("op")
    return (op in ("list", "shutdown", "forget")
            or op == "raid" and set(body) == {"op", "id"}
            or op == "tune" and body.get("mode") == "minimal" and body.get("fps") == 1
            or op == "send_key" and body.get("down") is False
            or op == "send_mouse" and body.get("action") == "button-up")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 15

    def log_message(self, *_):
        pass

    def reply(self, code, payload, mime="application/json"):
        box = getattr(payload, "text_box", None)
        if isinstance(payload, dict):
            payload = json.dumps(payload).encode()
        self.send_response(code)
        if code >= 400:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", mime if mime.startswith("image/") else mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if box:
            self.send_header("X-Text-Box", quote(json.dumps(box, ensure_ascii=False)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def stream(self, body):
        """Pictures until the page leaves. Each is a client ID, a length of 4 bytes and a JPEG, empty if it failed."""
        if set(body) != {"op", "ids"}:
            raise ValueError
        several(body["ids"])
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.server.fleet.watch(body, self.wfile.write)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host or self.path not in STATIC:
            return self.reply(404, {})
        path, mime = STATIC[self.path]
        self.reply(200, (HERE / path).read_bytes(), mime)

    def do_POST(self):
        if (self.headers.get("Transfer-Encoding") or self.path != "/api" or self.headers.get("Host") != self.server.host
                or self.headers.get("Origin") != "http://" + self.server.host
                or self.headers.get("X-Tonic") != "1"
                or self.headers.get_content_type() != "application/json"):
            return self.reply(403, {"error": "Local dashboard only."})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 8192:  # Room for a message and the IDs of every synced client.
                raise ValueError
            self.connection.settimeout(15)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
            if body.get("op") == "watch" and self.server.fleet.access.allowed():
                return self.stream(body)
            result = self.server.fleet.handle(body)
        except (TypeError, ValueError, RecursionError):
            return self.reply(400, {"error": "Invalid control request."})
        except (OSError, subprocess.SubprocessError):
            return self.reply(503, {"error": "Local Docker unavailable."})
        self.reply(200, result, image_type(result) if isinstance(result, bytes) else "application/json")


def demo_worker(index):
    name = "test"
    root = "/tmp/.local/share/tonic/profiles"
    return docker("run", "--rm", "-d", "--network", "none", "--read-only", "--user", "1000:1000",
                  "--cap-drop", "ALL", "--security-opt=no-new-privileges", "--tmpfs", "/tmp:mode=1777",
                  "--label", LABEL + "=demo", "-v", "tonic-dev-cache:/cache:ro",
                  "-e", "TONIC_PROFILE_ROOT=" + root, "tonic-local:dev",
                  "/cache/target/debug/tonic-stub-worker", "--profile", name,
                  "--control-socket", root + "/test/control.sock",
                  "--mode", "cpu-render" if index < 2 else "minimal",
                  "--fps", "15" if index < 2 else "1")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--demo", type=int, choices=range(11), default=0)
    args = parser.parse_args()
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if os.getenv("DOCKER_HOST") or not endpoint.startswith("unix://"):
        raise SystemExit("Use a local Docker context with DOCKER_HOST unset.")
    docker("info", "--format", "{{.Architecture}}")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.host = "127.0.0.1:" + str(server.server_port)
    demos = []
    server.fleet = Fleet(demos, endpoint)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for index in range(args.demo):
            demos.append(demo_worker(index))
        server.fleet.access.start()
        server.fleet.supervisor.start()
        server.fleet.raids.start()
        print("Dashboard ready at http://" + server.host, flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.fleet.access.close()
        server.fleet.raids.close()
        server.fleet.supervisor.close()
        server.fleet.scan_pool.shutdown()
        server.fleet.pool.shutdown()
        for worker in server.fleet.workers.values():
            worker.end_look()
            worker.close()
        if demos:
            running = set(docker("ps", "-q", "--no-trunc").splitlines())
            remaining = running.intersection(demos)
            if remaining:
                docker("stop", "-t", "2", *remaining, timeout=30)


if __name__ == "__main__":
    main()
