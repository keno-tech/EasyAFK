"""One opt-in guild Luck Boost timer per Anime Pixel Legends account, independent of its raid choice."""
import math
import os
from pathlib import Path
import threading
import time

import boostscreen
import pixels
import raids

STORE = Path(os.getenv("EASYAFK_BOOSTS") or Path.home() / ".config" / "easyafk" / "boosts.json")
RETRY = 60  # Seconds before checking a covered menu again. Never repeat a purchase on this shorter timer.
OPEN = {"battle": (50, 441), "guild": (180, 514), "gear": (480, 181)}
LUCK = (933, 590)  # Keep the cursor between the gem and the text for the next picture.


def valid_minutes(value):
    return type(value) is int and 1 <= value <= 1440


def valid(choice):
    return (isinstance(choice, dict) and set(choice) == {"minutes", "last"}
            and valid_minutes(choice["minutes"]) and type(choice["last"]) is int and 0 <= choice["last"] < 10**11)


class Timers:
    """Store the last attempt before pressing, so a restart or lost reply cannot spend twice."""
    def __init__(self, path=STORE, clock=time.time):
        self.choices = raids.Choices(path, valid)
        self.clock, self.lock = clock, threading.RLock()
        self.retry = {}
        self.working = None

    def set(self, name, minutes):
        name = name.lower()
        with self.lock:
            old = self.choices.get(name)
            if minutes is not None and not valid_minutes(minutes):
                raise ValueError
            if (old or {}).get("minutes") != minutes:
                choice = {"minutes": minutes, "last": old["last"] if old else 0} if minutes else None
                self.choices.set(name, choice)
                self.retry.pop(name, None)
            return self.summary(name)

    def summary(self, name):
        name = name.lower()
        with self.lock:
            choice = self.choices.get(name)
            if not choice:
                return None
            retry, reason = self.retry.get(name, (0, ""))
            due = choice["last"] + choice["minutes"] * 60 if choice["last"] else 0
            return dict(choice, working=self.working == name, reason=reason,
                        next_s=max(0, math.ceil(max(retry, due) - self.clock())))

    def due(self, name):
        timer = self.summary(name)
        return bool(timer and not timer["working"] and not timer["next_s"])

    def visit(self, worker, sleep, stopped):
        name = worker.name.lower()
        with self.lock:
            if self.working or not self.due(name):
                return
            choice = self.choices.get(name)
            self.working = name

        def cancelled():
            return stopped() or self.choices.get(name) is not choice

        def reserve():
            nonlocal choice
            with self.lock:
                if cancelled() or not worker.looking:
                    return False
                saved = dict(choice, last=math.ceil(self.clock()))
                self.choices.set(name, saved)
                choice = saved
                self.retry.pop(name, None)
                return True

        reason = "screen"
        try:
            result, reason = Visit(worker, choice, reserve, sleep, cancelled).run()
            if result == "taken":
                reason = "busy"
        except OSError:
            reason = "save"
        except ValueError:
            reason = "screen"
        finally:
            with self.lock:
                self.working = None
                if not cancelled() and reason:
                    self.retry[name] = (self.clock() + RETRY, reason)


class Visit(raids.Visit):
    """Use the same temporary render, input lane and manual takeover checks as raid visits."""

    def __init__(self, worker, choice, reserve, sleep, stopped):
        super().__init__(worker, choice, False, sleep=sleep, stopped=stopped)
        self.reserve = reserve

    def page(self):
        data = self.worker.call({"op": "screenshot"})
        return boostscreen.read(pixels.decode(data)) if isinstance(data, bytes) else ""

    def purchase(self):
        # The pointer has moved. Verify the price and the clover again immediately before button-down.
        return self.page() == "luck" and not self.over() and self.reserve()

    def walk(self):
        opened = set()
        self.worker.hurry(raids.CLICK_FPS)
        try:
            for _ in range(10):
                if self.over():
                    return "taken", ""
                page = self.page()
                if page == "confirm":
                    return "failed", "screen"  # Somebody else opened this prompt.
                if page == "luck":
                    sent = self.click(LUCK, self.purchase)
                    # Only confirm a prompt we opened ourselves. Never double-click a price button.
                    if sent:
                        sent = self.click(LUCK, lambda: self.page() == "confirm")
                    self.mouse("move", raids.ASIDE)
                    self.sleep(raids.CLICK_WAIT)
                    return ("pressed", "") if sent else ("failed", "screen")
                if page in OPEN and page not in opened:
                    opened.add(page)
                    self.click(OPEN[page])
                    self.mouse("move", raids.ASIDE)
                self.sleep(raids.CLICK_WAIT)
            return "failed", "unavailable" if page == "unavailable" else "screen"
        finally:
            # A raid result or a revive prompt can appear in the middle of the visit.
            if not self.over() and self.page() in ("guild", "gear", "luck", "confirm", "unavailable"):
                self.click(boostscreen.CLOSE)
                self.mouse("move", raids.ASIDE)
