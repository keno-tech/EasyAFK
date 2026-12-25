"""Exercise automatic rejoining without Docker, an account or a network."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import bridge
import rejoin
import server
import supervisor

PLACE = 1818
IN_GAME = dict(state="in_game", quiet_s=0, place_id=PLACE)
LOST = dict(state="connection_lost", quiet_s=30, place_id=PLACE)
IDLE = dict(state="idle", quiet_s=0, place_id=PLACE)
DROPPED = dict(state="disconnected", quiet_s=40, place_id=PLACE)
JOINING = dict(state="joining", quiet_s=0, place_id=PLACE)


class PlanTests(unittest.TestCase):
    def after(self, *steps, plan=rejoin.Plan()):
        """Run (time, client) steps and return the last plan and every action."""
        actions = []
        for now, client in steps:
            plan, action = rejoin.observe(plan, client, now)
            actions.append(action)
        return plan, actions

    def tried(self, now=100, tries=1, challenges=0):
        return rejoin.Plan("trying", now, PLACE, tries, challenges=challenges, played=False)

    def test_a_lost_connection_is_rejoined(self):
        plan, actions = self.after((0, IN_GAME), (20, dict(IN_GAME, quiet_s=12)), (40, LOST))
        self.assertEqual(actions, [None, None, "launch"])
        self.assertEqual(plan.place, PLACE)

    def test_a_short_gap_is_left_alone_but_shrinks_again_afterwards(self):
        plan, actions = self.after((0, IN_GAME), (20, dict(IN_GAME, quiet_s=12)), (25, IN_GAME),
                                   (25 + rejoin.SETTLE, IN_GAME), (60, IN_GAME))
        self.assertEqual(actions, [None, None, None, "park", None])
        self.assertEqual(plan.tries, 0)

    def test_a_client_never_seen_in_game_is_left_to_its_launcher(self):
        for client in (LOST, DROPPED, IDLE, JOINING):
            self.assertLessEqual(set(self.after((0, client), (500, client))[1]), {None, "ask"})

    def test_a_check_before_the_first_game_is_noticed(self):
        for client, action in ((IDLE, "ask"), (dict(IDLE, state="running"), "ask"), (JOINING, None),
                               (dict(IDLE, place_id=None), None), (dict(IDLE, parked=True), None)):
            self.assertEqual(self.after((0, client))[1], [action], client)
        plan = rejoin.refused(rejoin.Plan(), PLACE, {"challenges": 1}, 10)
        self.assertEqual((plan.phase, plan.reason, plan.place), ("stopped", "security", PLACE))
        self.assertEqual(self.after((9999, IDLE), plan=plan)[1], [None])
        self.assertEqual(self.after((9999, IN_GAME), plan=plan)[0].phase, "joined")
        self.assertEqual(rejoin.refused(rejoin.Plan(), PLACE, {}, 10), rejoin.Plan())

    def test_leaving_through_the_menu_is_respected(self):
        plan, actions = self.after((0, IN_GAME), (5, IDLE), (5 + rejoin.LEFT_AFTER, IDLE), (900, IDLE))
        self.assertEqual(actions, [None, None, None, "ask"])
        self.assertIsNone(plan.place)

    def test_a_teleport_is_not_a_disconnect(self):
        _, actions = self.after((0, IN_GAME), (3, dict(DROPPED, quiet_s=0)), (20, JOINING), (30, IN_GAME))
        self.assertEqual(set(actions), {None})

    def test_someone_rejoining_by_hand_is_not_interrupted(self):
        _, actions = self.after((0, IN_GAME), (20, dict(IN_GAME, quiet_s=12)), (40, JOINING), (90, JOINING))
        self.assertEqual(set(actions), {None})

    def test_a_shutdown_is_never_undone(self):
        _, actions = self.after((0, IN_GAME), (5, dict(LOST, state="shutting_down")), (90, dict(LOST, state="shutting_down")))
        self.assertEqual(set(actions), {None})

    def test_only_expected_disconnects_are_retried(self):
        plan = rejoin.Plan("lost", 0, PLACE)
        for code, allowed in ((277, True), (278, True), (267, False), (264, False), (273, False), (600, False)):
            after, go = rejoin.cleared(plan, {"code": code}, "disconnected", 40)
            self.assertEqual((go, after.phase), (allowed, "lost" if allowed else "stopped"), code)

    def test_a_disconnect_without_a_code_waits_longer(self):
        plan = rejoin.Plan("lost", 0, PLACE)
        self.assertFalse(rejoin.cleared(plan, {}, "disconnected", rejoin.NO_CODE_WAIT - 1)[1])
        self.assertTrue(rejoin.cleared(plan, {}, "disconnected", rejoin.NO_CODE_WAIT)[1])
        self.assertTrue(rejoin.cleared(plan, {}, "connection_lost", 0)[1])

    def test_a_refused_join_is_noticed_quickly_and_a_slow_one_gets_time(self):
        self.assertEqual(self.after((100 + rejoin.JOIN_GRACE - 1, IDLE), plan=self.tried())[1], [None])
        self.assertEqual(self.after((100 + rejoin.JOIN_GRACE, IDLE), plan=self.tried())[1], ["check"])
        self.assertEqual(self.after((100 + rejoin.JOIN_GRACE - 1, JOINING), plan=self.tried())[1], [None])
        self.assertEqual(self.after((100 + rejoin.JOIN_LIMIT - 1, JOINING), plan=self.tried())[1], ["ask"])
        self.assertEqual(self.after((100 + rejoin.JOIN_LIMIT, JOINING), plan=self.tried())[1], ["check"])

    def test_a_security_check_stops_at_once(self):
        plan = rejoin.failed(self.tried(challenges=1), {"challenges": 2}, 200)
        self.assertEqual((plan.phase, plan.reason), ("stopped", "security"))
        self.assertEqual(self.after((9999, IDLE), plan=plan)[1], [None])

    def test_an_old_security_check_does_not_count_again(self):
        self.assertEqual(rejoin.failed(self.tried(challenges=1), {"challenges": 1}, 200).phase, "lost")

    def test_gaps_grow_and_then_it_gives_up(self):
        for tries, gap in enumerate(rejoin.GAPS, 1):
            plan = rejoin.failed(self.tried(tries=tries), {}, 1000)
            self.assertEqual(self.after((1000 + gap - 1, IDLE), plan=plan)[1], [None])
            self.assertEqual(self.after((1000 + gap, IDLE), plan=plan)[1], ["launch"])
        self.assertEqual(rejoin.failed(self.tried(tries=rejoin.TRIES), {}, 1000).reason, "gave_up")

    def test_failures_are_forgotten_only_after_a_stable_game(self):
        plan, actions = self.after((110, IN_GAME), (110 + rejoin.SETTLE, IN_GAME), plan=self.tried(tries=3))
        self.assertEqual((plan.tries, actions[-1]), (3, "park"))
        self.assertEqual(self.after((130 + rejoin.STABLE, IN_GAME), plan=plan)[0].tries, 0)

    def rejoined(self):
        """A client that lost its game, came back at 110 and settled."""
        return self.after((110, IN_GAME), (110 + rejoin.SETTLE, IN_GAME), plan=self.tried())[0]

    def test_a_kick_soon_after_a_rejoin_is_still_a_kick(self):
        plan, actions = self.after((200, DROPPED), (200 + rejoin.GAPS[0], DROPPED), plan=self.rejoined())
        self.assertEqual(actions, [None, "launch"])
        self.assertEqual(rejoin.cleared(plan, {"code": 273}, "disconnected", 260)[0].phase, "stopped")

    def test_leaving_soon_after_a_rejoin_is_respected(self):
        plan, actions = self.after((200, IDLE), (200 + rejoin.LEFT_AFTER, IDLE), (9999, IDLE), plan=self.rejoined())
        self.assertEqual((actions, plan.place), ([None, None, "ask"], None))

    def test_a_game_that_keeps_dropping_the_client_is_not_rejoined_forever(self):
        plan, now, launches = rejoin.Plan(place=PLACE), 0, 0
        for _ in range(2000):
            now += 10
            plan, action = rejoin.observe(plan, LOST if plan.phase in ("lost", "watching", "joined") else IN_GAME, now)
            if action == "launch":
                plan, launches = rejoin.launched(plan, {}, now), launches + 1
        self.assertEqual((launches, plan.reason), (rejoin.TRIES, "gave_up"))

    def test_a_join_that_hangs_is_retried(self):
        plan = rejoin.failed(self.tried(), {}, 200)
        self.assertEqual(self.after((200 + rejoin.GAPS[0], JOINING), plan=plan)[1], ["launch"])
        self.assertEqual(self.after((300, JOINING), plan=rejoin.requested(plan, JOINING, 300))[1], ["launch"])

    def test_a_request_ends_once_the_client_is_back(self):
        asked = rejoin.requested(rejoin.Plan(), IDLE, 50)
        self.assertFalse(self.after((55, IN_GAME), plan=asked)[0].asked)

    def test_the_user_can_ask_again_after_it_stopped(self):
        stopped = rejoin.Plan("stopped", 0, PLACE, 1, reason="security")
        plan = rejoin.requested(stopped, IDLE, 50)
        self.assertEqual(self.after((50, IDLE), plan=plan)[1], ["launch"])
        self.assertTrue(rejoin.cleared(plan, {"code": 267}, "idle", 50)[1])
        self.assertIsNone(rejoin.requested(rejoin.Plan(), {"state": "idle"}, 50))
        self.assertEqual(rejoin.requested(rejoin.Plan(), IDLE, 50).place, PLACE)


class FakeWorker:
    def __init__(self, cid="a", demo=False, why=None):
        self.id, self.demo, self.client, self.reason = cid, demo, IN_GAME, why or {"code": 277, "challenges": 0}
        self.joined, self.parked = [], 0

    def recent(self, _):
        return self.client

    def why(self):
        return self.reason

    def join(self, place):
        self.joined.append(place)
        return {"ok": True}

    def repark(self):
        self.parked += 1


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.now, self.up = 0, True

    def supervise(self, *workers):
        result = supervisor.Supervisor(lambda: workers, online=lambda: self.up, clock=lambda: self.now)
        self.addCleanup(result.close)
        return result

    def lose(self, boss, *workers):
        boss.tick()
        for worker in workers:
            worker.client = LOST
        for _ in range(2):
            self.now += 30
            boss.tick()

    def test_a_dropped_client_rejoins_and_is_shrunk_again(self):
        worker = FakeWorker()
        boss = self.supervise(worker)
        self.lose(boss, worker)
        self.assertEqual(worker.joined, [PLACE])
        self.assertEqual(boss.summary("a")["phase"], "trying")
        worker.client = IN_GAME
        boss.tick()
        self.now += rejoin.SETTLE
        boss.tick()
        self.assertEqual((worker.parked, boss.summary("a")), (1, None))

    def test_many_clients_rejoin_a_few_at_a_time(self):
        workers = [FakeWorker(str(n)) for n in range(6)]
        boss = self.supervise(*workers)
        self.lose(boss, *workers)
        self.assertEqual(sum(len(w.joined) for w in workers), supervisor.TOGETHER)
        for worker in workers:
            if worker.joined:
                worker.client = IN_GAME
        boss.tick()
        boss.tick()
        self.assertEqual(sum(len(w.joined) for w in workers), 2 * supervisor.TOGETHER)

    def test_no_try_is_used_up_without_internet(self):
        worker, self.up = FakeWorker(), False
        boss = self.supervise(worker)
        self.lose(boss, worker)
        self.now += 9999
        boss.tick()
        self.assertEqual(worker.joined, [])
        self.up = True
        boss.tick()
        self.assertEqual(worker.joined, [PLACE])

    def test_nothing_is_decided_while_the_reason_is_unknown(self):
        worker = FakeWorker()
        boss, known = self.supervise(worker), worker.reason
        worker.reason = None
        self.lose(boss, worker)
        self.assertEqual(worker.joined, [])
        worker.reason = known
        boss.tick()
        self.assertEqual(worker.joined, [PLACE])
        worker.client, worker.reason = IDLE, None
        self.now += rejoin.JOIN_GRACE
        boss.tick()
        self.assertEqual(boss.summary("a")["phase"], "trying")
        self.now += 2 * rejoin.JOIN_LIMIT
        boss.tick()
        self.assertEqual(boss.summary("a")["phase"], "waiting")

    def test_a_kick_is_reported_and_not_retried(self):
        worker = FakeWorker(why={"code": 267, "challenges": 0})
        boss = self.supervise(worker)
        self.lose(boss, worker)
        self.assertEqual(worker.joined, [])
        self.assertEqual(boss.summary("a"), {"phase": "stopped", "reason": "ended", "code": 267})

    def test_asking_for_a_rejoin_works_once_per_click(self):
        worker = FakeWorker(why={"code": 267, "challenges": 0})
        boss = self.supervise(worker)
        self.lose(boss, worker)
        self.assertEqual(boss.request(worker, worker.client), {"ok": True})
        boss.tick()
        boss.tick()
        self.assertEqual(worker.joined, [PLACE])

    def test_a_check_waits_for_the_user_and_can_be_needed_again(self):
        worker = FakeWorker(why={"code": None, "challenges": 1})
        worker.client = dict(IDLE, state="running")
        boss = self.supervise(worker)
        for _ in range(5):
            boss.tick()
            self.now += 600
        self.assertEqual((worker.joined, boss.summary("a")["reason"]), ([], "security"))
        boss.request(worker, worker.client)
        boss.tick()
        self.assertEqual((worker.joined, boss.summary("a")["phase"]), ([PLACE], "trying"))
        # Refused once more, while the client still says it is joining.
        worker.client, worker.reason = JOINING, {"code": None, "challenges": 2}
        self.now += rejoin.JOIN_GRACE
        boss.tick()
        self.assertEqual(boss.summary("a")["reason"], "security")
        boss.request(worker, worker.client)
        boss.tick()
        worker.client = IN_GAME
        boss.tick()
        self.assertEqual((len(worker.joined), boss.summary("a")), (2, None))

    def test_a_silent_client_is_not_accused_of_anything(self):
        worker = FakeWorker()
        worker.client, worker.reason = IDLE, None
        boss = self.supervise(worker)
        boss.tick()
        self.assertIsNone(boss.summary("a"))

    def test_demo_clients_are_ignored(self):
        worker = FakeWorker(demo=True)
        self.lose(self.supervise(worker), worker)
        self.assertEqual(worker.joined, [])

    def test_a_parked_client_that_grew_is_shrunk_now_and_then(self):
        worker = FakeWorker()
        worker.client = dict(IN_GAME, parked=True, container_kib=supervisor.GROWN_KIB + 1)
        boss = self.supervise(worker)
        for _ in range(3):
            boss.tick()
            self.now += supervisor.SHRINK_EVERY / 2
        self.assertEqual(worker.parked, 2)
        worker.client = dict(worker.client, parked=False)
        self.now += supervisor.SHRINK_EVERY
        boss.tick()
        self.assertEqual(worker.parked, 2)

    def test_one_failed_round_does_not_end_the_thread(self):
        boss = self.supervise()
        with patch.object(boss, "tick", side_effect=[OSError, None]) as tick, \
                patch.object(boss.stop, "wait", side_effect=[False, False, True]), patch("builtins.print"):
            boss.run()
        self.assertEqual(tick.call_count, 2)


class LogTests(unittest.TestCase):
    JOIN = "[FLog::GameJoinLoadTime] Report game_join_loadtime: placeid:1\n"
    REFUSED = 'HttpResponse(#{} 0xf8) time:1ms status:403 url:{{ "https://gamejoin.roblox.com/v1/join-game" }} ip:1 challengedByGcs\n'

    def test_codes_are_read_from_the_last_game_only(self):
        idle = "Client:Disconnect setting replicator disconnect reason to 278\n"
        kicked = "[FLog::Network] Disconnection Notification. Reason: 267\n"
        lost = "Client has been disconnected with reason: Lost connection to the game server, please reconnect\n"
        for log, code in ((idle, 278), (kicked, 267), (lost, 277), (idle + kicked, 267), ("", None),
                          (kicked + self.JOIN, None), (kicked + self.JOIN + lost, 277)):
            self.assertEqual(bridge.reason(log)["code"], code, log)

    def test_repeated_lines_count_as_one_refusal(self):
        log = self.REFUSED.format(7) * 2 + self.REFUSED.format(9)
        self.assertEqual(bridge.reason(log)["challenges"], 2)
        self.assertEqual(bridge.reason(log + self.JOIN)["challenges"], 0)
        other = self.REFUSED.format(7).replace("join-game", "other")
        self.assertEqual(bridge.reason(other)["challenges"], 0)


class WorkerTests(unittest.TestCase):
    def worker(self, **last):
        worker = server.Worker("a" * 64, "Client 01", False)
        worker.last = last
        return worker

    def test_the_full_budget_comes_back_before_joining(self):
        worker, order = self.worker(), []
        with patch.object(server.budget, "restore", side_effect=lambda *_: order.append("restore")), \
                patch.object(worker, "call", side_effect=lambda cmd: order.append(cmd) or {"ok": True}):
            worker.join(PLACE)
        self.assertEqual(order, ["restore", {"op": "launch", "place_id": PLACE}])

    def test_a_client_in_use_is_never_shrunk(self):
        for mode, state, expected in (("minimal", "in_game", 1), ("cpu-render", "in_game", 0), ("minimal", "idle", 0)):
            worker = self.worker(mode=mode, state=state, swap_free_kib=8 << 20)
            with patch.object(server.budget, "park") as park, patch.object(server.budget, "restore"):
                worker.repark()
                if worker.parking:
                    worker.parking.join(5)
            self.assertEqual(park.call_count, expected, (mode, state))

    def test_a_client_in_use_gets_its_priority_back_after_a_rejoin(self):
        for fps, shares in ((60, server.budget.STEERED), (15, server.budget.BACKGROUND)):
            worker = self.worker(mode="cpu-render", fps=fps, state="in_game")
            with patch.object(server.budget, "restore") as restore, patch.object(worker, "call", return_value={"ok": True}):
                worker.join(PLACE)
                worker.repark()
            # Joining needs its processor time on time, whoever is watching.
            self.assertEqual([c.args[1] for c in restore.call_args_list], [server.budget.NORMAL, shares])

    def test_a_new_squeeze_stops_the_older_one(self):
        worker = self.worker(mode="minimal", state="in_game")
        older = worker.cancel
        with patch.object(server.budget, "park"):
            worker.repark()
            worker.parking.join(5)
        self.assertTrue(older.is_set())
        self.assertFalse(worker.cancel.is_set())

    def test_the_game_it_was_started_for_is_known_before_it_is_in_one(self):
        worker = server.Worker("a" * 64, "Client 01", False, place=PLACE)
        self.assertEqual(worker.shown({"state": "running", "place_id": None})["place_id"], PLACE)
        self.assertEqual(worker.shown({"state": "in_game", "place_id": 7})["place_id"], 7)
        self.assertNotIn("place_id", self.worker().shown({"state": "running"}))

    def test_labels_are_read_with_and_without_a_place(self):
        rows = f'{"a" * 64} local 123 Barry\n{"b" * 64} local  Older\n{"c" * 64} demo  '
        fleet = server.Fleet([])
        self.addCleanup(fleet.pool.shutdown)
        self.addCleanup(fleet.scan_pool.shutdown)
        with patch.object(server, "docker", return_value=rows):
            found = {w.name: w.place for w in fleet.discover()}
        self.assertEqual(found, {"Barry": 123, "Older": None})

    def test_a_recent_status_is_reused(self):
        worker = self.worker()
        with patch.object(worker, "measure", return_value=IN_GAME) as measure:
            worker.recent(3)
            worker.recent(3)
        measure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
