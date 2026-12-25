"""One picture of an idle client, without Docker or an account."""
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import budget
import server

A, B = "a" * 64, "b" * 64
IDLE = {"state": "in_game", "mode": "minimal", "fps": 1}
MANUAL = {"op": "set_tuning", "mode": "cpu-render", "fps": 60}
PICTURE = server.Frame(b"\xff\xd8\xffpicture")


class Client(server.Worker):
    """Remembers what it was asked. during() runs while its picture is taken."""
    def __init__(self, cid=A, status=IDLE, demo=False):
        super().__init__(cid, cid[0], demo)
        self.last, self.asked, self.during, self.fail = dict(status), [], lambda: None, []
        self.start_parking = lambda: self.asked.append("park")

    def recent(self, age):
        return self.shown(self.last)

    def call(self, cmd):
        self.asked.append(cmd.get("mode", cmd["op"]))
        if self.fail and self.fail[0] == self.asked[-1]:
            return {"error": self.fail.pop(0)}
        if cmd["op"] == "frame":
            self.during()
            return PICTURE
        return {"ok": True}


class LookTests(unittest.TestCase):
    def setUp(self):
        for target, name, value in ((server, "LOOK_WAITS", (0, 0, 0)), (budget, "restore", lambda *_: True)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fleet = server.Fleet([])
        self.client = Client()
        self.fleet.workers = {A: self.client, B: Client(B)}

    def look(self, cid=A):
        return self.fleet.handle({"op": "look", "id": cid})

    def test_an_idle_client_draws_once_and_is_parked_again(self):
        self.assertEqual(self.look(), PICTURE)
        self.assertEqual(self.client.asked, ["cpu-render", "frame", "minimal", "park"])
        self.assertFalse(self.client.looking)
        self.assertFalse(self.client.background)

    def test_it_still_counts_as_idle_meanwhile(self):
        seen = []
        self.client.during = lambda: seen.append(self.client.recent(0))
        self.look()
        self.assertEqual([(c["mode"], c["fps"], c["background"]) for c in seen], [("minimal", 1, False)])

    def test_a_client_picked_up_meanwhile_is_left_alone(self):
        self.client.during = lambda: self.client.tune(dict(MANUAL))
        self.look()
        self.assertEqual(self.client.asked, ["cpu-render", "frame", "cpu-render"])
        self.assertEqual(self.client.shown(self.client.last)["fps"], 60)

    def test_a_client_that_is_shutting_down_is_not_slowed(self):
        with patch.object(server, "force_stop"), patch.object(server.threading, "Timer"):
            self.client.during = lambda: self.fleet.handle({"op": "shutdown", "id": A})
            self.look()
        self.assertEqual(self.client.asked, ["cpu-render", "frame", "shutdown"])

    def test_it_goes_back_to_idle_after_a_failure(self):
        for fail, asked in ((["cpu-render"], ["cpu-render", "minimal", "park"]),
                            (["frame"] * 3, ["cpu-render", "frame", "frame", "frame", "minimal", "park"]),
                            (["minimal"], ["cpu-render", "frame", "minimal", "minimal", "park"])):
            client = self.fleet.workers[A] = Client()
            client.fail = list(fail)
            result = self.look()
            self.assertEqual(isinstance(result, dict), fail != ["minimal"], fail)
            self.assertEqual(client.asked, asked)

    def test_a_slow_client_is_asked_again(self):
        self.client.fail = ["frame"]
        self.assertEqual(self.look(), PICTURE)
        self.assertEqual(self.client.asked, ["cpu-render", "frame", "frame", "minimal", "park"])

    def test_only_idle_clients_in_a_game_are_disturbed(self):
        for status, demo in ((dict(IDLE, mode="cpu-render"), False), (dict(IDLE, state="joining"), False),
                             (dict(IDLE, state="connection_lost"), False), ({}, False), (IDLE, True)):
            client = self.fleet.workers[A] = Client(status=status, demo=demo)
            self.assertIn("error", self.look())
            self.assertEqual(client.asked, [])
        with patch.object(self.fleet.supervisor, "summary", return_value={"phase": "trying"}):
            self.assertIn("error", self.look(B))
        self.assertEqual(self.fleet.workers[B].asked, [])

    def test_a_client_picked_up_just_before_is_left_alone(self):
        self.client.recent = lambda age: (dict(IDLE), self.client.tune(dict(MANUAL)))[0]
        self.assertIn("error", self.look())
        self.assertEqual(self.client.asked, ["cpu-render"])

    def test_one_at_a_time(self):
        started, go, results = threading.Event(), threading.Event(), []
        self.client.during = lambda: (started.set(), go.wait(5))
        first = threading.Thread(target=lambda: results.append(self.look()))
        first.start()
        started.wait(5)
        self.assertEqual(self.look(B), {"busy": True})
        go.set()
        first.join(5)
        self.assertEqual(results, [PICTURE])
        self.assertEqual(self.look(B), PICTURE)

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.fleet.handle({"op": "look", "id": A, "mode": "cpu-render"})
        self.assertIn("error", self.look("c" * 64))


if __name__ == "__main__":
    unittest.main()
