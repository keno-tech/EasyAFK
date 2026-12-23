"""Measure clients from outside through the local Docker API.

A parked client has almost no CPU time, so nothing here runs inside its container.
"""
import http.client
import json
import socket
import time


class Link:
    """Tell a live server connection from a dead one by inbound packets.

    The engine can keep reporting in_game after its connection is gone. A joined
    client receives roughly 20 to 40 packets a second, even when parked.
    """
    WINDOW = 10
    MIN_PACKETS = 50

    def __init__(self):
        self.base = self.since = self.alive = None

    def update(self, packets, now):
        """Return seconds of silence, or 0 while traffic is flowing."""
        if self.base is None or packets - self.base >= self.MIN_PACKETS:
            self.base, self.since, self.alive = packets, now, now
        elif now - self.since >= self.WINDOW:
            # Start a new window so stray packets never add up to a live link.
            self.base, self.since = packets, now
        quiet = now - self.alive
        return round(quiet) if quiet >= self.WINDOW else 0


class Meter:
    def __init__(self, endpoint, cid):
        self.path, self.id = endpoint.removeprefix("unix://"), cid
        self.link = Link()
        self.cpu = None

    def get(self, what):
        connection = http.client.HTTPConnection("localhost", timeout=5)
        connection.sock = socket.socket(socket.AF_UNIX)
        try:
            connection.sock.settimeout(5)
            connection.sock.connect(self.path)
            connection.request("GET", f"/containers/{self.id}/{what}")
            response = connection.getresponse()
            if response.status != 200:
                raise OSError("Docker API refused the request")
            return json.load(response)
        finally:
            connection.close()

    def sample(self):
        """Return resource use, seconds without server traffic and whether CPU is limited."""
        try:
            stats, now = self.get("stats?stream=false&one-shot=true"), time.monotonic()
            memory, usec = stats["memory_stats"], stats["cpu_stats"]["cpu_usage"]["total_usage"] // 1000
            pct = None
            if self.cpu and now > self.cpu[0]:
                pct = round((usec - self.cpu[1]) / (now - self.cpu[0]) / 10000, 1)
            self.cpu = (now, usec)
            packets = sum(n["rx_packets"] for n in stats.get("networks", {}).values())
            return dict(container_kib=memory["usage"] // 1024,
                        working_kib=max(0, memory["usage"] - memory["stats"]["inactive_file"]) // 1024,
                        cpu_pct=pct, cpu_usec=usec, clock_ns=time.monotonic_ns(),
                        quiet_s=self.link.update(packets, now),
                        parked=self.get("json")["HostConfig"]["CpuQuota"] > 0)
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return {}
