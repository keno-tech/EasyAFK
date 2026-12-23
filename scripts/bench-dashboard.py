"""Local latency benchmark for a fresh ten-worker --demo on port 8766."""
import http.client
import json
import statistics
import time

conn = http.client.HTTPConnection('127.0.0.1', 8766, timeout=15)


def call(op, **args):
    conn.request('POST', '/api', json.dumps(dict(op=op, **args)),
                 {'Origin': 'http://127.0.0.1:8766', 'Content-Type': 'application/json', 'X-Tonic': '1'})
    response = conn.getresponse()
    if response.getheader("Content-Type") == "image/jpeg":
        assert response.read().startswith(b"\xff\xd8\xff")
        return
    data = json.load(response)
    assert response.status == 200 and 'error' not in data
    return data


clients = call('list')['clients']
assert len(clients) == 10 and all(c['demo'] for c in clients)
cid = clients[0]['id']
assert clients[0]['mode'] == 'cpu-render'
for op, params in [('send_mouse', dict(id=cid, action='move', x=80, y=80)),
                   ('frame', dict(id=cid)), ('list', {})]:
    call(op, **params)
    samples = []
    for _ in range(100):
        start = time.perf_counter_ns()
        call(op, **params)
        samples.append((time.perf_counter_ns() - start) / 1e6)
    print(f'{op} median {statistics.median(samples):.3f} ms, p95 {sorted(samples)[94]:.3f} ms', flush=True)
