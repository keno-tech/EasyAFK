"""Exercise parking decisions without Docker, an account or a network."""
import contextlib
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import bridge
import budget
import launch
import server
import watch

GIB = 1 << 20  # In KiB


def value(call, flag):
    return call.args[0][call.args[0].index(flag) + 1]


class BudgetTests(unittest.TestCase):
    def test_park_squeezes_memory_before_limiting_cpu(self):
        order = []
        with patch.object(budget.sp, 'run', side_effect=lambda cmd, **_: order.append(cmd)), \
                patch.object(budget, 'squeeze', side_effect=lambda *_: order.append('squeeze')):
            self.assertTrue(budget.park('c', 8 * GIB))
        # The client needs full speed to keep its connection alive while pages move out.
        self.assertEqual([order[0][order[0].index('--cpu-quota') + 1], order[1]], ['-1', 'squeeze'])
        self.assertEqual(order[2][order[2].index('--cpu-quota') + 1], str(budget.PARK_QUOTA))

    def test_no_memory_cap_is_ever_lowered(self):
        # Linux kills a client that cannot get under a lower cap in time, even with swap free.
        with patch.object(budget.sp, 'run') as run, patch.object(budget, 'squeeze'):
            budget.park('c', 8 * GIB)
            budget.park('c', 0)
            budget.restore('c')
        caps = [value(c, '--memory') for c in run.call_args_list if '--memory' in c.args[0]]
        self.assertEqual(set(caps), {budget.FULL_MEMORY})

    def test_a_cancelled_squeeze_stops_and_leaves_the_full_budget(self):
        helper = MagicMock()
        helper.poll.return_value = None
        with patch.object(budget.sp, 'run') as run, patch.object(budget.sp, 'check_output', return_value='c' * 64), \
                patch.object(budget.sp, 'Popen', return_value=helper):
            self.assertFalse(budget.park('c', 8 * GIB, lambda: True))
        helper.terminate.assert_called_once()
        self.assertEqual([value(c, '--cpu-quota') for c in run.call_args_list], ['-1'])

    def test_park_without_swap_never_lowers_memory(self):
        for free in (0, None, budget.SWAP_NEEDED_KIB - 1):
            with patch.object(budget.sp, 'run') as run:
                self.assertTrue(budget.park('c', free))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(value(run.call_args, '--memory'), budget.FULL_MEMORY)
            self.assertEqual(value(run.call_args, '--memory-swap'), budget.FULL_MEMORY)

    def test_failed_park_restores_the_full_budget(self):
        error = subprocess.CalledProcessError(1, 'docker')
        with patch.object(budget.sp, 'run', side_effect=[None, error, None]) as run, \
                patch.object(budget, 'squeeze'):
            self.assertFalse(budget.park('c', 8 * GIB))
        self.assertEqual(value(run.call_args, '--memory'), budget.FULL_MEMORY)
        self.assertEqual(value(run.call_args, '--cpu-quota'), '-1')

    def test_restore_keeps_swapped_pages_reachable(self):
        with patch.object(budget.sp, 'run') as run:
            self.assertTrue(budget.restore('c'))
        # Lowering the swap limit under pages already swapped out would fail or kill the client.
        self.assertEqual(value(run.call_args, '--memory-swap'), budget.SWAP_LIMIT)


    def test_the_steered_client_goes_before_parked_ones_and_those_before_the_rest(self):
        steered, custom = budget.priority('cpu-render', 60), budget.priority('cpu-render', 15)
        self.assertGreater(steered, budget.NORMAL)
        self.assertLess(custom, budget.NORMAL)
        self.assertEqual(budget.priority('minimal', 1), budget.NORMAL)
        with patch.object(budget.sp, 'run') as run:
            budget.restore('c', steered)
            budget.park('c', 0)
        # A parked client needs little, but needs it on time to stay connected.
        self.assertEqual([value(c, '--cpu-shares') for c in run.call_args_list], [str(steered), str(budget.NORMAL)])

    def test_full_speed_puts_an_existing_limit_back(self):
        for quota, updates in ((20000, ['-1', '20000']), (0, []), (-1, [])):
            with patch.object(budget.sp, 'check_output', return_value=f'{quota}\n'), \
                    patch.object(budget.sp, 'run') as run:
                with self.assertRaises(RuntimeError), budget.full_speed('c'):
                    raise RuntimeError
            self.assertEqual([value(c, '--cpu-quota') for c in run.call_args_list], updates)


class LinkTests(unittest.TestCase):
    def test_silent_server_is_reported_after_a_grace_period(self):
        link = watch.Link()
        self.assertEqual(link.update(100, 0), 0)
        self.assertEqual(link.update(101, 3), 0)
        self.assertEqual(link.update(101, 33), 33)
        self.assertEqual(link.update(101 + watch.Link.MIN_PACKETS, 40), 0)

    def test_stray_packets_do_not_hide_a_dead_link(self):
        link = watch.Link()
        link.update(100, 0)
        for second in range(3, 60, 3):
            quiet = link.update(100 + second // 20, second)
        self.assertGreaterEqual(quiet, watch.Link.WINDOW)


class SwapTests(unittest.TestCase):
    HEADER = 'Filename Type Size Used Priority\n'

    def test_only_encrypted_or_in_memory_swap_counts(self):
        encrypted = {'/dev/dm-0', '/dev/mapper/tonic-swap'}.__contains__
        for rows, free in (('', 0),
                           ('/dev/dm-0 partition 8000 1000 -2', 7000),
                           ('/dev/mapper/tonic-swap partition 8000 1000 -2', 7000),
                           ('/dev/zram0 partition 500 0 100', 500),
                           ('/swapfile file 8000 0 -2', 0),
                           ('/dev/dm-0 partition 8000 0 5\n/dev/sdb partition 8000 0 -2', 0),
                           ('/dev/dm-1 partition 8000 0 -2', 0)):
            self.assertEqual(bridge.private_swap(self.HEADER + rows, encrypted), free, rows)


    def test_encryption_comes_from_the_kernel_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index, name, uuid in ((0, 'tonic-swap', 'CRYPT-PLAIN-tonic-swap'), (1, 'fake', 'LVM-x')):
                dm = Path(tmp) / f'dm-{index}' / 'dm'
                dm.mkdir(parents=True)
                (dm / 'name').write_text(name + '\n')
                (dm / 'uuid').write_text(uuid + '\n')
            for device, expected in (('/dev/dm-0', True), ('/dev/mapper/tonic-swap', True), ('/dev/dm-1', False),
                                     ('/dev/mapper/fake', False), ('/swapfile', False), ('/dev/sda2', False)):
                self.assertEqual(bridge.is_encrypted(device, Path(tmp)), expected, device)


class LauncherTests(unittest.TestCase):
    def park(self, reply):
        with patch.object(launch, 'docker', return_value=reply), patch('builtins.print'), \
                patch.object(budget, 'park', return_value=True) as park:
            launch.park('client')
        return park

    def test_parks_only_an_idle_client_in_game(self):
        import json
        idle = dict(mode='minimal', state='in_game', swap_free_kib=8 * GIB)
        self.park(json.dumps(idle)).assert_called_once_with('client', 8 * GIB)
        self.park(json.dumps(dict(idle, mode='cpu-render'))).assert_not_called()
        self.park(json.dumps(dict(idle, state='starting'))).assert_not_called()

    def test_unreadable_status_does_not_stop_the_client(self):
        self.park('garbage').assert_not_called()


class WorkerTests(unittest.TestCase):
    REPLY = dict(state='in_game', mode='minimal', fps=1, swap_free_kib=8 * GIB)

    def worker(self, demo=False, **last):
        worker = server.Worker('a' * 64, 'Client 01', demo)
        worker.last = last
        return worker

    def status(self, worker, reply=None, **outside):
        sample = dict(dict(parked=False, quiet_s=0, working_kib=1), **outside)
        with patch.object(worker, 'call', return_value=dict(reply or self.REPLY)) as call, \
                patch.object(worker.meter, 'sample', return_value=sample), \
                patch.object(budget, 'full_speed', return_value=contextlib.nullcontext()), \
                patch.object(budget, 'restore', return_value=True) as restore:
            return worker.status(), call, restore

    def test_dead_link_is_not_shown_as_in_game(self):
        self.assertEqual(self.status(self.worker())[0]['state'], 'in_game')
        self.assertEqual(self.status(self.worker(), quiet_s=server.LOST_AFTER)[0]['state'], 'connection_lost')
        self.assertEqual(self.status(self.worker(demo=True), quiet_s=999)[0]['state'], 'in_game')

    def test_parked_client_is_measured_without_waking_it(self):
        shown, call, restore = self.status(self.worker(**self.REPLY), parked=True, working_kib=256)
        call.assert_not_called()
        restore.assert_not_called()
        self.assertEqual((shown['state'], shown['parked'], shown['working_kib']), ('in_game', True, 256))

    def test_new_dashboard_asks_a_parked_client_once(self):
        worker = self.worker()
        shown, call, _ = self.status(worker, parked=True)
        call.assert_called_once()
        self.assertEqual((shown['state'], shown['parked']), ('in_game', True))
        self.status(worker, parked=True)[1].assert_not_called()

    def test_unanswered_parked_client_is_not_called_in_game(self):
        shown, _, _ = self.status(self.worker(), reply={'error': 'timed out'}, parked=True)
        self.assertEqual(shown['state'], 'starting')

    def test_parked_client_is_restored_when_the_server_goes_quiet(self):
        _, _, restore = self.status(self.worker(**self.REPLY), parked=True, quiet_s=server.RESCUE_AFTER)
        restore.assert_called_once_with('a' * 64, budget.NORMAL)

    def test_rendering_gets_its_budget_before_the_mode_changes(self):
        worker, order = self.worker(**self.REPLY), []
        with patch.object(budget, 'restore', side_effect=lambda *_: order.append('restore')), \
                patch.object(budget, 'park') as park, \
                patch.object(worker, 'call', side_effect=lambda *_: order.append('tune') or {'ok': True}):
            worker.tune({'op': 'set_tuning', 'mode': 'cpu-render', 'fps': 15})
        self.assertEqual(order, ['restore', 'tune'])
        park.assert_not_called()

    def test_each_pace_brings_its_own_priority(self):
        worker = self.worker(**self.REPLY)
        with patch.object(budget, 'apply') as apply, patch.object(worker, 'call', return_value={'ok': True}):
            for fps in (60, 15):
                worker.tune({'op': 'set_tuning', 'mode': 'cpu-render', 'fps': fps})
        self.assertEqual([c.args[-1] for c in apply.call_args_list], [budget.STEERED, budget.BACKGROUND])

    def test_a_fast_client_in_the_background_lets_the_controlled_one_go_first(self):
        worker = self.worker(**self.REPLY)
        fast = {'op': 'tune', 'mode': 'cpu-render', 'fps': 60}
        with patch.object(budget, 'apply') as apply, patch.object(worker, 'call', return_value={'ok': True}) as call:
            shown = []
            for body in (dict(fast, background=True), fast):
                worker.tune(server.command(body))
                shown.append(worker.shown({})['background'])
            worker.last = {'state': 'in_game', 'mode': 'cpu-render', 'fps': 60}
            worker.tune(server.command(dict(fast, background=True)))
            worker.repark()  # A rejoin must not lose it.
        self.assertEqual(shown, [True, False])
        self.assertEqual([c.args[-1] for c in apply.call_args_list],
                         [budget.BACKGROUND, budget.STEERED, budget.BACKGROUND, budget.BACKGROUND])
        for sent in call.call_args_list:  # Clients refuse settings they do not know.
            self.assertEqual(sent.args[0], {'op': 'set_tuning', 'mode': 'cpu-render', 'fps': 60})
        with self.assertRaises(ValueError):
            server.command(dict(fast, background=1))

    def test_saver_parks_only_a_live_client_in_game(self):
        for demo, state, expected in ((False, 'in_game', 1), (False, 'starting', 0), (True, 'in_game', 0)):
            worker = self.worker(demo, state=state, swap_free_kib=8 * GIB)
            with patch.object(budget, 'park') as park, patch.object(budget, 'restore'), \
                    patch.object(worker, 'call', return_value={'ok': True}):
                worker.tune({'op': 'set_tuning', 'mode': 'minimal', 'fps': 1})
                if worker.parking:
                    worker.parking.join(5)
            self.assertEqual(park.call_count, expected, (demo, state))
            if expected:
                self.assertEqual(park.call_args.args[:2], (worker.id, 8 * GIB))

    def test_parked_client_shows_the_mode_it_was_parked_in(self):
        worker = self.worker(state='in_game', mode='cpu-render', fps=15, swap_free_kib=8 * GIB)
        with patch.object(budget, 'park'), patch.object(budget, 'restore'), \
                patch.object(worker, 'call', return_value={'ok': True}):
            worker.tune({'op': 'set_tuning', 'mode': 'minimal', 'fps': 1})
            worker.parking.join(5)
        shown = self.status(worker, parked=True)[0]
        self.assertEqual((shown['mode'], shown['fps']), ('minimal', 1))

    def test_manual_during_a_squeeze_wins(self):
        worker, steps = self.worker(**self.REPLY), []
        started = threading.Event()

        def slow(cid, memory, swap, quota, *_):
            steps.append((memory, quota))
            started.set()
            time.sleep(.05)

        with patch.object(budget, 'apply', side_effect=slow), \
                patch.object(worker, 'call', side_effect=lambda c: steps.append(c['mode']) or {'ok': True}):
            worker.tune({'op': 'set_tuning', 'mode': 'minimal', 'fps': 1})
            started.wait(5)
            worker.tune({'op': 'set_tuning', 'mode': 'cpu-render', 'fps': 15})
            worker.parking.join(5)
        self.assertEqual(steps[-2:], [(budget.FULL_MEMORY, budget.UNLIMITED), 'cpu-render'])


if __name__ == '__main__':
    unittest.main()
