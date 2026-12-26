"""Look after idle accounts in Anime Pixel Legends, with or without a page open: put them in their raid.

An account that comes back from a disconnect lands in another mode. This looks at its picture and clicks through
the game's own menu, one recognised button at a time. It never touches an account that somebody is using.

It also closes the player list and chat of Roblox soon after an account joined. That has to happen early: a parked
client is so slow that Roblox stops the scripts of its own windows after a while ("Script timeout" in its log).
Then they stay as they are until the next join, and an open list covers a part of the raid menu.
"""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sys
import threading
import time

import pixels
import raidscreen as game

STORE = Path(os.getenv("EASYAFK_RAIDS") or Path.home() / ".config" / "easyafk" / "raids.json")
PLACE = 127888232241302
EVERY = 3
MINUTE = 60
AGAIN = 10 * MINUTE       # How often an account in its raid is looked at
CONFIRM = 3 * MINUTE      # The first time after it got in
FALLEN = 30 * MINUTE      # After it keeps losing its raid
FALLS = 3
RETRY = (1 * MINUTE, 2 * MINUTE, 5 * MINUTE, 15 * MINUTE)
JOINED = 12               # The game is still loading.
LEFT_ALONE = 3 * MINUTE   # Somebody who let go of an account may be back in a moment.
CALM_FPS = 5              # A preview. Anything faster means that somebody uses it.

VISIT_LIMIT = 150
UNREADABLE = 12           # Pictures in a row
UNDRAWN = 4               # Pictures to wait before trusting a tab that has only one known boss.
SAME_CLICKS = 4
DRAW_WAIT = 2.5
CLICK_WAIT = 1.5
BLANK_WAIT = 2
PRESS = .25               # At a few pictures a second, a shorter one could be missed.
CLICK_FPS = 10
WINDOW_FPS = 60           # The buttons of Roblox itself miss clicks when it draws slowly.
TIDY_TRIES = 2            # For each join. After that they are stuck.
LEAVE_TWICE = .7          # The game asks for a second tap within 2 seconds.

DONE = float("inf")       # Never again before it leaves its game

PLAY, VIEW_BOSSES, START, AUTO = (50, 118), (505, 441), (420, 534), (640, 618)  # Above the chat
COLLECT = (640, 495)      # What the team earned while the account was away
EASIER, HARDER, LEAVE = (626, 256), (1154, 256), (546, 170)
LIST_CLOSE, CHAT = (1121, 73), (138, 34)
ASIDE = (640, 680)        # Nothing to read there. A pointer on a word would hide it.


def valid(choice):
    return (isinstance(choice, dict) and set(choice) == {"boss", "difficulty"}
            and all(isinstance(value, str) for value in choice.values())
            and choice["boss"] in game.BOSSES and choice["difficulty"] in game.DIFFICULTIES)


class Choices:
    """Settings by account name. Raids and guild boosts use separate files."""
    def __init__(self, path=STORE, validate=valid):
        self.path, self.lock = Path(path), threading.Lock()
        try:
            saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            saved = {}
        except (OSError, ValueError) as error:
            print(f"Saved {self.path.stem} are unreadable: {type(error).__name__}", file=sys.stderr, flush=True)
            saved = {}
        saved = saved if isinstance(saved, dict) else {}
        self.all = {name: choice for name, choice in saved.items() if validate(choice)}

    def get(self, name):
        return self.all.get(name.lower())

    def set(self, name, choice):
        with self.lock:
            others = {key: value for key, value in self.all.items() if key != name.lower()}
            after = {**others, name.lower(): choice} if choice else others
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            draft = self.path.with_suffix(".new")
            draft.write_text(json.dumps(after, indent=1))
            draft.replace(self.path)
            self.all = after


# ---------- What to do next. No I/O. ----------

@dataclass(frozen=True)
class Seen:
    """What the pictures before this one showed, since the visit began."""
    blanks: int = 0        # With nothing to do, in a row
    free: bool = False     # The last fight on them was surely no raid.
    tabs: tuple = ()       # The ones in the raid menu that were looked at

    def after(self, screen):
        tabs = self.tabs if screen.tab in (None, *self.tabs) else (*self.tabs, screen.tab)
        return replace(self, tabs=tabs, free=screen.page == "battle" if screen.page in ("battle", "raid") else self.free)


def step(screen, want, leave, seen=Seen()):
    """What to do about one picture: (what, where or why). leave: it is in a raid, but maybe not the chosen one."""
    if screen.page == "raid":
        if not leave:
            return "in", None
        return ("leave", LEAVE) if screen.can_leave else ("wait", None)
    if screen.revive:
        return "wait", None  # It goes away by itself, and one of its buttons costs Robux.
    if screen.page in ("play", "bosses") and not seen.free:
        # Somebody left this menu open. There may be a raid behind it, so look first.
        return ("close", screen.close) if screen.close else ("wait", None)
    if screen.page == "play":
        return "click", VIEW_BOSSES
    if screen.page == "bosses":
        return choose(screen, want, seen)
    if screen.reward:
        return "click", COLLECT
    if screen.close:
        return "close", screen.close
    return ("click", PLAY) if screen.page == "battle" else ("wait", None)


def choose(screen, want, seen):
    if not screen.difficulty or screen.auto is None or not screen.ready:
        return "wait", None
    if not screen.drawn and seen.blanks < UNDRAWN:
        return "wait", None
    # A shared tab alone cannot tell us which raid would start. Require its artwork to match.
    possible = (screen.boss,) if screen.drawn else game.TAB_BOSSES[screen.tab]
    if possible != (want["boss"],):
        usual = next(tab for tab, bosses in enumerate(game.TAB_BOSSES) if want["boss"] in bosses)
        left = [tab for tab in (usual, *range(len(game.TABS))) if tab not in (*seen.tabs, screen.tab)]
        return ("click", (game.TABS[left[0]], game.TAB_Y)) if left else ("fail", "boss")
    levels = list(game.DIFFICULTIES)
    away = levels.index(want["difficulty"]) - levels.index(screen.difficulty)
    if away > 0 and screen.listed:
        away = 0  # The list covers this button and is stuck, or it would be closed by now. Easier is better than none.
    if away:
        return "click", HARDER if away > 0 else EASIER
    return ("start", START) if screen.auto else ("click", AUTO)


@dataclass(frozen=True)
class Watch:
    calm: float | None = None  # Since when it is in the game and nobody uses it
    rest: float = JOINED       # How long it must be calm first
    due: float = 0.0
    leave: bool = False        # The choice is new, so a raid that is going on may be another one.
    entered: bool = False      # Got into its raid since it joined the game
    seen: float | None = None  # When it was last seen in its raid
    tidied: int = 0            # How often the windows of Roblox were closed since it joined
    looks: int = 0             # Since it joined
    fails: int = 0
    falls: int = 0
    phase: str = "waiting"     # waiting, going, in or failed
    reason: str = ""
    easier: str = ""           # Why its raid is easier than the chosen one


def observe(watch, client, now):
    """The next watch, and whether to look at the account now."""
    if client.get("state") != "in_game" or client.get("rejoin"):
        # It may come back in another mode.
        return Watch(leave=watch.leave), False
    if client.get("mode") != "minimal" and (client.get("fps") or 0) > CALM_FPS:
        return replace(watch, calm=None, rest=LEFT_ALONE, due=0.0 if watch.due < DONE else DONE,
                       phase="in" if watch.phase == "in" else "waiting", reason=""), False
    if watch.calm is None:
        watch = replace(watch, calm=now)
    return watch, now - watch.calm >= watch.rest and now >= watch.due


def learned(watch, result, reason, now):
    """After a visit: in (it was there), got_in, failed, or taken (somebody picked it up, or it left the game)."""
    if result == "tidy":
        # Once more, in case they came up late. After that the scripts may have stopped, and nothing here helps.
        return replace(watch, due=now + CONFIRM if watch.looks < 2 else DONE)
    if result == "taken":
        return replace(watch, calm=None, rest=LEFT_ALONE, phase="waiting", reason="")
    if result == "failed":
        wait = RETRY[min(watch.fails, len(RETRY) - 1)]
        return replace(watch, fails=watch.fails + 1, due=now + wait, phase="failed", reason=reason)
    easier = watch.easier if result == "in" else reason
    good = replace(watch, leave=False, entered=True, seen=now, fails=0, phase="in", reason=easier, easier=easier)
    if result == "in":
        return replace(good, falls=0, due=now + AGAIN)
    falls = watch.falls + 1 if watch.entered and not watch.leave else 0
    if falls >= FALLS:
        return replace(good, falls=falls, due=now + FALLEN, phase="failed", reason="falls")
    return replace(good, falls=falls, due=now + CONFIRM)


# ---------- Doing it ----------

class Visit:
    """One look at an account, and the way into its raid if it is not there."""
    def __init__(self, worker, want, leave, going=lambda: None, clock=time.monotonic, sleep=time.sleep,
                 stopped=lambda: False):
        self.worker, self.want, self.leave, self.going = worker, want, leave, going
        self.clock, self.sleep, self.stopped = clock, sleep, stopped
        self.acted = self.started = False
        self.tidied, self.easier = 0, ""

    def over(self):
        """True once somebody else took over, or the dashboard closes."""
        return not self.worker.looking or self.stopped()

    def picture(self):
        data = self.worker.call({"op": "screenshot"})
        return game.read(pixels.decode(data)) if isinstance(data, bytes) else game.Screen()

    def mouse(self, action, spot, button=0):
        """False if nothing was sent. A button that was pressed is always let go."""
        if self.over() and action != "button-up":
            return False
        cmd = {"op": "send_mouse", "action": action, "x": spot[0], "y": spot[1], "button": button, "wheel": 0}
        return "error" not in self.worker.lane.push(cmd).result()

    def tidy(self, tries):
        """Close the player list and chat of Roblox. A click on the chat opens it again, so look each time."""
        if tries <= 0:
            return
        while not self.over():
            screen = self.picture()
            left = ["player list"] * screen.listed + ["chat"] * screen.chatting
            if self.over():
                return
            if not left or self.tidied >= tries:
                if self.tidied:  # Only for the log. Nobody has to act on it.
                    print(f"{self.worker.name}: {' and '.join(left) + ' still open' if left else 'windows closed'}"
                          f" after {self.tidied} tries", flush=True)
                return
            self.tidied += 1
            self.worker.hurry(WINDOW_FPS)
            self.sleep(CLICK_WAIT)
            for spot in (LIST_CLOSE,) * screen.listed + (CHAT,) * screen.chatting:
                self.click(spot)
            self.mouse("move", ASIDE)
            self.sleep(CLICK_WAIT)

    def click(self, spot, before_press=None):
        if not self.mouse("move", spot):
            return
        self.sleep(PRESS)
        if game.near_revive(spot) and not self.picture().page:
            return  # Something came up since the last picture. This click might offer to pay Robux.
        if before_press and not before_press():
            return
        if self.mouse("button-down", spot, 1):
            self.sleep(PRESS)
            released = self.mouse("button-up", spot, 1)
            self.sleep(PRESS)
            return released

    def act(self, what, spot):
        if not self.acted:
            self.acted = True
            self.going()
            self.worker.hurry(CLICK_FPS)
        self.click(spot)
        if what == "leave":
            self.sleep(LEAVE_TWICE)
            self.click(spot)
        if what == "start":
            self.leave, self.started = False, True
        self.mouse("move", ASIDE)
        self.sleep(CLICK_WAIT)

    def run(self, tries=0):
        if "error" in self.worker.begin_look(CALM_FPS):
            return "taken", ""
        try:
            self.sleep(DRAW_WAIT)
            self.tidy(tries)
            return self.walk() if self.want else ("tidy", "")
        finally:
            self.worker.end_look()

    def walk(self):
        end, seen, last, same = self.clock() + VISIT_LIMIT, Seen(), None, 0
        while self.clock() < end:
            screen = self.picture()
            if self.over():
                return "taken", ""
            what, where = step(screen, self.want, self.leave, seen)
            seen = seen.after(screen)
            if what == "in":
                return "got_in" if self.started else "in", self.easier
            if what == "wait":
                seen = replace(seen, blanks=seen.blanks + 1)
                if seen.blanks >= UNREADABLE:
                    return self.give_up(screen, "unknown")
                self.sleep(BLANK_WAIT)
                continue
            if what == "fail":
                return self.give_up(screen, where)
            if what == "start":
                self.easier = "list" if screen.difficulty != self.want["difficulty"] else ""
            seen, same = replace(seen, blanks=0), same + 1 if last == (what, where) else 1
            last = what, where
            if same > SAME_CLICKS:
                return self.give_up(screen, "refused" if what == "start" else "stuck")
            self.act(what, where)
        return self.give_up(game.Screen(), "stuck")

    def give_up(self, screen, reason):
        if self.acted and screen.close and not screen.revive:  # Do not leave a menu open that this opened.
            self.act("close", screen.close)
        return "failed", reason


class Keeper:
    """Looks at the accounts in turn. One at a time, because drawing needs the processor."""
    def __init__(self, clients, turn, choices=None, clock=time.monotonic, sleep=None, boosts=None):
        self.clients, self.turn, self.clock = clients, turn, clock
        self.choices = choices or Choices()
        self.boosts = boosts
        self.stop, self.lock = threading.Event(), threading.Lock()
        self.sleep = sleep or self.stop.wait
        self.watches = {}
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=15)

    def run(self):
        while not self.stop.wait(EVERY):
            try:
                self.tick()
            except Exception as error:  # One bad round must not end this for good.
                print(f"Raid check failed: {type(error).__name__}", file=sys.stderr, flush=True)

    def choose(self, worker, choice):
        """The user chose a raid for an account, or None for no more raids."""
        if choice == self.choices.get(worker.name):
            return
        self.choices.set(worker.name, choice)
        with self.lock:
            others = {cid: watch for cid, watch in self.watches.items() if cid != worker.id}
            old = self.watches.get(worker.id, Watch())
            self.watches = {**others, worker.id: Watch(leave=bool(choice), rest=0, tidied=old.tidied, looks=old.looks,
                                                       due=0.0 if choice else DONE)}

    def tick(self):
        here = [(worker, client) for worker, client in self.clients() if client.get("place_id") == PLACE]
        due = []
        boost = None
        with self.lock:
            watches = {}
            for worker, client in here:
                now = self.clock()
                watch, ready = observe(self.watches.get(worker.id, Watch()), client, now)
                watches[worker.id] = watch
                # A boost has its own timer, even if this account never runs raids.
                if (self.boosts and boost is None and watch.calm is not None and now - watch.calm >= watch.rest
                        and not worker.demo and self.boosts.due(worker.name)):
                    boost = worker
                if ready:
                    # Raids first. Closing the windows of other accounts can wait a little.
                    due.append((not self.choices.get(worker.name), watches[worker.id].due, worker))
            self.watches = watches
        if boost is not None:
            if self.turn.acquire(blocking=False):
                try:
                    self.boosts.visit(boost, self.sleep, self.stop.is_set)
                finally:
                    self.turn.release()
            return
        if not due:
            return
        self.visit(min(due, key=lambda item: item[:2])[2])

    def visit(self, worker):
        with self.lock:
            before, want = self.watches.get(worker.id), self.choices.get(worker.name)
        if before is None or not self.turn.acquire(blocking=False):
            return
        before = replace(before, looks=before.looks + 1)
        visit = Visit(worker, want, before.leave, lambda: self.going(worker.id, before), self.clock, self.sleep,
                      self.stop.is_set)
        try:
            result, reason = visit.run(TIDY_TRIES - before.tidied)
        except (OSError, ValueError):  # It closed, or its picture was damaged.
            result, reason = "failed", "unknown"
        finally:
            self.turn.release()
        with self.lock:
            # The user may have chosen something else meanwhile. Then that starts over.
            if worker.id in self.watches and self.choices.get(worker.name) == want:
                after = replace(learned(before, result, reason, self.clock()), leave=visit.leave and result != "in",
                                tidied=before.tidied + visit.tidied)
                self.watches = {**self.watches, worker.id: after}

    def going(self, cid, before):
        with self.lock:
            if cid in self.watches:
                self.watches = {**self.watches, cid: replace(before, phase="going", reason="")}

    def summary(self, worker):
        """What the page shows, or None if this account may do what it likes."""
        choice = self.choices.get(worker.name)
        if not choice:
            return None
        watch, now = self.watches.get(worker.id, Watch()), self.clock()
        return dict(choice, phase=watch.phase, reason=watch.reason,
                    again_s=max(0, round(watch.due - now)) if watch.phase == "failed" else None,
                    seen_s=None if watch.seen is None else round(now - watch.seen))
