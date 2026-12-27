"""Rejoin clients that lost their game, with or without a page open."""
from concurrent.futures import ThreadPoolExecutor
import socket
import sys
import threading
import time

import rejoin

EVERY = 3
TOGETHER = 2  # Joining loads the game again, so only a few clients do it at once.
# Parked clients slowly take memory back. Shrink them again, but not all the time.
GROWN_KIB = 400 << 10
SHRINK_EVERY = 300
ROBLOX = ("gamejoin.roblox.com", 443)


def online():
    """Without internet every try would fail and be used up."""
    try:
        with socket.create_connection(ROBLOX, timeout=3):
            return True
    except OSError:
        return False


class Supervisor:
    def __init__(self, workers, online=online, clock=time.monotonic, allowed=lambda: True):
        self.workers, self.online, self.clock = workers, online, clock
        self.allowed = allowed
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.plans = {}
        self.shrunk = {}

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def close(self):
        self.stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def run(self):
        while not self.stop.wait(EVERY):
            try:
                self.tick()
            except Exception as error:  # One bad round must not end rejoining for good.
                print(f"Rejoin check failed: {type(error).__name__}", file=sys.stderr, flush=True)

    def tick(self):
        if not self.allowed():
            return
        workers = [w for w in self.workers() if not w.demo]
        clients = list(self.pool.map(lambda w: w.recent(EVERY), workers))
        with self.lock:
            ids = {w.id for w in workers}
            self.plans = {cid: plan for cid, plan in self.plans.items() if cid in ids}
        self.shrunk = {cid: at for cid, at in self.shrunk.items() if cid in ids}
        reachable = None
        for worker, client in zip(workers, clients):
            before = self.plans.get(worker.id, rejoin.Plan())
            plan, action = rejoin.observe(before, client, self.clock())
            if action == "launch":
                if self.trying() >= TOGETHER:
                    action = None
                else:
                    reachable = self.online() if reachable is None else reachable
                    action = action if reachable else None
            if action == "launch":
                plan = self.launch(worker, plan, client["state"])
            elif action == "check":
                plan = self.check(worker, plan)
            elif action == "ask":
                plan = rejoin.refused(plan, client.get("place_id"), worker.why() or {}, self.clock())
            elif action == "park":
                self.shrink(worker)
            elif self.grown(worker, client):
                self.shrink(worker)
            self.save(worker.id, before, plan)

    def grown(self, worker, client):
        return (client.get("parked") and client.get("state") == "in_game" and not client.get("quiet_s")
                and (client.get("container_kib") or 0) > GROWN_KIB
                and self.clock() - self.shrunk.get(worker.id, float("-inf")) >= SHRINK_EVERY)

    def shrink(self, worker):
        self.shrunk = {**self.shrunk, worker.id: self.clock()}
        worker.repark()

    def trying(self):
        with self.lock:
            return sum(plan.phase == "trying" for plan in self.plans.values())

    def save(self, cid, before, plan):
        """Keep the new plan, unless the user asked for a rejoin meanwhile."""
        with self.lock:
            if self.plans.get(cid, rejoin.Plan()) == before:
                self.plans = {**self.plans, cid: plan}

    def check(self, worker, plan):
        why = worker.why()
        if why is None:  # A refusal must not be missed, but nor may one client hold up the rest.
            if self.clock() - plan.since < 2 * rejoin.JOIN_LIMIT:
                return plan
            why = {}
        return rejoin.failed(plan, why, self.clock())

    def launch(self, worker, plan, state):
        why = worker.why()
        if why is None:
            return plan  # Never rejoin without knowing why the game ended. Ask again next time.
        plan, allowed = rejoin.cleared(plan, why, state, self.clock())
        if not allowed or not self.allowed():
            return plan
        plan = rejoin.launched(plan, why, self.clock())
        if "error" in worker.join(plan.place):
            return rejoin.failed(plan, {}, self.clock())
        return plan

    def request(self, worker, client):
        plan = rejoin.requested(self.plans.get(worker.id, rejoin.Plan()), client, self.clock())
        if plan is None:
            return {"error": "No game to rejoin. Shut this client down and start it again."}
        with self.lock:
            self.plans = {**self.plans, worker.id: plan}
        return {"ok": True}

    def summary(self, cid):
        return rejoin.summary(self.plans.get(cid, rejoin.Plan()), self.clock())
