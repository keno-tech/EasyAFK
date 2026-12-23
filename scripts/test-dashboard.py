"""Exercise ten disposable demo clients on a running dashboard. Stops the last demo."""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

url = 'http://127.0.0.1:' + os.getenv('TEST_PORT', '8766')
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(op, expected=200, origin=url, token='1', **kw):
    req = urllib.request.Request(url + '/api', json.dumps(dict(op=op, **kw)).encode(),
                                 {'Origin': origin, 'Content-Type': 'application/json', 'X-Tonic': token})
    try:
        with http.open(req, timeout=20) as response:
            assert response.status == expected
            if response.headers.get_content_type().startswith("image/"):
                return response.read()
            return json.load(response)
    except urllib.error.HTTPError as e:
        assert e.code == expected, (e.code, expected)


def clients():
    return call('list')['clients']


call('list', 403, origin='https://example.org')
call('list', 403, token='')
call('list', 403, origin='http://localhost:8765')
workers = clients()
assert len(workers) == 10 and all(c['demo'] and c['rss_kib'] > 0 for c in workers)
assert all(c['container_kib'] >= c['working_kib'] > 0 for c in workers)
assert all(isinstance(c['cpu_pct'], (float, int)) and c['cpu_pct'] >= 0 for c in clients())
cid = workers[0]['id']
call('tune', 400, id=cid, mode='minimal', fps=0)
call('tune', 400, id=cid, mode='minimal', fps=61)
for c in workers:
    assert call('tune', id=c['id'], mode='minimal', fps=1)['ok']
assert all(c['mode'] == 'minimal' and c['fps'] == 1 for c in clients())
assert 'error' in call('frame', id=cid)
assert call('tune', id=cid, mode='cpu-render', fps=17)['ok']
for c in clients():
    assert (c['mode'], c['fps']) == (('cpu-render', 17) if c['id'] == cid else ('minimal', 1))
for _ in range(3):
    assert call('frame', id=cid).startswith(b'\xff\xd8\xff')
subprocess.run(['docker', 'exec', cid, 'sh', '-c',
                'test -z "$(ls /tmp/.local/share/tonic/profiles/test/screenshots)"'], check=True)
for down in [True, False]:
    assert call('send_key', id=cid, evdev_code=17, down=down)['ok']
assert call('send_key', id=cid, evdev_code=30, down=True, modifiers=1)['ok']
assert call('send_text', id=cid, text='h\u00e9llo \uc548\ub155', submit=True)['ok']
call('send_text', 400, id=cid, text='')
for action in ['move', 'button-down', 'button-up', 'wheel']:
    result = call('send_mouse', id=cid, action=action, x=640, y=360,
                  button=int(action.startswith('button')), wheel=int(action == 'wheel'))
    assert result.get('ok'), (action, result)
together = [c['id'] for c in workers]
everyone = {'ok': True, 'failed': [], 'behind': []}
assert call('tune', ids=together, mode='cpu-render', fps=5) == everyone
assert all((c['mode'], c['fps']) == ('cpu-render', 5) for c in clients())
for action in ['move', 'button-down', 'button-up']:
    result = call('send_mouse', ids=together, action=action, x=100, y=200,
                  button=int(action.startswith('button')), wheel=0)
    assert result['failed'] == [], (action, result)
for down in [True, False]:
    assert call('send_key', ids=together, evdev_code=17, down=down)['failed'] == []
assert call('send_text', ids=together, text='hi', submit=False)['failed'] == []
call('shutdown', 400, ids=together)
assert call('tune', ids=together, mode='minimal', fps=1) == everyone
assert call('tune', id=cid, mode='cpu-render', fps=17)['ok']
assert call('shutdown', id=workers[-1]['id'])['ok']
for _ in range(20):
    time.sleep(.2)
    if len(clients()) == 9:
        break
assert len(clients()) == 9 and call('frame', id=cid).startswith(b'\xff\xd8\xff')
print('Ten demo clients passed isolation, tuning, previews, input, synced input, shutdown and origin checks.')
