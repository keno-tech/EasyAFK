"""Runs inside a single opted-in container. Never forward paths or raw errors."""
import json
import os
from pathlib import Path
import re
import socket
import sys
import time

previous = None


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


def request(command):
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
    if reply["status"] == "screenshot":
        path = Path(reply["path"])
        if (path.parent != PROFILE / "screenshots" or path.resolve() != path
                or not re.fullmatch(r"screenshot-[0-9]+-[0-9]+[.]png", path.name)):
            raise ValueError
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                png = f.read(8388609)
        finally:
            path.unlink(missing_ok=True)
        if len(png) != reply["bytes"] or len(png) > 8388608 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError
        return png
    if reply["status"] == "status":
        result = {key: reply.get(key) for key in ("mode", "fps", "state", "rss_kib", "uptime_ms", "place_id")}
        result.update(resources())
        return result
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


def await_join(place):
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        try:
            c = request({"op": "status"})
            if c.get("state") == "in_game":
                if c.get("place_id") != place:
                    return "other"
                if c.get("mode") == "cpu-render" and c.get("fps") == 5:
                    if not request({"op": "set_tuning", "mode": "minimal", "fps": 1}).get("ok"):
                        return "tuning"
                return "joined"
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(1)
    return "timeout"


if __name__ == "__main__":
    if len(sys.argv) == 2:
        print(await_join(int(sys.argv[1])))
    else:
        serve()
