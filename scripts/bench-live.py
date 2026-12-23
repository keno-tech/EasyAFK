"""Measure one already running dashboard client. Collect no session data or frames."""
import argparse
import json
import statistics
import time
import urllib.request

parser = argparse.ArgumentParser()
parser.add_argument('place', type=int)
parser.add_argument('--port', type=int, default=8765)
parser.add_argument('--samples', type=int, default=46)
parser.add_argument('--client', help='Dashboard name, for example "Client 01"')
args = parser.parse_args()
if args.samples < 2:
    parser.error('at least two samples are required')
url = f'http://127.0.0.1:{args.port}'
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def sample():
    req = urllib.request.Request(url + '/api', b'{"op":"list"}',
                                 {'Origin': url, 'Content-Type': 'application/json', 'X-Tonic': '1'})
    with http.open(req, timeout=15) as response:
        clients = json.load(response)['clients']
    targets = [c for c in clients if not c['demo'] and (not args.client or c['name'] == args.client)]
    if len(targets) != 1:
        raise SystemExit('Select one live client with --client.')
    client = targets[0]
    if client.get('state') != 'in_game' or client.get('place_id') != args.place:
        raise SystemExit('Client outside requested place. Discarding samples.')
    return client


first = sample()
rows = []
keys = ('container_kib', 'working_kib', 'rss_kib', 'cpu_usec', 'clock_ns', 'peak_kib')
for i in range(args.samples):
    if i:
        time.sleep(1)
    c = sample()
    if any(c.get(k) != first.get(k) for k in ('id', 'mode', 'fps', 'parked')):
        raise SystemExit('Client or mode changed. Discarding samples.')
    if not all(isinstance(c.get(k), int) for k in keys):
        raise SystemExit('Missing cgroup v2 metrics. Check the dashboard version.')
    rows.append(c)
print(first['mode'], first['fps'], 'FPS target,', 'parked,' if first.get('parked') else 'full budget,', len(rows), 'in-game samples')
print('Longest gap in server traffic (s)', max(r.get('quiet_s', 0) for r in rows))
for key in keys[:3]:
    values = [r[key] / 1024 for r in rows]
    print(key, 'MiB min/median/max', *(round(f(values), 2) for f in (min, statistics.median, max)))
cpu = rows[-1]['cpu_usec'] - rows[0]['cpu_usec']
duration = rows[-1]['clock_ns'] - rows[0]['clock_ns']
print('Average CPU (% of one core)', round(cpu * 100000 / duration, 2))
print('Peak since launch (MiB)', round(rows[-1]['peak_kib'] / 1024, 2))
