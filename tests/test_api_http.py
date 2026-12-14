"""HTTP API: Idempotency-Key semantics, multi-instance safety and operation endpoints."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from hotel_api.server import HotelApiServer, build_server
from hotel_sim.operations import HotelOperations
from hotel_sim.sqlite_store import DatabaseBusy
from test_operations import DAY, at, configuration, message, stay

KEY = 'local-test-api-key'


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'api.db'
        self.servers = []
        self.server = self.start()

    def start(self, simulated=True):
        server = build_server(self.db, configuration(), 'strict', 0, KEY, allow_simulated_clock=simulated)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def call(self, method, path, body=None, key=None, server=None, now=None, api_key=KEY):
        server = server or self.server
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=30)
        headers = {'X-API-Key': api_key}
        if key:
            headers['Idempotency-Key'] = key
        if now:
            headers['X-Simulated-Now'] = now.isoformat()
        payload = None
        if method in ('POST', 'PUT'):
            payload = json.dumps(body or {}).encode()
            headers['Content-Type'] = 'application/json'
        connection.request(method, path, payload, headers)
        response = connection.getresponse()
        data = json.loads(response.read() or b'null')
        result = response.status, data, dict(response.getheaders())
        connection.close()
        return result

    def book(self, key, start=0, end=1, **extra):
        return self.call('POST', '/bookings', stay(start, end, **extra), key)

    def test_health_auth_and_key_required(self):
        self.assertEqual(self.call('GET', '/health', api_key='')[0], 200)
        self.assertEqual(self.call('GET', '/audit', api_key='wrong')[0], 401)
        status, body, _ = self.call('POST', '/bookings', stay(0, 1))
        self.assertEqual((status, body['error']['code']), (400, 'IDEMPOTENCY_KEY_REQUIRED'))

    def test_replay_and_key_reuse(self):
        status, first, _ = self.book('guest-key-0001')
        self.assertEqual(status, 201)
        status, again, headers = self.book('guest-key-0001')
        self.assertEqual((status, again), (201, first))
        self.assertEqual(headers.get('Idempotent-Replayed'), 'true')
        status, body, _ = self.book('guest-key-0001', 1, 2)
        self.assertEqual((status, body['error']['code']), (422, 'IDEMPOTENCY_KEY_REUSED'))
        self.assertEqual(self.book('guest-key-0002')[0], 201)
        status, body, _ = self.book('guest-key-0003')  # both rooms taken for night 0
        self.assertEqual((status, body['error']['code']), (409, 'NO_AVAILABILITY'))
        self.assertEqual(self.book('guest-key-0003')[:2], (status, body))  # business answer is replayed too

    def test_duplicate_while_processing_gets_409_with_retry_after(self):
        ops = self.server.ops
        original, started = ops.reserve, threading.Event()

        def slow(request):
            started.set()
            time.sleep(0.6)
            return original(request)

        ops.reserve = slow
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.book, 'slow-key-0001')
            self.assertTrue(started.wait(5))
            status, body, headers = self.book('slow-key-0001')
            self.assertEqual((status, body['error']['code']), (409, 'IDEMPOTENCY_IN_PROGRESS'))
            self.assertGreaterEqual(int(headers['Retry-After']), 1)
            self.assertEqual(first.result()[0], 201)
        ops.reserve = original
        self.assertEqual(self.book('slow-key-0001')[2].get('Idempotent-Replayed'), 'true')

    def test_transient_failure_releases_key_for_retry(self):
        ops = self.server.ops
        original = ops.reserve
        ops.reserve = lambda request: (_ for _ in ()).throw(DatabaseBusy())
        status, body, headers = self.book('busy-key-0001')
        self.assertEqual((status, body['error']['code'], headers['Retry-After']), (503, 'DATABASE_BUSY', '1'))
        ops.reserve = original
        self.assertEqual(self.book('busy-key-0001')[0], 201)

    def test_same_key_sent_to_two_instances_books_once(self):
        other = self.start()
        barrier = threading.Barrier(12)

        def send(i):
            barrier.wait(timeout=10)
            server = self.server if i % 2 else other
            for _ in range(40):  # client retries IN_PROGRESS with backoff
                status, body, headers = self.call('POST', '/bookings', stay(2, 3), 'shared-key-001', server)
                if status != 409 or body['error']['code'] != 'IDEMPOTENCY_IN_PROGRESS':
                    return status, body.get('request_id')
                time.sleep(0.05)
            return status, None

        with ThreadPoolExecutor(12) as pool:
            results = set(pool.map(send, range(12)))
        self.assertEqual(len(results), 1)
        self.assertEqual(next(iter(results))[0], 201)
        with HotelOperations(self.db).read_snapshot() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM bookings").fetchone()[0], 1)

    def test_operations_over_http_with_simulated_clock(self):
        booking = self.book('ops-key-00001', 1, 3)[1]['request_id']
        status, moved, _ = self.call('POST', f'/bookings/{booking}/modify',
                                     {'check_in': '2026-12-09', 'check_out': '2026-12-11'}, 'ops-key-00002',
                                     now=at(-3))
        self.assertEqual(status, 200)
        new_id = moved['request_id']
        status, body, _ = self.call('POST', f'/bookings/{new_id}/check-in', {}, 'ops-key-00003', now=at(0))
        self.assertEqual((status, body['error']['code']), (409, 'NOT_YET_ALLOWED'))
        status, cancelled, _ = self.call('POST', f'/bookings/{new_id}/cancel', {}, 'ops-key-00004', now=at(1, 9))
        self.assertEqual(cancelled['fees'][0]['amount_cents'], 10000)  # 50%: 29h before 14:00 on 12-09
        self.book('ops-key-00005', 0, 1)
        status, result, _ = self.call('POST', '/night-audit/no-shows', {'business_date': DAY.isoformat()}, now=at(1, 7))
        self.assertEqual((status, result['charged']), (200, 1))
        self.assertTrue(self.call('GET', '/audit')[1]['healthy'])

    def test_simulated_clock_must_be_enabled(self):
        strict = self.start(simulated=False)
        status, body, _ = self.call('POST', '/night-audit/no-shows', {'business_date': DAY.isoformat()},
                                    server=strict, now=at(1, 7))
        self.assertEqual((status, body['error']['code']), (400, 'SIMULATED_CLOCK_DISABLED'))

    def test_channel_endpoints(self):
        for d in ('2026-12-07', '2026-12-08'):
            self.assertEqual(self.call('PUT', '/channels/OTA/allotments', {'night': d, 'allotment': 1})[0], 200)
        early = message('Z1', 2, 'MODIFY', 1, 2)
        early.pop('channel')
        status, body, headers = self.call('POST', '/channels/OTA/messages', early)
        self.assertEqual((status, body['error']['code'], headers['Retry-After']), (425, 'OUT_OF_ORDER', '1'))
        new = message('Z1', 1, 'NEW', 0, 1)
        new.pop('channel')
        self.assertEqual(self.call('POST', '/channels/OTA/messages', new)[1]['outcome'], 'BOOKED')
        self.assertEqual(self.call('POST', '/channels/OTA/messages', early)[1]['outcome'], 'MODIFIED')
        allotments = self.call('GET', '/channels/OTA/allotments')[1]['allotments']
        self.assertEqual([a['sold'] for a in allotments], [0, 1])


if __name__ == '__main__':
    unittest.main()
