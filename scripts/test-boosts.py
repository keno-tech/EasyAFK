"""Guild Luck Boost detection and scheduling with real menu pixels, a fake clock and no game account."""
from concurrent.futures import Future
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import boosts
import boostscreen
import pixels
import raids
import server

SCREENS = {path.stem: path.read_bytes() for path in (ROOT / "scripts" / "boosts").glob("*.png")}
IDLE = dict(place_id=raids.PLACE, mode="minimal", fps=1, state="in_game")
ID = "a" * 64


class ScreenTests(unittest.TestCase):
    def test_menus_and_other_windows(self):
        for name, page in (("battle", "battle"), ("home", "guild"), ("gear", "gear"),
                           ("luck", "luck"), ("confirm", "confirm")):
            self.assertEqual(boostscreen.read(pixels.decode(SCREENS[name])), page)
        for name in ("fallen", "fallen-over-menu", "result", "play", "owl-abyss", "welcome"):
            data = (ROOT / "scripts" / "screens" / (name + ".png")).read_bytes()
            self.assertEqual(boostscreen.read(pixels.decode(data)), "", name)

    def test_clover_gem_price_and_button_are_all_required(self):
        for area in ((951, 286, 1069, 402), (890, 573, 924, 598), (961, 571, 972, 582),
                     (888, 554, 1133, 561), (895, 606, 1129, 613)):
            picture = pixels.decode(SCREENS["luck"])
            left, top, right, bottom = area
            for y in range(top, bottom):
                row = picture.rows[y]
                picture.rows[y] = row[:left*4] + bytes((right-left)*4) + row[right*4:]
            self.assertEqual(boostscreen.read(picture), "unavailable", area)

    def test_slight_colour_changes(self):
        for factor in (.95, 1.05):
            picture = pixels.decode(SCREENS["luck"])
            table = bytes(min(255, round(n * factor)) for n in range(256))
            picture.rows = [row.translate(table) for row in picture.rows]
            self.assertEqual(boostscreen.read(picture), "luck")


class Client:
    name, id, demo = "Tester", ID, False

    def __init__(self):
        self.lane, self.looking = self, False
        self.page, self.start_tab = "battle", "home"
        self.clicks, self.presses, self.reads = [], [], 0
        self.on_frame = lambda: None
        self.on_press = lambda: None
        self.prompt = "confirm"
        self.status = dict(IDLE)

    def recent(self, _):
        return self.status

    def begin_look(self, _):
        self.looking = True
        return {"ok": True}

    def end_look(self):
        self.looking = False

    def hurry(self, fps):
        pass

    def call(self, cmd):
        assert cmd == {"op": "screenshot"}
        self.reads += 1
        self.on_frame()
        return SCREENS.get(self.page, {"error": "No image"})

    def push(self, cmd):
        assert self.looking
        spot = cmd["x"], cmd["y"]
        if cmd["action"] == "button-down":
            self.presses.append(spot)
            if spot == boosts.LUCK:
                self.on_press()
        if cmd["action"] == "button-up":
            self.clicks.append(spot)
            if spot == (1170, 51):
                self.page = "battle"
            elif (self.page, spot) == ("battle", (50, 441)):
                self.page = self.start_tab
            elif (self.page, spot) == ("home", (180, 514)):
                self.page = "gear"
            elif (self.page, spot) == ("gear", (480, 181)):
                self.page = "luck"
            elif (self.page, spot) == ("luck", (933, 590)):
                self.page = self.prompt
            elif (self.page, spot) == ("confirm", (933, 590)):
                self.page = "luck"
            else:
                raise AssertionError((self.page, spot))
        sent = Future()
        sent.set_result({"ok": True})
        return sent


class TimerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "boosts.json"
        self.now, self.client = 5000, Client()
        self.turn = threading.Lock()
        self.timers = boosts.Timers(self.path, self.clock)
        self.keeper = raids.Keeper(lambda: [(self.client, self.client.status)], self.turn,
                                   raids.Choices(self.path.with_name("raids.json")), self.clock, self.sleep,
                                   boosts=self.timers)

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def run_due(self):
        self.timers.visit(self.client, self.sleep, lambda: False)

    def test_off_by_default_then_repeats_even_without_a_raid(self):
        self.assertIsNone(self.timers.summary("Tester"))
        self.keeper.tick()
        self.sleep(raids.JOINED)
        self.keeper.tick()
        self.assertEqual(self.client.clicks, [])
        self.timers.set("TESTER", 14)
        self.keeper.tick()
        self.assertEqual(self.client.clicks, [(50, 441), (180, 514), (480, 181), (933, 590), (933, 590), (1170, 51)])
        self.assertFalse(self.client.looking)
        last = self.timers.summary("tester")["last"]
        self.now = last + 14 * 60 - 1
        self.keeper.tick()
        self.assertEqual(self.client.presses.count(boosts.LUCK), 2)
        self.now = last + 14 * 60
        self.keeper.tick()
        self.assertEqual(self.client.presses.count(boosts.LUCK), 4)
        self.timers.set("Tester", None)
        self.sleep(3600)
        self.keeper.tick()
        self.assertEqual(self.client.presses.count(boosts.LUCK), 4)

    def test_remembered_treasury_and_a_restart_during_purchase(self):
        self.client.start_tab = "luck"
        self.timers.set("Tester", 14)
        def at_press():
            restarted = boosts.Timers(self.path, self.clock)
            self.assertFalse(restarted.due("tester"))
            self.assertGreaterEqual(restarted.summary("Tester")["next_s"], 840)
        self.client.on_press = at_press
        self.run_due()
        self.assertEqual(self.client.clicks, [(50, 441), (933, 590), (933, 590), (1170, 51)])
        last = self.timers.summary("Tester")["last"]
        self.timers.set("tester", 20)
        self.assertEqual(self.timers.summary("tester")["last"], last)
        self.now = last + 19 * 60
        self.assertFalse(self.timers.due("tester"))
        self.now += 60
        self.assertTrue(self.timers.due("tester"))
        self.assertFalse(self.timers.due("Other"))

    def test_no_catch_up_burst_after_a_disconnect(self):
        self.timers.set("Tester", 14)
        self.run_due()
        self.sleep(24 * 3600)
        for _ in range(3):
            self.run_due()
        self.assertEqual(self.client.presses.count(boosts.LUCK), 4)

    def test_never_confirms_someone_elses_prompt_or_double_clicks_the_price(self):
        self.client.page = "confirm"
        self.timers.set("Tester", 14)
        self.run_due()
        self.assertNotIn(boosts.LUCK, self.client.presses)
        self.sleep(boosts.RETRY)
        self.client.page = self.client.prompt = "luck"
        self.run_due()
        self.assertEqual(self.client.presses.count(boosts.LUCK), 1)
        self.sleep(boosts.RETRY)
        self.assertFalse(self.timers.due("Tester"))

    def test_an_unknown_screen_is_retried_without_spending(self):
        self.timers.set("Tester", 14)
        self.client.page = "unknown"
        self.run_due()
        self.assertEqual(self.client.clicks, [])
        self.assertFalse(self.client.looking)
        self.assertEqual(self.timers.summary("Tester")["last"], 0)
        self.assertFalse(self.timers.due("Tester"))
        self.sleep(boosts.RETRY)
        self.assertTrue(self.timers.due("Tester"))

    def test_recheck_before_press_and_cancel_on_takeover_or_disable(self):
        for action in ("changed", "takeover", "disabled"):
            self.client = Client()
            self.client.page = "luck"
            self.timers.set("Tester", None)
            self.timers.set("Tester", 14)
            def interrupt():
                if self.client.reads == 2:
                    if action == "changed":
                        self.client.page = "gear"
                    elif action == "takeover":
                        self.client.looking = False
                    else:
                        self.timers.set("Tester", None)
            self.client.on_frame = interrupt
            self.run_due()
            self.assertNotIn(boosts.LUCK, self.client.presses)
            self.assertFalse(self.client.looking)
            self.assertFalse((self.timers.summary("Tester") or {}).get("last"))

    def test_save_failure_prevents_the_tap(self):
        self.timers.set("Tester", 14)
        self.client.page = "luck"
        with patch.object(self.timers.choices, "set", side_effect=OSError):
            self.run_due()
        self.assertNotIn(boosts.LUCK, self.client.presses)
        self.assertEqual(self.timers.summary("Tester")["reason"], "save")

    def test_only_an_idle_account_in_the_right_place_with_the_turn(self):
        self.timers.set("Tester", 14)
        for update in (dict(place_id=1), dict(state="disconnected"), dict(rejoin={"phase": "trying"}),
                       dict(mode="cpu-render", fps=60)):
            self.client.status = dict(IDLE, **update)
            self.keeper.tick()
            self.sleep(300)
            self.keeper.tick()
        self.client.status = dict(IDLE)
        self.keeper.tick()
        self.sleep(raids.LEFT_ALONE - 1)
        self.keeper.tick()
        self.sleep(1)
        with self.turn:
            self.keeper.tick()
        self.assertEqual(self.client.clicks, [])
        self.keeper.tick()
        self.assertEqual(self.client.presses.count(boosts.LUCK), 2)

    def test_api_saves_per_account_and_validates_the_interval(self):
        fleet = server.Fleet([])
        fleet.boosts = self.timers
        fleet.workers = {ID: self.client}
        request = dict(op="luck", id=ID)
        for bad in (True, 0, 1441, -5, 1.2, None, "14", []):
            with self.assertRaises(ValueError):
                fleet.handle(dict(request, minutes=bad))
        with self.assertRaises(ValueError):
            fleet.handle(dict(request, minutes=14, ids=[ID]))
        self.client.status["place_id"] = 1
        self.assertIn("error", fleet.handle(dict(request, minutes=14)))
        self.client.status = dict(IDLE)
        self.client.demo = True
        self.assertIn("error", fleet.handle(dict(request, minutes=14)))
        self.client.demo = False
        self.assertEqual(fleet.handle(dict(request, minutes=14))["luck"]["minutes"], 14)
        self.assertEqual(fleet.described(self.client, IDLE)["luck"]["next_s"], 0)
        self.assertIsNone(fleet.handle(request)["luck"])
        self.assertIsNone(boosts.Timers(self.path).summary("Tester"))


if __name__ == "__main__":
    unittest.main()
