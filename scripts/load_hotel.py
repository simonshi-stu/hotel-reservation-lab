"""Multi-process load test: several API server processes share ONE SQLite file.

This is the deployment shape that breaks naive code: a load balancer sends
retries of the same request to different processes, and an in-process lock
protects nothing. Scenarios:

1. Last rooms: hundreds of guests want the same night; 25% of them double-submit
   the same Idempotency-Key to a different instance at the same moment.
2. Retry storm: one request is retried hundreds of times across all instances.
3. Channel storm: OTA messages (NEW / MODIFY / CANCEL) duplicated and shuffled,
   delivered to random instances; early messages get 425 and are redelivered.
4. Night audit: every instance runs no-show processing at the same time.

Clients retry 409 IN_PROGRESS / 503 with jittered backoff and the SAME key; channel
messages that get 425 go back to the end of the queue, as a real channel redelivers.
Synthetic data only; servers bind to 127.0.0.1 and stop when the script ends.

    python scripts/load_hotel.py
    python scripts/load_hotel.py --instances 4 --guests 600 --concurrency 64
"""
import argparse
from contextlib import closing
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
API_KEY = 'load-test-local-key'
START = date(2026, 12, 7)
TZ = timezone(timedelta(hours=8))
RETRYABLE = {('IDEMPOTENCY_IN_PROGRESS', 409), ('OUT_OF_ORDER', 425), ('DATABASE_BUSY', 503)}


def scenario():
    week = json.loads((ROOT / 'data' / 'week.json').read_text(encoding='utf-8'))
    counts = {'standard': 20, 'deluxe': 8, 'family': 6, 'suite': 4}
    beds = {'standard': 'twin', 'deluxe': 'king', 'family': 'twin', 'suite': 'king'}
    types = {t['code']: t for t in week['room_types']}
    days = [(START + timedelta(days=i)).isoformat() for i in range(14)]
    rooms = [{'room_id': f'{code[:3].upper()}{i:02}', 'room_type': code, 'bed_type': beds[code],
              'fixed_bed_places': 2, 'blocked_dates': []}
             for code, n in counts.items() for i in range(n)]
    return {'schema_version': 1, 'data_origin': 'synthetic load test', 'horizon_start': days[0],
            'horizon_end': (START + timedelta(days=14)).isoformat(), 'cot_age_limit': week['cot_age_limit'],
            'room_types': [types[c] for c in counts], 'rooms': rooms,
            'daily_resources': [{'date': d, 'cots': 10, 'extra_beds': 10} for d in days],
            'allowed_upgrades': week['allowed_upgrades'], 'daily_rates': [], 'protection': [], 'requests': []}


def read_only(db):
    # sqlite3's own context manager only commits; close explicitly so Windows can delete the file.
    return closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True))


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.latencies, self.statuses, self.retries = [], Counter(), 0

    def add(self, seconds, status):
        with self.lock:
            self.latencies.append(seconds)
            self.statuses[status] += 1

    def summary(self, elapsed):
        values = sorted(self.latencies)

        def pct(p):
            return round(values[min(len(values) - 1, int(p * len(values)))] * 1000, 1) if values else None

        return {'requests': len(values), 'seconds': round(elapsed, 2),
                'throughput_rps': round(len(values) / elapsed, 1) if elapsed else None,
                'p50_ms': pct(.5), 'p95_ms': pct(.95), 'p99_ms': pct(.99),
                'status_counts': {str(k): v for k, v in sorted(self.statuses.items())}, 'client_retries': self.retries}


class Client:
    def __init__(self, ports, stats):
        self.ports, self.stats = ports, stats
        self.local = threading.local()

    def _connection(self, port):
        cache = getattr(self.local, 'connections', None)
        if cache is None:
            cache = self.local.connections = {}
        if port not in cache:
            cache[port] = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
        return cache[port]

    def call(self, method, path, body=None, key=None, port=None, now=None, max_attempts=60):
        """Send with retries. Each retry may land on a different instance, like behind a load balancer."""
        delay = 0.02
        for attempt in range(max_attempts):
            target = port if port is not None else random.choice(self.ports)
            headers = {'X-API-Key': API_KEY, 'Content-Type': 'application/json'}
            if key:
                headers['Idempotency-Key'] = key
            if now:
                headers['X-Simulated-Now'] = now.isoformat()
            payload = json.dumps(body or {}).encode() if method in ('POST', 'PUT') else None
            connection = self._connection(target)
            started = time.perf_counter()
            try:
                connection.request(method, path, payload, headers)
                response = connection.getresponse()
                data = json.loads(response.read() or b'null')
            except (ConnectionError, http.client.HTTPException, OSError):
                connection.close()
                self.local.connections.pop(target, None)  # reconnect on the next attempt
                time.sleep(delay)
                continue
            self.stats.add(time.perf_counter() - started, response.status)
            code = data.get('error', {}).get('code') if isinstance(data, dict) else None
            if (code, response.status) not in RETRYABLE or attempt == max_attempts - 1:
                return response.status, data
            with self.stats.lock:
                self.stats.retries += 1
            hinted = float(response.getheader('Retry-After') or 0)
            time.sleep(min(hinted, 1.0) * random.uniform(0.05, 0.3) + random.uniform(0, delay))
            delay = min(delay * 2, 0.5)
            port = None  # retries go back through the "load balancer"
        return response.status, data


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def start_servers(folder, count):
    scenario_path = Path(folder) / 'scenario.json'
    scenario_path.write_text(json.dumps(scenario()), encoding='utf-8')
    env = {**os.environ, 'HOTEL_API_KEY': API_KEY}
    processes, ports = [], []
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    for _ in range(count):
        port = free_port()
        processes.append(subprocess.Popen(
            [sys.executable, '-m', 'hotel_api.server', '--db', str(Path(folder) / 'hotel.db'),
             '--scenario', str(scenario_path), '--mode', 'upgrade', '--port', str(port), '--allow-simulated-clock'],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags))
        ports.append(port)
    deadline = time.monotonic() + 30
    for process, port in zip(processes, ports):
        while True:
            try:
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
                connection.request('GET', '/health')
                if connection.getresponse().status == 200:
                    connection.close()
                    break
            except OSError:
                pass
            if process.poll() is not None or time.monotonic() > deadline:
                for p in processes:
                    p.kill()
                raise RuntimeError('server instance did not start')
            time.sleep(0.1)
    return processes, ports


def stay(start, nights, room_type='standard', bed='twin'):
    return {'check_in': (START + timedelta(days=start)).isoformat(),
            'check_out': (START + timedelta(days=start + nights)).isoformat(),
            'requested_type': room_type, 'accepted_bed_types': [bed], 'adults': 2}


def last_rooms(args, ports, db):
    stats = Stats()
    client = Client(ports, stats)
    rng = random.Random(args.seed)
    plans = []
    for i in range(args.guests):
        body = stay(3, rng.choice([1, 1, 2]), rng.choice(['standard', 'standard', 'deluxe']),
                    rng.choice(['twin', 'king']))
        body['allow_upgrade'] = rng.random() < 0.5
        key = f'guest-{i:05}-{args.seed}'
        plans.append((key, body, None))
        if rng.random() < 0.25:  # double submit to a different instance at the same moment
            plans.append((key, body, rng.choice(ports)))
    rng.shuffle(plans)
    started = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as pool:
        results = list(pool.map(lambda p: (p[0], client.call('POST', '/bookings', p[1], p[0], port=p[2])), plans))
    elapsed = time.perf_counter() - started
    by_key = {}
    for key, (status, body) in results:
        outcome = (status, body.get('request_id') if status == 201 else body['error']['code'])
        assert by_key.setdefault(key, outcome) == outcome, f'key {key} got two different answers'
    booked = sum(1 for status, _ in by_key.values() if status == 201)
    with read_only(db) as c:
        stored = c.execute("SELECT COUNT(*) FROM bookings WHERE status='BOOKED'").fetchone()[0]
        night = (START + timedelta(days=3)).isoformat()
        occupied = c.execute('SELECT COUNT(*) FROM active_room_nights WHERE night=?', (night,)).fetchone()[0]
    assert booked == stored, 'HTTP successes and stored bookings differ'
    assert occupied <= 38, 'more room-nights than rooms'
    reasons = Counter(code for status, code in by_key.values() if status != 201)
    return {'scenario': '抢最后几间房（多实例 + 双击）', 'guests': args.guests, 'requests_planned': len(plans),
            'booked': booked, 'rejected': dict(reasons), 'rooms_occupied_on_peak_night': occupied,
            **stats.summary(elapsed)}


def retry_storm(args, ports, db):
    stats = Stats()
    client = Client(ports, stats)
    body = stay(10, 1)
    started = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as pool:
        results = list(pool.map(lambda i: client.call('POST', '/bookings', body, 'storm-key-000001'), range(args.storm)))
    elapsed = time.perf_counter() - started
    ids = {body.get('request_id') for status, body in results if status == 201}
    assert len(ids) == 1 and all(status == 201 for status, _ in results), 'retry storm created duplicates or errors'
    with read_only(db) as c:
        nights = c.execute('SELECT COUNT(*) FROM active_room_nights WHERE request_id=?', (ids.pop(),)).fetchone()[0]
    assert nights == 1
    return {'scenario': '重试风暴（同一个键）', 'same_request_sent': args.storm, 'distinct_bookings': 1,
            **stats.summary(elapsed)}


def channel_storm(args, ports, db):
    stats = Stats()
    client = Client(ports, stats)
    rng = random.Random(args.seed + 1)
    for day in range(14):
        status, _ = client.call('PUT', '/channels/OTA/allotments',
                                {'night': (START + timedelta(days=day)).isoformat(), 'allotment': 6})
        assert status == 200, 'allotment setup failed'
    messages, expected = [], {}
    for i in range(args.reservations):
        ext = f'R{i:04}'
        start = rng.randrange(0, 11)
        first = stay(start, 1)
        second = stay(min(start + 1, 12), 2)
        chain = [('NEW', 1, first), ('MODIFY', 2, second)]
        if rng.random() < 0.3:
            chain.append(('CANCEL', 3, None))
        for kind, revision, body in chain:
            item = {'message_id': f'{ext}-{revision}', 'external_id': ext, 'revision': revision, 'kind': kind}
            if body:
                item['stay'] = body
            messages += [item] * rng.randint(2, 4)  # the channel redelivers
        expected[ext] = chain[-1]
    rng.shuffle(messages)
    # A real channel does not block on a 425: it puts the message back in its outbound queue
    # and redelivers later. Blocking retries would let early MODIFY/CANCEL messages occupy
    # every worker while the NEW they wait for is stuck behind them in the queue.
    pending, lock, results = list(messages), threading.Lock(), []

    def worker(_):
        while True:
            with lock:
                if not pending:
                    return
                item = pending.pop()
            status, body = client.call('POST', '/channels/OTA/messages', item, max_attempts=3)
            if status == 425:
                with stats.lock:
                    stats.retries += 1
                with lock:
                    pending.insert(0, item)
                time.sleep(random.uniform(0.01, 0.05))
                continue
            with lock:
                results.append((item, (status, body)))

    started = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(worker, range(args.concurrency)))
    elapsed = time.perf_counter() - started
    assert len(results) == len(messages)
    outcomes = Counter()
    for item, (status, body) in results:
        assert status == 200, (status, body)
        if not body['replayed']:
            outcomes[body['outcome']] += 1
    with read_only(db) as c:
        c.row_factory = sqlite3.Row
        final = {r['external_id']: dict(r) for r in c.execute("SELECT * FROM channel_reservations WHERE channel='OTA'")}
        sold = c.execute("SELECT SUM(sold), SUM(allotment) FROM channel_allotments WHERE channel='OTA'").fetchone()
    converged = kept_original = 0
    for ext, (kind, revision, _) in expected.items():
        row = final[ext]
        # Every reservation ends at the revision of its last message, whatever the arrival order.
        if row['status'] == 'ACTIVE':
            assert kind == 'MODIFY' and row['revision'] in (1, 2), (ext, row)
            if row['revision'] == 1:  # MODIFY found no room/allotment: guest kept the original stay
                kept_original += 1
            converged += 1
        elif row['status'] == 'CANCELLED':
            assert kind == 'CANCEL' and row['revision'] == 3, (ext, row)
            converged += 1
        else:  # REJECTED: no allotment/room for NEW; later messages acknowledged without effect
            assert row['revision'] == revision, (ext, row)
            converged += 1
    return {'scenario': 'OTA 消息风暴（重复 + 乱序）', 'reservations': args.reservations,
            'messages_delivered': len(messages), 'applied_outcomes': dict(sorted(outcomes.items())),
            'converged_to_last_revision': converged, 'modify_rejected_kept_original': kept_original,
            'allotment_sold': sold[0], 'allotment_total': sold[1],
            **stats.summary(elapsed)}


def night_audit(args, ports, db):
    stats = Stats()
    client = Client(ports, stats)
    business_date = START + timedelta(days=3)
    now = datetime.combine(business_date + timedelta(days=1), datetime.min.time(), TZ).replace(hour=7)
    with read_only(db) as c:
        before = c.execute("SELECT COUNT(*) FROM folio_entries WHERE kind='NO_SHOW_FEE'").fetchone()[0]
    started = time.perf_counter()
    with ThreadPoolExecutor(len(ports)) as pool:
        results = list(pool.map(lambda port: client.call('POST', '/night-audit/no-shows',
                                                          {'business_date': business_date.isoformat()},
                                                          port=port, now=now), ports))
    elapsed = time.perf_counter() - started
    charged = sum(body['charged'] for _, body in results)
    with read_only(db) as c:
        fees = c.execute("SELECT COUNT(*) FROM folio_entries WHERE kind='NO_SHOW_FEE'").fetchone()[0] - before
    assert charged == fees, 'reported and stored no-show fees differ'
    return {'scenario': '夜审：所有实例同时跑 no-show', 'instances': len(ports), 'no_shows_charged': charged,
            'per_instance': [body['charged'] for _, body in results], **stats.summary(elapsed)}


def main(argv=None):
    parser = argparse.ArgumentParser(description='multi-process hotel API load test (synthetic)')
    parser.add_argument('--instances', type=int, default=3)
    parser.add_argument('--guests', type=int, default=300)
    parser.add_argument('--storm', type=int, default=300)
    parser.add_argument('--reservations', type=int, default=60)
    parser.add_argument('--concurrency', type=int, default=48)
    parser.add_argument('--seed', type=int, default=20261214)
    parser.add_argument('--output')
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix='hotel-load-', ignore_cleanup_errors=True) as folder:
        processes, ports = start_servers(folder, args.instances)
        db = (Path(folder) / 'hotel.db').as_posix()
        try:
            results = [last_rooms(args, ports, db), retry_storm(args, ports, db),
                       channel_storm(args, ports, db), night_audit(args, ports, db)]
            status, audit = Client(ports, Stats()).call('GET', '/audit')
            assert status == 200 and audit['healthy'], audit
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
    report = {'settings': {k: v for k, v in vars(args).items() if k != 'output'},
              'python': sys.version.split()[0], 'platform': sys.platform, 'scenarios': results,
              'audit_healthy': audit['healthy'], 'audit_issue_count': audit['issue_count']}
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        Path(args.output).write_text(text + '\n', encoding='utf-8')
    print('\n压测通过：没有重复占房，同一个键只订一次，渠道订单都停在最后一个版本，每个 no-show 只收一次费，审计健康。')


if __name__ == '__main__':
    main()
