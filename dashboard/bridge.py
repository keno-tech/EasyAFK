"""Runs inside a single opted-in container. Never forward paths or raw errors."""
import json
import os
from pathlib import Path
import re
import socket
import sys
import time

previous = None
live_frames = True  # Clients started by an older version only take PNG screenshots.
IMAGES = {".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff"}


def private_swap(swaps, encrypted):
    """Free KiB of swap, or 0 if any page could reach an unencrypted disk.

    Client memory includes the session. Only dm-crypt devices and zram qualify.
    """
    free = 0
    for row in swaps.splitlines()[1:]:
        device, _, size, used = row.split()[:4]
        if not re.fullmatch(r"/dev/zram[0-9]+", device) and not encrypted(device):
            return 0
        free += int(size) - int(used)
    return free


def is_encrypted(device, block=Path("/sys/class/block")):
    """Ask the kernel, not the path. The name is dm-N or a mapper name depending on udev."""
    wanted = Path(device).name
    for entry in block.glob("dm-*"):
        try:
            names = (entry.name, (entry / "dm/name").read_text().strip())
            if wanted in names:
                return (entry / "dm/uuid").read_text().startswith("CRYPT-")
        except OSError:
            continue
    return False


def swap_free():
    try:
        return private_swap(Path("/proc/swaps").read_text(), is_encrypted)
    except (OSError, ValueError):
        return 0


def resources():
    global previous
    root = Path('/sys/fs/cgroup')
    try:
        usage = int((root / "memory.current").read_text())
        stats = dict(line.split() for line in (root / "memory.stat").read_text().splitlines())
        cpu = dict(line.split() for line in (root / "cpu.stat").read_text().splitlines())
        now, usec = time.monotonic(), int(cpu["usage_usec"])
        pct = None
        if previous and now > previous[0]:
            pct = round((usec - previous[1]) / (now - previous[0]) / 10000, 1)
        previous = (now, usec)
        return dict(container_kib=usage // 1024, cpu_pct=pct, cpu_usec=usec, clock_ns=time.monotonic_ns(),
                    peak_kib=int((root / "memory.peak").read_text()) // 1024,
                    working_kib=max(0, usage - int(stats["inactive_file"])) // 1024)
    except (OSError, ValueError, KeyError):
        return {}


PROFILE = Path("/tmp/.local/share/tonic/profiles/test")


LOG_TAIL = 1 << 20


def reason(log):
    """What ended the game since the last join: Roblox's code and refused joins."""
    since = log.rpartition("game_join_loadtime")[2]
    codes = re.findall(r"disconnect reason to ([0-9]{3})|Disconnection Notification[.] Reason: ([0-9]{3})", since)
    code = int("".join(codes[-1])) if codes else None
    if code is None and "Lost connection to the game server" in since:
        code = 277
    # The engine repeats old lines, so count each response once.
    refused = re.findall(r"HttpResponse[(]#([0-9]+) [^\n]*/join-game[^\n]*challengedByGcs", since)
    return {"code": code, "challenges": len(set(refused))}


def why():
    logs = (PROFILE / "data/files/appData/logs").glob("*.log")
    with max(logs, key=lambda path: path.stat().st_mtime).open("rb") as log:
        log.seek(max(0, log.seek(0, os.SEEK_END) - LOG_TAIL))
        return reason(log.read().decode(errors="replace"))


def request(command):
    global live_frames
    if command["op"] == "why":
        return why()
    if command["op"] == "frame" and not live_frames:
        command = {"op": "screenshot"}
    data = json.dumps(command).encode()
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(9)
        s.connect(str(PROFILE / "control.sock"))
        s.sendall(len(data).to_bytes(4, "big") + data)
        with s.makefile("rb") as reader:
            length = int.from_bytes(reader.read(4), "big")
            if not 0 < length <= 65536:
                raise ValueError
            reply = json.loads(reader.read(length))
    if reply["status"] in ("screenshot", "frame"):
        path = Path(reply["path"])
        if (path.parent != PROFILE / "screenshots" or path.resolve() != path
                or not re.fullmatch(r"screenshot-[0-9]+-[0-9]+[.](png|jpg)", path.name)):
            raise ValueError
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                image = f.read(8388609)
        finally:
            path.unlink(missing_ok=True)
        if len(image) != reply["bytes"] or len(image) > 8388608 or not image.startswith(IMAGES[path.suffix]):
            raise ValueError
        box = reply.get("text_box")
        # The text being typed travels in front of its frame, so the two always match.
        return b"\0" + json.dumps(box).encode() + b"\n" + image if box else image
    if reply["status"] == "status":
        result = {key: reply.get(key) for key in ("mode", "fps", "state", "rss_kib", "uptime_ms", "place_id")}
        result.update(resources(), swap_free_kib=swap_free())
        return result
    if command["op"] == "frame" and "unknown variant" in reply.get("message", ""):
        live_frames = False
        return request(command)
    if reply["status"] != "ok":
        return {"error": "Worker declined the request. Frames require CPU rendering."}
    return {"ok": True}


def serve():
    for line in sys.stdin:
        try:
            result = request(json.loads(line))
        except (OSError, ValueError, KeyError, TypeError):
            result = {"error": "Worker not ready or request timed out."}
        payload = result if isinstance(result, bytes) else json.dumps(result).encode()
        sys.stdout.buffer.write(len(payload).to_bytes(4, "big") + payload)


JOIN_LIMIT = 150
CHECK_GRACE = 8  # Seconds after a refused join, in case the client still gets in.


def await_join(place, patient=False):
    """Wait for the game. A patient wait has no limit: somebody is completing a security check."""
    started, refused = time.monotonic(), None
    while patient or time.monotonic() - started < JOIN_LIMIT:
        try:
            c = request({"op": "status"})
            if c.get("state") == "in_game":
                if c.get("place_id") != place and not patient:
                    return "other"
                if c.get("mode") == "cpu-render" and c.get("fps") == 5:
                    if not request({"op": "set_tuning", "mode": "minimal", "fps": 1}).get("ok"):
                        return "tuning"
                return "joined"
            if not patient:
                refused = (refused or time.monotonic()) if why()["challenges"] else None
                if refused and time.monotonic() - refused >= CHECK_GRACE:
                    return "check"
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(3 if patient else 1)
    return "timeout"


if __name__ == "__main__":
    if sys.argv[1:] == ["status"]:
        print(json.dumps(request({"op": "status"})))
    elif len(sys.argv) > 1:
        print(await_join(int(sys.argv[1]), patient=sys.argv[2:] == ["patient"]))
    else:
        serve()
