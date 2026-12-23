"""Exercise dashboard launch gates and input handling without Docker or a credential."""
import os
from pathlib import Path
import pty
import select
import sys
import tempfile
import termios
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import bridge
import launch


class LaunchTests(unittest.TestCase):
    def test_capacity(self):
        for report in ('3071 4 0 4096 1024', '4096 4 7 4096 1024',
                       '4096 4 0 16384 1024', '4096 4 0 4096 999'):
            with patch.object(launch, 'docker', return_value=report), self.assertRaises(SystemExit):
                launch.capacity('image')
        with patch.object(launch, 'docker', return_value='3072 4 1 4096 1024'):
            launch.capacity('image')

    def test_cached_generation(self):
        import json
        with tempfile.TemporaryDirectory() as tmp, patch.object(launch, 'fingerprint', return_value='key'):
            state = Path(tmp) / 'state'
            volume = 'tonic-install-' + 'a' * 32
            state.write_text(json.dumps(dict(key='key', created=launch.time.time(),
                                             volume=volume, digest='b' * 64)))
            with patch.object(launch, 'docker', return_value='b' * 64) as run:
                self.assertEqual(launch.prepare('image', state), volume)
                self.assertIn('none', run.call_args.args)
                self.assertIn(f'type=volume,src={volume},dst=/shared,readonly', run.call_args.args)
            with patch.object(launch, 'docker', return_value='wrong'), \
                    patch.object(launch.sp, 'run', side_effect=RuntimeError('new build required')), \
                    self.assertRaises(RuntimeError):
                launch.prepare('image', state)

    def test_join_does_not_override_manual_or_other_place(self):
        for place, fps, outcome in [(456, 5, 'other'), (123, 15, 'joined'), (123, 5, 'joined')]:
            c = dict(state='in_game', place_id=place, mode='cpu-render', fps=fps)
            with patch.object(bridge, 'request', side_effect=[c, {'ok': True}]) as call:
                self.assertEqual(bridge.await_join(123), outcome)
                if place == 123 and fps == 5:
                    call.assert_called_with({'op': 'set_tuning', 'mode': 'minimal', 'fps': 1})
                else:
                    self.assertEqual(call.call_count, 1)

    def test_windows_launcher_recognizes_the_dashboard(self):
        root = Path(__file__).resolve().parents[1]
        title = (root / 'dashboard/index.html').read_text().split('<title>')[1].split('</title>')[0]
        launcher = (root / 'windows/Program.cs').read_text()
        # The launcher waits for this title. It can also open the older pinned build.
        for name in (title, 'Tonic clients'):
            self.assertIn(f'"<title>{name}</title>"', launcher)

    def test_a_session_has_no_time_limit(self):
        command = launch.RUN[launch.RUN.index("exec "):]
        self.assertTrue(command.startswith("exec /shared/runtime "), command)
        self.assertIn(" --run 0 ", command)

    def test_long_hidden_paste(self):
        master, slave = pty.openpty()
        original = termios.tcgetattr(slave)
        data = b'x' * 3000
        def submit(*args, **kwargs):
            self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
            threading.Thread(target=os.write, args=(master, data + b'\n'), daemon=True).start()
        try:
            with os.fdopen(slave, 'rb', closefd=False) as stream, patch.object(sys, 'stdin', stream), \
                    patch('builtins.print', side_effect=[None, None]) as output:
                output.side_effect = lambda *args, **kw: submit() if args else None
                self.assertEqual(launch.read_session(), data.decode())
            self.assertEqual(termios.tcgetattr(slave), original)
            self.assertFalse(select.select([master], [], [], 0)[0])
        finally:
            os.close(master)
            os.close(slave)


if __name__ == '__main__':
    unittest.main()
