"""Test synced controls: one input sent to several clients. No Docker needed."""
from pathlib import Path
import re
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import server

LEAD, SECOND, THIRD = "a" * 64, "b" * 64, "c" * 64
MOVE = dict(op="send_mouse", action="move", y=20)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.fleet = server.Fleet([])
        self.addCleanup(self.fleet.pool.shutdown)
        self.addCleanup(self.fleet.scan_pool.shutdown)
        self.got = {}
        self.gates = {}
        for cid in (LEAD, SECOND, THIRD):
            worker = server.Worker(cid, cid[0], False)
            self.got[cid] = []
            self.gates[cid] = threading.Event()
            self.gates[cid].set()
            worker.control.call = lambda cmd, cid=cid: self.receive(cid, cmd)
            self.fleet.workers[cid] = worker
            self.addCleanup(worker.close)

    def receive(self, cid, cmd):
        self.gates[cid].wait(5)
        self.got[cid].append(cmd)
        return {"ok": True}

    def settle(self, cid, count):
        for _ in range(200):
            if len(self.got[cid]) >= count:
                return
            time.sleep(.01)
        self.fail(f"{cid[0]} got {self.got[cid]}")

    def test_every_client_gets_the_same_input_in_order(self):
        bodies = [dict(op="send_mouse", action="button-down", x=5, y=6, button=1),
                  dict(op="send_mouse", action="button-up", x=5, y=6, button=1),
                  dict(op="send_key", evdev_code=17, down=True), dict(op="send_key", evdev_code=17, down=False)]
        for body in bodies:
            result = self.fleet.handle(dict(body, ids=[LEAD, SECOND, THIRD]))
            self.assertEqual(result, dict(ok=True, failed=[], behind=[]))
        self.assertEqual(len(self.got[LEAD]), 4)
        self.assertEqual(self.got[LEAD], self.got[SECOND])
        self.assertEqual(self.got[LEAD], self.got[THIRD])

    def test_slow_client_does_not_hold_up_the_others(self):
        self.gates[SECOND].clear()
        started = time.monotonic()
        for x in range(10):
            result = self.fleet.handle(dict(MOVE, x=x, ids=[LEAD, SECOND, THIRD]))
        self.fleet.handle(dict(op="send_mouse", action="button-down", x=9, y=20, button=1, ids=[LEAD, SECOND, THIRD]))
        self.fleet.handle(dict(op="send_mouse", action="button-up", x=9, y=20, button=1, ids=[LEAD, SECOND, THIRD]))
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(result["behind"], [SECOND])
        self.assertEqual(len(self.got[LEAD]), 12)
        self.gates[SECOND].set()
        # It skips stale moves, but never a press or a release.
        self.settle(SECOND, 4)
        self.assertEqual([c["action"] for c in self.got[SECOND]], ["move", "move", "button-down", "button-up"])
        self.assertEqual(self.got[SECOND][1]["x"], 9)

    def test_client_that_left_is_reported(self):
        self.fleet.workers.pop(THIRD).close()
        result = self.fleet.handle(dict(MOVE, x=1, ids=[LEAD, THIRD]))
        self.assertEqual(result["failed"], [THIRD])
        self.assertEqual(len(self.got[LEAD]), 1)

    def test_failed_input_is_reported(self):
        self.fleet.workers[SECOND].control.call = lambda cmd: {"error": "Client disconnected."}
        self.assertEqual(self.fleet.handle(dict(MOVE, x=1, ids=[LEAD, SECOND]))["failed"], [SECOND])

    def test_closing_a_client_ends_its_waiting_input(self):
        self.gates[LEAD].clear()
        worker = self.fleet.workers[LEAD]
        first, second = (worker.lane.push(dict(MOVE, op="send_key", n=n)) for n in range(2))
        worker.lane.close()
        self.assertIn("error", second.result(1))
        self.gates[LEAD].set()
        first.result(1)
        self.assertIn("error", worker.lane.push(dict(MOVE)).result(1))

    def test_tune_together(self):
        with patch.object(server.budget, "restore"):
            result = self.fleet.handle(dict(op="tune", mode="cpu-render", fps=15, ids=[LEAD, SECOND]))
        self.assertEqual(result["failed"], [])
        for cid in (LEAD, SECOND):
            self.assertEqual(self.got[cid], [dict(op="set_tuning", mode="cpu-render", fps=15)])
        self.assertEqual(self.got[THIRD], [])

    def test_saver_skips_input_still_waiting_but_lets_go_of_keys_first(self):
        self.gates[SECOND].clear()
        ids = [LEAD, SECOND]
        for body in (dict(MOVE, x=1), dict(op="send_key", evdev_code=17, down=True),
                     dict(op="send_mouse", action="button-down", x=1, y=2, button=1),
                     dict(op="send_mouse", action="button-up", x=1, y=2, button=1),
                     dict(op="send_key", evdev_code=17, down=False)):
            self.fleet.handle(dict(body, ids=ids))
        threading.Timer(.2, self.gates[SECOND].set).start()
        with patch.object(server.budget, "restore"):
            result = self.fleet.handle(dict(op="tune", mode="minimal", fps=1, ids=ids))
        self.assertEqual(result["failed"], [])
        self.assertEqual([c.get("action", c.get("down", c["op"])) for c in self.got[SECOND]],
                         ["move", "button-up", False, "set_tuning"])

    def test_one_stuck_client_does_not_hide_the_result_of_the_others(self):
        self.gates[SECOND].clear()
        with patch.object(server.budget, "restore"), patch.object(server, "TUNE_WAIT", .1):
            result = self.fleet.handle(dict(op="tune", mode="cpu-render", fps=15, ids=[LEAD, SECOND]))
            self.assertEqual(result["failed"], [SECOND])
            self.gates[SECOND].set()
            self.settle(SECOND, 1)

    def test_failed_release_is_sent_again(self):
        sent = []
        worker = self.fleet.workers[LEAD]
        worker.control.call = lambda cmd: sent.append(cmd) or ({"error": "x"} if len(sent) == 1 else {"ok": True})
        self.assertEqual(self.fleet.handle(dict(op="send_key", evdev_code=17, down=False, id=LEAD)), {"ok": True})
        self.assertEqual(len(sent), 2)
        sent.clear()  # A press is never repeated.
        self.assertIn("error", self.fleet.handle(dict(op="send_key", evdev_code=17, down=True, id=LEAD)))
        self.assertEqual(len(sent), 1)

    def test_client_that_ignores_shutdown_is_stopped(self):
        stopped = threading.Event()
        with patch.object(server, "STOP_GRACE", .05), \
                patch.object(server, "docker", side_effect=lambda *a, **k: stopped.set() or "") as docker, \
                patch.object(server.budget, "restore"):
            self.assertEqual(self.fleet.handle(dict(op="shutdown", id=LEAD)), {"ok": True})
            self.assertTrue(stopped.wait(2))
        self.assertEqual(docker.call_args.args, ("stop", "-t", "3", LEAD))

    def test_validation(self):
        for ids in ([], "x", [LEAD, LEAD], [5], ["../x"], [LEAD] + [f"{n:064x}" for n in range(server.MAX_SYNC)], None):
            with self.assertRaises(ValueError):
                self.fleet.handle(dict(MOVE, x=1, ids=ids))
        # Frames and shutdown stay one client at a time.
        for op in ("frame", "shutdown"):
            with self.assertRaises(ValueError):
                self.fleet.handle(dict(op=op, ids=[LEAD]))
        with self.assertRaises(ValueError):
            self.fleet.handle(dict(MOVE, x=1, id=LEAD, ids=[LEAD]))

    def test_text_reaches_every_client_in_order_with_keys(self):
        shift = 1
        for body in (dict(op="send_key", evdev_code=53, down=True), dict(op="send_key", evdev_code=53, down=False),
                     dict(op="send_text", text="안녕 all", submit=True),
                     dict(op="send_key", evdev_code=30, down=True, modifiers=shift)):
            self.assertEqual(self.fleet.handle(dict(body, ids=[LEAD, SECOND]))["failed"], [])
        self.assertEqual(self.got[LEAD], self.got[SECOND])
        self.assertEqual(self.got[LEAD][2], dict(op="send_text", text="안녕 all", submit=True))
        self.assertEqual([c.get("modifiers") for c in self.got[LEAD]], [0, 0, None, shift])

    def test_text_and_modifier_limits(self):
        key = dict(op="send_key", evdev_code=30, down=True, id=LEAD)
        for body in (dict(op="send_text", text=""), dict(op="send_text", text="a\0b"), dict(op="send_text", text=5),
                     dict(op="send_text", text="x" * (server.MAX_TEXT + 1)), dict(op="send_text", text="\ud800"),
                     dict(op="send_text", text="x", submit=1), dict(key, modifiers=2), dict(key, modifiers=-1),
                     dict(key, modifiers=True)):
            with self.assertRaises(ValueError):
                self.fleet.handle(dict(body, id=LEAD))
        self.assertEqual(self.got[LEAD], [])

    def test_two_frames_can_be_on_their_way_at_once(self):
        worker = self.fleet.workers[LEAD]
        both, used = threading.Barrier(2, timeout=5), []
        for index, stream in enumerate(worker.frames):
            def call(cmd, index=index, stream=stream):
                with stream.lock:
                    used.append(index)
                    both.wait()
                    return b"\xff\xd8\xff"
            stream.call = call
        first = self.fleet.pool.submit(self.fleet.handle, dict(op="frame", id=LEAD))
        while not used:
            time.sleep(.01)
        self.assertEqual(self.fleet.handle(dict(op="frame", id=LEAD)), first.result(5))
        self.assertEqual(sorted(used), [0, 1])

    def test_text_being_typed_arrives_with_its_frame(self):
        image, box = b"\xff\xd8\xff picture\nwith a line break", {"text": "안녕\n", "caret": 2}
        frame = server.Frame.read(b"\0" + server.json.dumps(box).encode() + b"\n" + image)
        self.assertEqual((bytes(frame), frame.text_box), (image, box))
        plain = server.Frame.read(image)
        self.assertEqual((bytes(plain), plain.text_box), (image, None))
        self.assertIsNone(server.Frame.read(b'{"error": "x"}'))

    def test_every_file_the_page_asks_for_is_served(self):
        page = (server.HERE / "index.html").read_text()
        asked = re.findall(r'<(?:script|link)[^>]* (?:src|href)="([^":,]+)"', page)
        self.assertIn("split.js", asked)
        for name in asked:
            self.assertEqual(server.STATIC["/" + name][0], name)
            self.assertTrue((server.HERE / name).is_file(), name)

    def test_single_client_still_works(self):
        self.assertEqual(self.fleet.handle(dict(MOVE, x=1, id=LEAD)), {"ok": True})
        self.assertIn("error", self.fleet.handle(dict(MOVE, x=1, id="d" * 64)))


if __name__ == "__main__":
    unittest.main()
