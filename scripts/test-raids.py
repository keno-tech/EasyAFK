"""Getting an account into its raid, against a pretend game that shows real pictures. No Docker or account."""
from concurrent.futures import Future
from dataclasses import replace
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import budget
import pixels
import raids
import raidscreen
import server

SCREENS = {path.stem: path.read_bytes() for path in (ROOT / "scripts" / "screens").glob("*.png")}
A = "a" * 64
IDLE = {"state": "in_game", "mode": "minimal", "fps": 1, "place_id": raids.PLACE}
ABYSS = {"boss": "siege-golem", "difficulty": "abyss"}
NORMAL = {"boss": "arsenal-horror", "difficulty": "normal"}
OWL = {"boss": "owl-empress", "difficulty": "abyss"}
# Where the game writes: buttons, tabs, the difficulty, titles
TEXTS = ((406, 110, 540, 128), (506, 110, 620, 128), (646, 110, 780, 128), (476, 160, 616, 180), (646, 160, 788, 180),
         (110, 88, 240, 106), (268, 88, 398, 106), (426, 88, 556, 106), (672, 124, 900, 148), (110, 545, 370, 568),
         (565, 606, 720, 630), (400, 437, 612, 452), (560, 480, 740, 512), (590, 66, 655, 80))
SHOWN = {"arsenal-horror": "arsenal", "siege-golem": "siege", "owl-empress": "owl"}


def screen(name):
    return raidscreen.read(pixels.decode(SCREENS[name]))


# A menu that was open already may hide a raid, so it is closed and opened again.
REOPENED = (screen("siege-normal-covered").close, raids.PLAY, raids.VIEW_BOSSES)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Game:
    """The game's menu, as far as it was seen. A click that hits nothing known is an error."""
    LEVELS = ["normal", "nightmare", "abyss"]

    def __init__(self, clock, page="infinite", boss="siege-golem", level="abyss", auto=True):
        self.clock, self.page, self.boss, self.level, self.auto = clock, page, boss, level, auto
        self.clicks, self.raid, self.armed, self.refuse, self.listed = [], None, -9, False, False
        self.other = "infinite"  # What goes on behind a menu

    def picture(self):
        if self.page != "bosses":
            return SCREENS[self.page]
        if self.listed:
            assert (self.boss, self.level) == ("siege-golem", "normal"), "There is no picture of this"
            return SCREENS["siege-normal-covered"]
        assert self.auto or (self.boss, self.level) == ("owl-empress", "abyss"), "There is no picture of this"
        return SCREENS[f"{SHOWN[self.boss]}-{self.level}"]

    def click(self, x, y):
        self.clicks.append((x, y))
        near = lambda spot: abs(x - spot[0]) < 20 and abs(y - spot[1]) < 12
        if self.page == "infinite" and near(raids.PLAY):
            self.page = "play"
        elif self.page == "play" and near(raids.VIEW_BOSSES):
            self.page = "bosses"
        elif self.page == "welcome" and near(raids.COLLECT):
            self.page = "infinite"
        elif self.page == "bosses":
            self.bosses(near)
        elif self.page == "raid" and near(raids.LEAVE):
            if self.clock() - self.armed < 2:
                self.page, self.raid = "infinite", None
            self.armed = self.clock()
        elif self.page == "play" and near((1170, 51)):
            self.page = "raid" if self.raid else self.other
        elif self.page in ("story", "boss-rush", "dummy") and near(raids.PLAY):
            self.page = "play"
        else:
            raise AssertionError(f"A click on nothing known: {self.page} {x} {y}")

    def bosses(self, near):
        if near(raids.LIST_CLOSE) and self.listed or near(raids.CHAT):
            self.listed = self.listed == "stuck" and "stuck"
            return
        assert not self.listed or not near(raids.HARDER), "The list takes this click"
        level = self.LEVELS.index(self.level)
        for at, boss in enumerate(SHOWN):
            if near((raidscreen.TABS[at], raidscreen.TAB_Y)):
                self.boss = boss
                return
        if near(raids.EASIER):
            self.level = self.LEVELS[max(0, level - 1)]
        elif near(raids.HARDER):
            self.level = self.LEVELS[min(2, level + 1)]
        elif near(raids.AUTO):
            self.auto = not self.auto
        elif near((1180, 45)):
            self.page = "raid" if self.raid else self.other
        elif near(raids.START):
            if not self.refuse:
                self.page, self.raid = "raid", (self.boss, self.level, self.auto)
        else:
            raise AssertionError("A click on nothing known in the raid menu")


class Lane:
    def __init__(self, client):
        self.client = client

    def push(self, cmd):
        self.client.mouse(cmd)
        done = Future()
        done.set_result({"ok": True})
        return done


class Client(server.Worker):
    def __init__(self, game, name="Tester", **status):
        super().__init__(A, name, False)
        self.game, self.last, self.modes = game, dict(IDLE, **status), []
        self.lane, self.down, self.during = Lane(self), None, lambda: None
        self.start_parking = lambda: self.modes.append("park")

    def recent(self, age):
        return self.shown(self.last)

    def mouse(self, cmd):
        assert self.last["mode"] == "cpu-render", "A click while the game is not drawn"
        if cmd["action"] == "button-down":
            self.down = cmd["x"], cmd["y"]
        if cmd["action"] == "button-up":
            assert self.down == (cmd["x"], cmd["y"])
            self.down = None
            self.game.click(cmd["x"], cmd["y"])

    def call(self, cmd):
        if cmd["op"] == "screenshot":
            self.during()
            return self.game.picture()
        self.modes.append((cmd["mode"], cmd["fps"]))
        return {"ok": True}


class ScreenTests(unittest.TestCase):
    def test_owl_empress_with_new_badge(self):
        menu = screen("owl-abyss")
        self.assertEqual((menu.page, menu.tab, menu.boss, menu.difficulty), ("bosses", 2, "owl-empress", "abyss"))
        self.assertTrue(menu.drawn and menu.auto and menu.ready)
        free = raids.Seen(free=True)
        self.assertEqual(raids.step(screen("siege-abyss"), OWL, False, free), ("click", (491, 98)))
        self.assertEqual(raids.step(menu, OWL, False, free), ("start", raids.START))
        self.assertEqual(raids.step(menu, ABYSS, False, free), ("click", (333, 98)))
        self.assertEqual(raids.step(menu, dict(OWL, difficulty="normal"), False, free), ("click", raids.EASIER))

    def test_new_badge_on_an_unselected_tab(self):
        owl = pixels.decode(SCREENS["owl-abyss"])
        for name, tab in (("arsenal-normal", 0), ("siege-normal", 1)):
            picture = pixels.decode(SCREENS[name])
            for y in range(68, 87):
                picture.rows[y] = picture.rows[y][:530 * 4] + owl.rows[y][530 * 4:575 * 4] + picture.rows[y][575 * 4:]
            menu = raidscreen.read(picture)
            self.assertEqual((menu.tab, menu.boss), (tab, raidscreen.BOSSES[tab]))
            self.assertEqual(raids.step(menu, OWL, False, raids.Seen(free=True)), ("click", (491, 98)))

    def test_third_tab_needs_a_matching_portrait(self):
        menu = screen("twin-abyss")
        self.assertEqual((menu.page, menu.tab, menu.drawn, menu.boss), ("bosses", 2, True, ""))
        seen = raids.Seen(free=True, blanks=raids.UNDRAWN, tabs=(0, 1, 2))
        for drawn in (True, False):
            self.assertEqual(raids.step(replace(menu, drawn=drawn), OWL, False, seen), ("fail", "boss"))

    def test_dashboard_offers_the_supported_bosses_in_tab_order(self):
        html = (ROOT / "dashboard/index.html").read_text(encoding="utf-8")
        picker = html.split('id="raid-boss">', 1)[1].split("</select>", 1)[0]
        options = dict(re.findall(r'<option value="([^"]+)">([^<]+)</option>', picker))
        self.assertEqual(tuple(options), tuple(SHOWN))
        self.assertEqual(tuple(options), raidscreen.BOSSES)
        self.assertEqual(options["owl-empress"], "Owl Empress")

    def test_every_boss_and_difficulty_is_read(self):
        for boss, short in SHOWN.items():
            for level in Game.LEVELS:
                if f"{short}-{level}" in SCREENS:
                    seen = screen(f"{short}-{level}")
                    self.assertEqual((seen.page, seen.boss, seen.difficulty, seen.auto, seen.ready),
                                     ("bosses", boss, level, True, True))
        self.assertIs(screen("twin-abyss-manual").auto, False)

    def test_modes_and_windows(self):
        self.assertEqual((screen("raid").page, screen("raid").can_leave), ("raid", True))
        for name in ("raid-covered", "raid-warning"):  # By a request to trade, or by a red warning in the raid
            self.assertEqual(screen(name).page, "raid", name)
        for name in ("infinite", "story", "boss-rush", "dummy"):
            self.assertEqual(screen(name).page, "battle", name)
        self.assertEqual(screen("play").page, "play")
        self.assertEqual(screen("result").page, "")
        covered = screen("siege-normal-covered")
        self.assertEqual((covered.page, covered.boss, covered.difficulty, covered.ready, covered.listed, covered.chatting),
                         ("bosses", "siege-golem", "normal", True, True, True))
        self.assertEqual([name for name in SCREENS if screen(name).listed], ["siege-normal-covered"])

    def test_the_reward_for_being_away_is_collected(self):
        seen = screen("welcome")
        self.assertEqual((seen.page, seen.close, seen.reward), ("", (980, 151), True))
        self.assertEqual([name for name in SCREENS if screen(name).reward], ["welcome"])
        self.assertEqual(raids.step(seen, ABYSS, False), ("click", raids.COLLECT))
        self.assertEqual(raids.step(replace(seen, reward=False), ABYSS, False), ("close", (980, 151)))

    def test_a_damaged_picture_is_an_error(self):
        good = SCREENS["raid"]
        for bad in (b"", b"\xff\xd8\xff", good[:200], good[:len(good) // 2], good.replace(b"IDAT", b"IDAX")):
            with self.assertRaises(ValueError):
                pixels.decode(bad)

    def test_rows_that_build_on_the_row_above(self):
        above, row = bytes(range(256)), bytes(range(255, -1, -1))
        self.assertEqual(pixels.add(row, above), bytes((a + b) % 256 for a, b in zip(row, above)))

    def test_the_language_of_the_game_does_not_matter(self):
        """Every text is replaced by other marks of the same colours, as in a language this never saw."""
        for name in SCREENS:
            picture = pixels.decode(SCREENS[name])
            for left, top, right, bottom in TEXTS:
                for y in range(top, bottom):
                    row = bytearray(picture.rows[y])
                    dots = [row[x * 4:x * 4 + 4] for x in range(left, right)]
                    row[left * 4:right * 4] = b"".join(dots[at * 37 % len(dots)] for at in range(len(dots)))
                    picture.rows[y] = bytes(row)
            seen, usual = raidscreen.read(picture), screen(name)
            self.assertEqual(replace(seen, listed=False), replace(usual, listed=False), name)

    def test_another_computer_may_draw_the_colours_a_little_differently(self):
        for change in (lambda value: value * .95, lambda value: value * 1.05, lambda value: value - 6, lambda value: value + 6):
            table = bytes(max(0, min(255, round(change(value)))) for value in range(256))
            for name in SCREENS:
                picture = pixels.decode(SCREENS[name])
                picture.rows = [row.translate(table) for row in picture.rows]
                seen, usual = raidscreen.read(picture), screen(name)
                self.assertEqual(replace(seen, close=None), replace(usual, close=None), name)
                self.assertEqual(seen.close is None, usual.close is None, name)

    def test_the_button_for_robux_is_known_and_never_clicked(self):
        self.assertCountEqual([name for name in SCREENS if screen(name).revive], ["fallen", "fallen-over-menu"])
        for name in ("fallen", "fallen-over-menu"):
            for leave in (False, True):
                for seen in (raids.Seen(), raids.Seen(blanks=9, free=True)):
                    self.assertEqual(raids.step(screen(name), ABYSS, leave, seen), ("wait", None))
        spots = {name: value for name, value in vars(raids).items() if name.isupper() and isinstance(value, tuple)
                 and len(value) == 2 and all(isinstance(part, int) for part in value)}
        self.assertIn("VIEW_BOSSES", spots)
        # Only this one is so close that the picture is looked at again right before the click.
        self.assertEqual([name for name, spot in spots.items() if raidscreen.near_revive(spot)], ["VIEW_BOSSES"])

    def test_a_green_button_without_the_present_is_not_clicked(self):
        picture = pixels.decode(SCREENS["welcome"])
        left, top, right, bottom = raidscreen.looks.PRESENT_AREA[:4]
        green = picture.rows[468][600 * 4:601 * 4]
        for y in range(top, bottom):
            row = picture.rows[y]
            picture.rows[y] = row[:left * 4] + green * (right - left) + row[right * 4:]
        self.assertFalse(raidscreen.read(picture).reward)

    def test_a_menu_without_the_boss_is_given_up(self):
        menu = raidscreen.Screen("bosses", tab=1, boss="siege-golem", drawn=True, difficulty="normal", auto=True, ready=True)
        free = raids.Seen(free=True)
        tab = lambda at: ("click", (raidscreen.TABS[at], raidscreen.TAB_Y))
        self.assertEqual(raids.step(menu, NORMAL, False, free), tab(0))
        moved = replace(menu, tab=0, boss="owl-empress")
        self.assertEqual(raids.step(moved, NORMAL, False, replace(free, tabs=(1,))), tab(2))
        new = replace(menu, tab=2, boss="")
        self.assertEqual(raids.step(new, NORMAL, False, replace(free, tabs=(1, 0))), ("fail", "boss"))

    def test_a_boss_whose_artwork_does_not_load_is_taken_from_its_usual_place(self):
        menu = raidscreen.Screen("bosses", tab=1, difficulty="abyss", auto=True, ready=True)
        self.assertEqual(raids.step(menu, ABYSS, False, raids.Seen(free=True)), ("wait", None))
        late = raids.Seen(free=True, blanks=raids.UNDRAWN)
        self.assertEqual(raids.step(menu, ABYSS, False, late), ("start", raids.START))
        self.assertEqual(raids.step(menu, NORMAL, False, late), ("click", (raidscreen.TABS[0], raidscreen.TAB_Y)))


class RaidTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(budget, "restore", lambda *_: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "deeper" / "raids.json"
        self.clock = Clock()

    def make(self, page="infinite", choice=None, status=None, **game):
        self.game = Game(self.clock, page, **game)
        self.client = Client(self.game, **(status or {}))
        self.rejoin, self.turn = None, threading.Lock()
        self.keeper = raids.Keeper(self.clients, self.turn, raids.Choices(self.path), self.clock, self.clock.sleep)
        if choice:
            self.keeper.choices.set("Tester", choice)

    def clients(self):
        client = self.client.recent(0)
        return [(self.client, dict(client, rejoin=self.rejoin) if self.rejoin else client)]

    def wait(self, seconds):
        end = self.clock() + seconds
        while self.clock() < end:
            self.keeper.tick()
            self.clock.now += raids.EVERY

    def shown(self):
        return self.keeper.summary(self.client)

    def test_from_infinite_into_the_chosen_raid(self):
        for page in ("infinite", "welcome"):
            for choice in (ABYSS, NORMAL, OWL, {"boss": "siege-golem", "difficulty": "nightmare"}):
                with self.subTest(page=page, **choice):
                    self.make(page, choice, boss="siege-golem", level="abyss")
                    self.wait(90)
                    self.assertEqual(self.game.raid, (*choice.values(), True))
                    self.assertEqual(self.shown()["phase"], "in")
                    self.assertEqual(self.client.last["mode"], "minimal")
                    self.assertEqual(self.client.modes[-1], "park")

    def test_from_other_modes_into_the_chosen_raid(self):
        for page in ("story", "boss-rush", "dummy"):
            with self.subTest(page=page):
                self.make(page, ABYSS)
                self.wait(90)
                self.assertEqual((self.game.raid, self.shown()["phase"]), (("siege-golem", "abyss", True), "in"))

    def test_a_menu_in_front_of_the_raid_is_only_closed(self):
        for page in ("play", "bosses"):
            with self.subTest(page=page):
                self.make(page, ABYSS)
                self.game.raid = ("siege-golem", "abyss", True)
                self.wait(90)
                self.assertEqual((len(self.game.clicks), self.game.page, self.shown()["phase"]), (1, "raid", "in"))

    def test_a_popup_that_costs_robux_stops_a_click_that_was_already_decided(self):
        self.make("story", ABYSS)
        shots = []  # The menu is there, but gone in the picture right before the click.
        self.client.during = lambda: (shots.append(self.game.page),
                                      shots.count("play") == 2 and setattr(self.game, "page", "fallen"))
        self.wait(20)
        self.assertEqual((self.game.page, self.game.clicks), ("fallen", [raids.PLAY]))

    def test_auto_raid_is_switched_on(self):
        self.make(choice=OWL, boss="owl-empress", auto=False)
        # The new capture has Auto Raid on. Use the off button from the previous menu until clicked.
        manual = pixels.decode(SCREENS["twin-abyss-manual"])
        decode = pixels.decode

        def picture(data):
            frame = decode(data)
            if data == SCREENS["owl-abyss"] and not self.game.auto:
                frame.rows[598:640] = manual.rows[598:640]
            return frame

        with patch.object(pixels, "decode", picture):
            self.wait(90)
        self.assertIn(raids.AUTO, self.game.clicks)
        self.assertEqual(self.game.raid, ("owl-empress", "abyss", True))

    def test_an_open_player_list_is_closed_first(self):
        self.make("bosses", ABYSS, level="normal")
        self.game.listed = True
        self.wait(90)
        self.assertEqual(self.game.clicks, [raids.LIST_CLOSE, raids.CHAT, screen("siege-normal").close, *REOPENED[1:],
                                            raids.HARDER, raids.HARDER, raids.START])
        self.assertIn(("cpu-render", raids.WINDOW_FPS), self.client.modes)
        self.assertEqual(self.game.raid, ("siege-golem", "abyss", True))

    def test_a_stuck_player_list_means_an_easier_raid_until_the_next_join(self):
        self.make("bosses", ABYSS, level="normal")
        self.game.listed = "stuck"
        self.wait(1500)
        self.assertEqual(self.game.clicks, [raids.LIST_CLOSE, raids.CHAT] * 2 + [*REOPENED, raids.START])
        self.assertEqual(self.game.raid, ("siege-golem", "normal", True))
        self.assertEqual((self.shown()["phase"], self.shown()["reason"]), ("in", "list"))
        self.client.last["state"] = "disconnected"
        self.wait(10)
        self.client.last["state"], self.game.page, self.game.listed = "in_game", "infinite", False
        self.wait(90)
        self.assertEqual((self.game.raid, self.shown()["reason"]), (("siege-golem", "abyss", True), ""))

    def test_the_windows_of_roblox_are_closed_after_every_join(self):
        self.make("bosses", level="normal")  # No raid was chosen.
        self.game.listed = True
        self.wait(1000)
        self.assertEqual((self.game.clicks, self.game.page), ([raids.LIST_CLOSE, raids.CHAT], "bosses"))
        self.assertEqual(self.client.modes.count(("cpu-render", 4)), 2)
        self.client.last.update(mode="cpu-render", fps=60)
        self.wait(30)
        self.client.last.update(mode="minimal", fps=1)
        self.wait(1000)
        self.assertEqual(self.client.modes.count(("cpu-render", 4)), 2)

    def test_the_log_says_whether_the_windows_closed(self):
        for listed, line in ((True, "Tester: windows closed after 1 tries"),
                             ("stuck", "Tester: player list and chat still open after 2 tries")):
            with self.subTest(listed=listed), patch("builtins.print") as log:
                self.make("bosses", level="normal")
                self.game.listed = listed
                self.wait(1000)
                self.assertEqual([call.args[0] for call in log.call_args_list], [line])

    def test_an_account_in_its_raid_is_only_looked_at(self):
        self.make("raid", ABYSS)
        self.wait(1000)
        self.assertEqual(self.game.clicks, [])
        self.assertEqual(self.client.modes.count(("cpu-render", 4)), 2)
        self.assertNotIn(("cpu-render", 10), self.client.modes)

    def test_a_result_that_covers_the_banner_is_waited_out(self):
        self.make("result", ABYSS)
        pictures = iter(["result"] * 3)
        self.client.during = lambda: setattr(self.game, "page", next(pictures, "raid"))
        self.wait(90)
        self.assertEqual((self.game.clicks, self.shown()["phase"]), ([], "in"))

    def test_a_new_choice_leaves_the_raid_that_is_going_on(self):
        self.make("raid")
        self.keeper.choose(self.client, NORMAL)
        self.wait(60)
        self.assertEqual(self.game.raid, ("arsenal-horror", "normal", True))
        self.assertEqual(self.game.clicks[:2], [raids.LEAVE] * 2)
        clicks = len(self.game.clicks)
        self.keeper.choose(self.client, dict(NORMAL))  # The same again changes nothing.
        self.wait(1500)
        self.assertEqual(len(self.game.clicks), clicks)

    def test_it_comes_back_after_a_disconnect(self):
        self.make("raid", ABYSS)
        self.wait(60)
        self.client.last["state"] = "disconnected"
        self.wait(30)
        self.assertEqual(self.shown()["phase"], "waiting")
        self.client.last["state"], self.game.page, self.game.raid = "in_game", "welcome", None
        self.rejoin = {"phase": "trying"}
        self.wait(60)
        self.assertEqual(self.game.clicks, [])
        self.rejoin = None
        self.wait(90)
        self.assertEqual(self.game.raid, ("siege-golem", "abyss", True))

    def test_somebody_who_uses_it_is_not_disturbed(self):
        self.make("infinite", ABYSS, dict(mode="cpu-render", fps=60))
        self.wait(1000)
        self.assertEqual((self.game.clicks, self.client.modes), ([], []))
        self.client.last.update(mode="minimal", fps=1)
        self.wait(raids.LEFT_ALONE - 10)
        self.assertEqual(self.game.clicks, [])
        self.wait(60)
        self.assertEqual(self.shown()["phase"], "in")

    def test_it_stops_at_once_when_somebody_takes_over(self):
        self.make("infinite", ABYSS)
        manual = {"op": "set_tuning", "mode": "cpu-render", "fps": 60}

        def take():
            if self.game.page == "bosses":
                self.client.tune(dict(manual))
        self.client.during = take
        self.wait(90)
        self.assertEqual((self.game.page, self.game.clicks), ("bosses", [raids.PLAY, raids.VIEW_BOSSES]))
        self.assertEqual((self.client.last["fps"], self.shown()["phase"]), (60, "waiting"))

    def test_a_preview_stays_on(self):
        self.make("infinite", ABYSS, dict(mode="cpu-render", fps=5))
        self.wait(90)
        self.assertEqual(self.game.raid, ("siege-golem", "abyss", True))
        self.assertEqual((self.client.last["mode"], self.client.last["fps"]), ("cpu-render", 5))

    def test_a_refused_raid_is_tried_again_later_and_less_often(self):
        self.make("infinite", ABYSS)
        self.game.refuse = True
        self.wait(100)
        self.assertEqual((self.shown()["phase"], self.shown()["reason"]), ("failed", "refused"))
        self.assertEqual(self.game.page, "infinite")  # The menu is closed again.
        self.wait(3600)
        self.assertLess(self.game.clicks.count(raids.START), 40)
        self.game.refuse = False
        self.wait(1000)
        self.assertEqual(self.shown()["phase"], "in")

    def test_a_raid_that_is_lost_again_and_again_is_not_hammered(self):
        self.make("infinite", ABYSS)
        for _ in range(raids.FALLS + 1):
            self.game.page, self.game.raid = "infinite", None
            while not self.game.raid:
                self.wait(raids.EVERY)
        self.assertEqual((self.shown()["phase"], self.shown()["reason"]), ("failed", "falls"))
        starts = self.game.clicks.count(raids.START)
        self.game.page = "infinite"
        self.wait(raids.FALLEN - 300)
        self.assertEqual(self.game.clicks.count(raids.START), starts)

    def test_unknown_pictures_are_never_clicked(self):
        self.make("infinite", ABYSS)
        blank = Client.call
        with patch.object(Client, "call", lambda self, cmd: {"error": "No picture"} if cmd["op"] == "screenshot"
                          else blank(self, cmd)):
            self.wait(90)
        self.assertEqual((self.game.clicks, self.shown()["reason"]), ([], "unknown"))

    def test_an_account_with_a_raid_goes_before_the_others(self):
        self.make("infinite", ABYSS)
        others = [Client(Game(self.clock), f"Other{at}") for at in range(3)]
        for at, other in enumerate(others):
            other.id = str(at) * 64
        self.keeper.clients = lambda: [(other, other.recent(0)) for other in others] + self.clients()
        while not self.client.modes:
            self.wait(raids.EVERY)
        self.assertEqual([other.modes for other in others], [[], [], []])
        self.wait(200)
        self.assertTrue(all(other.modes for other in others))

    def test_only_one_client_draws_at_a_time(self):
        self.make("infinite", ABYSS)
        with self.turn:
            self.wait(90)
        self.assertEqual(self.client.modes, [])

    def test_only_this_game_and_no_raid_without_a_choice(self):
        self.make("infinite", ABYSS, dict(place_id=1))
        self.wait(200)
        self.assertEqual(self.client.modes, [])
        self.make("infinite")
        self.client.name = "Other"
        self.wait(200)
        self.assertEqual((self.game.clicks, self.shown()), ([], None))

    def test_closing_the_dashboard_stops_the_clicks(self):
        self.make("infinite", ABYSS)
        self.client.during = self.keeper.stop.set
        self.wait(60)
        self.assertEqual((self.game.clicks, self.client.last["mode"]), ([], "minimal"))

    def test_choices_are_saved_and_damage_is_survived(self):
        choices = raids.Choices(self.path)
        choices.set("Tester", ABYSS)
        self.assertEqual(raids.Choices(self.path).get("TESTER"), ABYSS)
        choices.set("Tester", OWL)
        self.assertEqual(raids.Choices(self.path).get("tester"), OWL)
        choices.set("tester", None)
        self.assertEqual(json.loads(self.path.read_text()), {})
        for text in ("{", "[]", '{"a": 1, "b": {"boss": [], "difficulty": "abyss"}}'):
            self.path.write_text(text)
            self.assertEqual(raids.Choices(self.path).all, {})

    def test_retired_choice_is_inactive_and_preserved_when_another_account_saves(self):
        retired = {"boss": "twin-devils", "difficulty": "abyss"}
        self.path.parent.mkdir()
        self.path.write_text(json.dumps({"old": retired}))
        choices = raids.Choices(self.path)
        self.assertIsNone(choices.get("Old"))
        self.assertFalse(raids.valid(retired))
        choices.set("Tester", OWL)
        self.assertEqual(json.loads(self.path.read_text()), {"old": retired, "tester": OWL})

    def test_requests(self):
        with patch.object(raids, "STORE", self.path):
            fleet = server.Fleet([])
        fleet.raids.choices = raids.Choices(self.path)
        self.make()
        fleet.workers = {A: self.client}
        self.assertEqual(fleet.handle({"op": "raid", "id": A, **ABYSS}), {"ok": True})
        shown = fleet.described(self.client, {"id": A})["raid"]
        self.assertEqual({key: shown[key] for key in (*ABYSS, "phase")}, dict(ABYSS, phase="waiting"))
        self.assertEqual(fleet.handle({"op": "raid", "id": A, **OWL}), {"ok": True})
        self.assertEqual(fleet.described(self.client, {"id": A})["raid"]["boss"], "owl-empress")
        for bad in ({"boss": "x", "difficulty": "abyss"}, {"boss": [], "difficulty": "abyss"}, {"boss": "siege-golem"},
                    dict(ABYSS, extra=1)):
            with self.assertRaises((ValueError, TypeError)):
                fleet.handle({"op": "raid", "id": A, **bad})
        self.assertEqual(fleet.handle({"op": "raid", "id": A}), {"ok": True})
        self.assertNotIn("raid", fleet.described(self.client, {"id": A}))
        self.assertIn("error", fleet.handle({"op": "raid", "id": "b" * 64, **ABYSS}))
        self.client.name = "Client 01"
        self.assertIn("error", fleet.handle({"op": "raid", "id": A, **ABYSS}))


if __name__ == "__main__":
    unittest.main()
