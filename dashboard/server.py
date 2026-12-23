"""Loopback-only UI for explicitly attached local EasyAFK sessions."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

import budget
import lane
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
INPUTS = ("send_key", "send_mouse")
STATIC = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}


def docker(*args, timeout=10):
    return subprocess.check_output(["docker", *args], timeout=timeout, text=True).strip()


def force_stop(cid):
    """Sessions have no time limit, so a client that hangs while closing would stay forever."""
    try:
        docker("stop", "-t", "3", cid, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass  # Normal: it already closed and its container is gone.


def number(v, lo, hi):
    return type(v) in (float, int) and lo <= v <= hi


def command(body):
    op = body.get("op")
    if op == "frame":
        return {"op": "screenshot"}
    if op == "shutdown":
        return {"op": op}
    if op == "tune":
        mode, fps = body.get("mode"), body.get("fps")
        if mode in ("minimal", "cpu-render") and type(fps) is int and 1 <= fps <= 60:
            return {"op": "set_tuning", "mode": mode, "fps": fps}
    if op == "send_key":
        key, down = body.get("evdev_code"), body.get("down")
        if type(key) is int and 1 <= key <= 767 and type(down) is bool:
            return {"op": op, "evdev_code": key, "down": down}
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
                if cmd["op"] == "screenshot" and data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return data
                return json.loads(data)
            except (OSError, ValueError):
                self.close()
                return {"error": "Client disconnected."}


class Worker:
    def __init__(self, cid, name, demo, endpoint=""):
        self.id, self.name, self.demo = cid, name, demo
        self.meter = watch.Meter(endpoint, cid)
        self.budget_lock = threading.Lock()
        self.tune_lock = threading.Lock()
        self.cancel = threading.Event()
        self.parking = None
        self.control, self.frames = Bridge(cid), Bridge(cid)
        self.lane = lane.Lane(self.call)
        self.last = {}
        self.meter_lock = threading.Lock()
        self.seen = (float("-inf"), {})

    def close(self):
        self.cancel.set()
        self.lane.close()
        for bridge in (self.control, self.frames):
            with bridge.lock:
                bridge.close()

    def call(self, cmd):
        if cmd["op"] == "screenshot":
            return self.frames.call(cmd)
        return self.control.call(cmd)

    def restore(self):
        """Give the client its full budget, stopping any squeeze in progress."""
        self.cancel.set()
        with self.budget_lock:
            budget.restore(self.id)

    def park(self, cancel):
        with self.budget_lock:
            if not cancel.is_set():
                budget.park(self.id, self.last.get("swap_free_kib"), cancel.is_set)

    def tune(self, cmd):
        with self.tune_lock:
            if cmd["mode"] == "minimal":
                self.lane.settle(SETTLE_WAIT)
            return self.apply(cmd)

    def apply(self, cmd):
        if self.demo:
            return self.call(cmd)
        self.restore()
        result = self.call(cmd)
        if result.get("ok") and self.last:
            self.last = dict(self.last, mode=cmd["mode"], fps=cmd["fps"])
        if cmd["mode"] == "minimal" and result.get("ok") and self.last.get("state") == "in_game":
            self.start_parking()
        return result

    def start_parking(self):
        self.cancel.set()  # An older squeeze must not outlive its only way to be stopped.
        self.cancel = threading.Event()
        self.parking = threading.Thread(target=self.park, args=(self.cancel,), daemon=True)
        self.parking.start()

    def repark(self):
        """Shrink a client again after a rejoin, unless somebody is using it."""
        with self.tune_lock:
            if self.last.get("mode") == "minimal" and self.last.get("state") == "in_game":
                self.start_parking()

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
        return dict(data, id=self.id, name=self.name, demo=self.demo)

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
            if data.get("mode") == "minimal" and self.frames.lock.acquire(blocking=False):
                try:
                    self.frames.close()
                finally:
                    self.frames.lock.release()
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


class Fleet:
    def __init__(self, demos, endpoint=""):
        self.demos, self.endpoint = demos, endpoint
        self.launches = Launches()
        self.saved = saved_accounts.SavedAccounts()
        self.workers = {}
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=10)
        self.serial = 0
        self.scan_pool = ThreadPoolExecutor(max_workers=1)
        self.scan = None
        self.last_scan = 0.0
        self.supervisor = supervisor.Supervisor(self.snapshot)

    def listed(self, worker):
        client, plan = worker.status(), self.supervisor.summary(worker.id)
        return dict(client, rejoin=plan) if plan else client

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
                       "--format", '{{.ID}} {{.Label "tonic.dashboard"}} {{.Label "tonic.account"}}').splitlines()
        active = {}
        for row in reversed(lines):
            cid, _, tag = row.partition(" ")
            tag, _, alias = tag.partition(" ")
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
                worker = Worker(cid, name, tag == "demo", self.endpoint)
            active[cid] = worker
        # Input must never wait on Docker discovery or departed workers.
        with self.lock:
            old, self.workers = self.workers, active
        for cid in old.keys() - active.keys():
            old[cid].close()
        return list(active.values())

    def together(self, cmd, body):
        """Send one input or setting to several clients at the same moment."""
        ids = body["ids"]
        if (cmd["op"] not in (*INPUTS, "set_tuning") or "id" in body or not isinstance(ids, list)
                or not 0 < len(ids) <= MAX_SYNC or len(set(map(str, ids))) != len(ids)
                or not all(isinstance(cid, str) and re.fullmatch("[0-9a-f]{64}", cid) for cid in ids)):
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

    def rejoin(self, body):
        with self.lock:
            worker = self.workers.get(body.get("id"))
        if worker is None or worker.demo:
            return {"error": "Select a connected client."}
        return self.supervisor.request(worker, worker.recent(supervisor.EVERY))

    def handle(self, body):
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
            if result["canSignIn"]:
                result.update(signin=self.saved.status(), accounts=self.saved.accounts(),
                              accountsProblem=self.saved.problem)
            return result
        if body.get("op") == "rejoin":
            return self.rejoin(body)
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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 15

    def log_message(self, *_):
        pass

    def reply(self, code, payload, mime="application/json"):
        if isinstance(payload, dict):
            payload = json.dumps(payload).encode()
        self.send_response(code)
        if code >= 400:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", mime if mime == "image/png" else mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(payload)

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
            if not 0 < size <= 4096:
                raise ValueError
            self.connection.settimeout(15)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
            result = self.server.fleet.handle(body)
        except (TypeError, ValueError, RecursionError):
            return self.reply(400, {"error": "Invalid control request."})
        except (OSError, subprocess.SubprocessError):
            return self.reply(503, {"error": "Local Docker unavailable."})
        self.reply(200, result, "image/png" if isinstance(result, bytes) else "application/json")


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
        server.fleet.supervisor.start()
        print("Dashboard ready at http://" + server.host, flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.fleet.supervisor.close()
        server.fleet.scan_pool.shutdown()
        server.fleet.pool.shutdown()
        for worker in server.fleet.workers.values():
            worker.close()
        if demos:
            running = set(docker("ps", "-q", "--no-trunc").splitlines())
            remaining = running.intersection(demos)
            if remaining:
                docker("stop", "-t", "2", *remaining, timeout=30)


if __name__ == "__main__":
    main()
