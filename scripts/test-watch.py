"""Exercise the picture stream of Side by side over HTTP, without Docker or an account."""
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import server

A, B = "a" * 64, "b" * 64
JPEG = b"\xff\xd8\xff"


class Client(server.Worker):
    """Answers with numbered pictures, or an error once it is broken."""
    def __init__(self, cid, delay=0.0):
        super().__init__(cid, cid[0], True)
        self.delay, self.asked, self.broken = delay, 0, False

    def call(self, cmd):
        self.asked += 1
        time.sleep(self.delay)
        return {"error": "Client disconnected."} if self.broken else server.Frame(JPEG + self.id[:1].encode() * 9)


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.http.daemon_threads = True
        self.http.host = f"127.0.0.1:{self.http.server_port}"
        self.http.fleet = server.Fleet([])
        self.fast, self.slow = Client(A), Client(B, .3)
        self.http.fleet.workers = {A: self.fast, B: self.slow}
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()

    def ask(self, body, **headers):
        link = http.client.HTTPConnection(self.http.host, timeout=5)
        self.addCleanup(link.close)
        link.request("POST", "/api", json.dumps(body), dict({
            "Content-Type": "application/json", "X-Tonic": "1", "Origin": "http://" + self.http.host}, **headers))
        return link, link.getresponse()

    def read(self, reply):
        cid = reply.read(64).decode()
        return cid, reply.read(int.from_bytes(reply.read(4), "big"))

    def quiet(self, client):
        """True once nobody asks this client for pictures."""
        for _ in range(30):
            before = client.asked
            time.sleep(.2)
            if client.asked == before:
                return True
        return False

    def test_a_slow_client_does_not_hold_up_the_others(self):
        _, reply = self.ask({"op": "watch", "ids": [A, B]})
        self.assertEqual(reply.status, 200)
        got = [self.read(reply) for _ in range(60)]
        self.assertGreater([cid for cid, _ in got].count(A), 8)
        self.assertEqual({cid for cid, _ in got}, {A, B})
        self.assertTrue(all(data == JPEG + cid[:1].encode() * 9 for cid, data in got))

    def test_pictures_come_no_faster_than_needed(self):
        _, reply = self.ask({"op": "watch", "ids": [A]})
        started = time.monotonic()
        for _ in range(11):
            self.read(reply)
        self.assertGreater(time.monotonic() - started, 8 * server.WATCH_GAP * .9)  # The first two come at once.

    def test_a_fast_client_shows_more_than_one_request_at_a_time_can(self):
        self.fast.delay = .05
        _, reply = self.ask({"op": "watch", "ids": [A]})
        started = time.monotonic()
        for _ in range(20):
            self.read(reply)
        self.assertLess(time.monotonic() - started, 20 * .05 * .8)

    def test_an_older_picture_never_follows_a_newer_one(self):
        lock, asked = threading.Lock(), []

        def late(cmd):
            with lock:
                asked.append(1)
                turn = len(asked)
            time.sleep(.06 if turn % 2 else .01)  # Every other picture takes longer to arrive.
            return server.Frame(JPEG + turn.to_bytes(4, "big"))

        with patch.object(self.fast, "call", late):
            _, reply = self.ask({"op": "watch", "ids": [A]})
            turns = [int.from_bytes(self.read(reply)[1][3:], "big") for _ in range(15)]
        self.assertEqual(turns, sorted(turns))

    def test_it_stops_asking_when_the_page_leaves(self):
        link, reply = self.ask({"op": "watch", "ids": [A]})
        self.read(reply)
        reply.close()
        link.close()
        self.assertTrue(self.quiet(self.fast))

    def test_it_stops_when_a_client_closes(self):
        _, reply = self.ask({"op": "watch", "ids": [A]})
        self.read(reply)
        self.http.fleet.workers = {}
        self.assertTrue(self.quiet(self.fast))

    def test_a_failed_picture_is_reported_and_tried_again(self):
        self.fast.broken = True
        with patch.object(server, "WATCH_RETRY", .1):
            _, reply = self.ask({"op": "watch", "ids": [A]})
            self.assertEqual(self.read(reply), (A, b""))
            self.fast.broken = False
            self.assertTrue(any(self.read(reply)[1] for _ in range(3)))

    def test_a_client_in_saver_is_left_alone_until_it_renders_again(self):
        self.fast.demo, self.fast.last = False, {"mode": "minimal"}
        with patch.object(server, "WATCH_RETRY", .05):
            _, reply = self.ask({"op": "watch", "ids": [A]})
            self.assertEqual([self.read(reply) for _ in range(3)], [(A, b"")] * 3)
            self.assertEqual(self.fast.asked, 0)
            self.fast.last = {"mode": "cpu-render"}
            self.assertTrue(any(self.read(reply)[1] for _ in range(4)))

    def test_a_crashed_helper_does_not_freeze_its_screen(self):
        answers = iter([BrokenPipeError(), server.Frame(JPEG)])
        with patch.object(server, "WATCH_RETRY", .05), patch.object(self.fast, "call", side_effect=answers):
            _, reply = self.ask({"op": "watch", "ids": [A]})
            self.assertEqual([self.read(reply) for _ in range(2)], [(A, b""), (A, JPEG)])

    def test_nothing_follows_a_picture_that_was_cut_short(self):
        sent = []

        def send(data):
            sent.append(data)
            time.sleep(.2)  # The other client waits for its turn meanwhile.
            raise TimeoutError
        self.slow.delay = 0
        self.http.fleet.watch({"ids": [A, B]}, send)
        self.assertEqual(len(sent), 1)

    def test_only_the_dashboard_page_may_watch(self):
        self.assertEqual(self.ask({"op": "watch", "ids": [A]}, Origin="http://elsewhere")[1].status, 403)
        for body in ({"op": "watch"}, {"op": "watch", "ids": []}, {"op": "watch", "ids": [A, A]},
                     {"op": "watch", "ids": "a"}, {"op": "watch", "ids": [["x"]]}, {"op": "watch", "ids": [A], "id": A},
                     {"op": "watch", "ids": [f"{n:064x}" for n in range(server.MAX_SYNC + 1)]}):
            self.assertEqual(self.ask(body)[1].status, 400, body)
        self.assertEqual(self.fast.asked, 0)


if __name__ == "__main__":
    unittest.main()
