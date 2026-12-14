"""Real-world operations: date changes, fees, no-shows, channel pushes, idempotency keys."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta
import random
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hotel_sim import sqlite_store
from hotel_sim.operations import (HOTEL_TZ, ChannelManaged, HotelOperations, IdempotencyInProgress,
                                  ModificationRejected, NotYetAllowed, OutOfOrder, cancellation_fee)
from hotel_sim.sqlite_schema import V1_STATEMENTS
from hotel_sim.sqlite_store import IdempotencyConflict, InvalidBookingState
from test_allocation import DAY, DAYS, TYPES, req

RATE = 20000


def configuration(rooms=('S1', 'S2')):
    return {'horizon_start': DAY.isoformat(), 'horizon_end': (DAY + timedelta(days=4)).isoformat(),
            'room_types': [asdict(t) for t in TYPES],
            'rooms': [{'room_id': r, 'room_type': 'S', 'bed_type': 'king', 'fixed_bed_places': 2, 'blocked_dates': []}
                      for r in rooms],
            'daily_resources': [{'date': d.isoformat(), 'cots': 2, 'extra_beds': 2} for d in DAYS],
            'allowed_upgrades': {'S': ['D', 'F'], 'D': ['F']},
            'daily_rates': [{'room_type': 'S', 'date': d.isoformat(), 'rate_cents': RATE} for d in DAYS],
            'protection': [], 'cot_age_limit': 2}


def at(day_offset, hour=12, minute=0):
    return datetime.combine(DAY + timedelta(days=day_offset), datetime.min.time(), HOTEL_TZ).replace(hour=hour, minute=minute)


def stay(start, end, **extra):
    document = {'check_in': (DAY + timedelta(days=start)).isoformat(),
                'check_out': (DAY + timedelta(days=end)).isoformat(),
                'requested_type': 'S', 'accepted_bed_types': ['king'], 'adults': 2}
    document.update(extra)
    return document


def message(external_id, revision, kind, start=0, end=1, channel='OTA', message_id=None):
    body = {'channel': channel, 'message_id': message_id or f'{external_id}-r{revision}-{kind}',
            'external_id': external_id, 'revision': revision, 'kind': kind}
    if kind != 'CANCEL':
        body['stay'] = stay(start, end)
    return body


class OperationsBase(unittest.TestCase):
    rooms = ('S1', 'S2')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'hotel.db'
        self.config = configuration(self.rooms)
        self.ops = HotelOperations(self.path)
        self.ops.initialize(self.config, 'strict')

    def healthy(self):
        report = self.ops.reconcile()
        self.assertTrue(report['healthy'], report['issues'])
        return report

    def count(self, sql, *args):
        with self.ops.read_snapshot() as c:
            return c.execute(sql, args).fetchone()[0]


class DateChangeTests(OperationsBase):
    def test_modify_moves_stay_atomically_and_is_idempotent(self):
        self.ops.reserve(req('G1', 1, 2))
        moved = self.ops.modify_dates('G1', 'change-001', DAY + timedelta(days=2), DAY + timedelta(days=4), at(-3))
        self.assertEqual(moved['status'], 'BOOKED')
        self.assertEqual(moved['original_decision']['nights'], [(DAY + timedelta(days=i)).isoformat() for i in (2, 3)])
        self.assertEqual(self.ops.describe('G1')['status'], 'CANCELLED')
        self.assertEqual(self.ops.describe('G1')['replaced_by'], moved['request_id'])
        again = self.ops.modify_dates('G1', 'change-001', DAY + timedelta(days=2), DAY + timedelta(days=4), at(-3))
        self.assertEqual(again['request_id'], moved['request_id'])
        with self.assertRaises(IdempotencyConflict):
            self.ops.modify_dates('G1', 'change-001', DAY + timedelta(days=3), DAY + timedelta(days=4), at(-3))
        self.healthy()

    def test_failed_change_keeps_original_room(self):
        self.ops.reserve(req('A', 0, 1))
        self.ops.reserve(req('B', 2, 3))
        self.ops.reserve(req('C', 0, 4))  # the only other room is full for the whole horizon
        before = self.count('SELECT COUNT(*) FROM bookings')
        with self.assertRaises(ModificationRejected):
            self.ops.modify_dates('A', 'change-002', DAY + timedelta(days=1), DAY + timedelta(days=3), at(-3))
        self.assertEqual(self.ops.describe('A')['status'], 'BOOKED')
        self.assertEqual(self.count('SELECT COUNT(*) FROM bookings'), before)  # no stray REJECTED record
        self.assertEqual(self.count('SELECT COUNT(*) FROM booking_links'), 0)
        self.healthy()

    def test_change_refused_once_arrival_day_starts(self):
        self.ops.reserve(req('A', 1, 2))
        with self.assertRaises(InvalidBookingState):
            self.ops.modify_dates('A', 'change-003', DAY + timedelta(days=2), DAY + timedelta(days=3), at(1, 9))

    def test_concurrent_identical_changes_create_one_new_booking(self):
        self.ops.reserve(req('A', 0, 1))
        barrier = threading.Barrier(8)

        def change(_):
            barrier.wait(timeout=10)
            return HotelOperations(self.path).modify_dates('A', 'change-004', DAY + timedelta(days=1),
                                                           DAY + timedelta(days=2), at(-3))['request_id']

        with ThreadPoolExecutor(8) as pool:
            ids = set(pool.map(change, range(8)))
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM bookings WHERE status='BOOKED'"), 1)
        self.healthy()


class FeeAndNightAuditTests(OperationsBase):
    def test_cancellation_fee_tiers(self):
        arrival = DAY
        self.assertEqual(cancellation_fee(RATE, arrival, at(-4)), (0, 'free:>=72h'))
        self.assertEqual(cancellation_fee(RATE, arrival, at(-2)), (RATE // 2, '50%_first_night:24-72h'))
        self.assertEqual(cancellation_fee(RATE, arrival, at(0, 9)), (RATE, '100%_first_night:<24h'))
        # 72h boundary is measured to 14:00 on arrival day, in hotel time
        self.assertEqual(cancellation_fee(RATE, arrival, at(-3, 14))[0], 0)
        self.assertEqual(cancellation_fee(RATE, arrival, at(-3, 14, 1))[0], RATE // 2)

    def test_cancel_with_fee_charges_once(self):
        self.ops.reserve(req('A', 0, 2))
        first = self.ops.cancel_with_fee('A', at(-1))
        self.assertEqual(first['fees'][0]['amount_cents'], RATE // 2)
        self.assertEqual(self.ops.cancel_with_fee('A', at(0)), first)  # retry later: same fee, not re-evaluated
        self.assertEqual(self.count('SELECT COUNT(*) FROM folio_entries'), 1)
        self.healthy()

    def test_check_in_window(self):
        self.ops.reserve(req('A', 1, 2))
        with self.assertRaises(NotYetAllowed):
            self.ops.check_in('A', at(0, 20))
        checked = self.ops.check_in('A', at(1, 15))
        self.assertEqual(checked['stay_event'], 'CHECKED_IN')
        self.assertEqual(self.ops.check_in('A', at(1, 16)), checked)
        with self.assertRaises(InvalidBookingState):
            self.ops.cancel_with_fee('A', at(1, 17))

    def test_no_show_charges_first_night_and_releases_the_rest(self):
        self.ops.reserve(req('ARRIVED', 0, 3))
        self.ops.reserve(req('NO-SHOW', 0, 3))
        self.ops.check_in('ARRIVED', at(0, 15))
        with self.assertRaises(NotYetAllowed):
            self.ops.process_no_shows(DAY, at(1, 5, 59))
        result = self.ops.process_no_shows(DAY, at(1, 6))
        self.assertEqual((result['candidates'], result['charged']), (1, 1))
        noshow = self.ops.describe('NO-SHOW')
        self.assertEqual((noshow['status'], noshow['stay_event']), ('CANCELLED', 'NO_SHOW'))
        self.assertEqual(noshow['fees'], [{'kind': 'NO_SHOW_FEE', 'amount_cents': RATE, 'basis': '100%_first_night:no_show',
                                           'business_time': at(1, 6).isoformat()}])
        self.assertEqual(self.ops.reserve(req('WALK-IN', 1, 3))['status'], 'BOOKED')  # released nights resold
        self.assertEqual(self.ops.process_no_shows(DAY, at(1, 7))['charged'], 0)
        self.healthy()

    def test_parallel_night_audits_charge_each_no_show_once(self):
        for i in range(2):
            self.ops.reserve(req(f'N{i}', 0, 1))
        barrier = threading.Barrier(4)

        def run(_):
            barrier.wait(timeout=10)
            return HotelOperations(self.path).process_no_shows(DAY, at(1, 8))['charged']

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(run, range(4))), 2)
        self.assertEqual(self.count("SELECT COUNT(*) FROM folio_entries WHERE kind='NO_SHOW_FEE'"), 2)
        self.healthy()


class ChannelTests(OperationsBase):
    def setUp(self):
        super().setUp()
        for d in DAYS:
            self.ops.set_allotment('OTA', d, 1)

    def test_allotment_caps_channel_sales_and_duplicates_replay(self):
        first = self.ops.channel_message(message('X1', 1, 'NEW'))
        self.assertEqual(first['outcome'], 'BOOKED')
        self.assertTrue(self.ops.channel_message(message('X1', 1, 'NEW'))['replayed'])
        changed = message('X1', 1, 'NEW', 0, 2)
        with self.assertRaises(IdempotencyConflict):
            self.ops.channel_message(changed)
        # A second reservation hits the stop-sell even though a physical room is free.
        self.assertEqual(self.ops.channel_message(message('X2', 1, 'NEW'))['outcome'], 'ALLOTMENT_EXHAUSTED')
        self.assertEqual(self.ops.reserve(req('DIRECT', 0, 1))['status'], 'BOOKED')
        self.assertEqual(self.ops.allotments('OTA')[0]['sold'], 1)
        self.healthy()

    def test_out_of_order_and_stale_revisions(self):
        with self.assertRaises(OutOfOrder):
            self.ops.channel_message(message('X1', 2, 'MODIFY', 1, 2))
        self.assertEqual(self.count('SELECT COUNT(*) FROM channel_messages'), 0)  # not recorded, redelivery works
        self.ops.channel_message(message('X1', 1, 'NEW', 0, 1))
        self.assertEqual(self.ops.channel_message(message('X1', 2, 'MODIFY', 1, 2))['outcome'], 'MODIFIED')
        late = message('X1', 2, 'MODIFY', 3, 4, message_id='X1-r2-late-copy')
        self.assertEqual(self.ops.channel_message(late)['outcome'], 'STALE_REVISION')
        self.assertEqual([a['sold'] for a in self.ops.allotments('OTA')], [0, 1, 0, 0])
        cancelled = self.ops.channel_message(message('X1', 3, 'CANCEL'))
        self.assertEqual((cancelled['outcome'], cancelled['reservation']['status']), ('CANCELLED', 'CANCELLED'))
        self.assertEqual(self.ops.channel_message(message('X1', 2, 'MODIFY', 0, 1, message_id='m-old'))['outcome'],
                         'STALE_REVISION')
        self.assertEqual([a['sold'] for a in self.ops.allotments('OTA')], [0, 0, 0, 0])
        self.healthy()

    def test_rejected_channel_modification_keeps_original(self):
        self.ops.channel_message(message('X1', 1, 'NEW', 0, 1))
        self.ops.reserve(req('D1', 2, 3))
        self.ops.reserve(req('D2', 2, 3))  # night 2 physically full
        result = self.ops.channel_message(message('X1', 2, 'MODIFY', 2, 3))
        self.assertEqual(result['outcome'], 'MODIFY_REJECTED_KEPT_ORIGINAL')
        self.assertEqual(result['reservation']['request_id'], 'OTA.X1.r1')
        self.assertEqual(self.ops.describe('OTA.X1.r1')['status'], 'BOOKED')
        self.healthy()

    def test_channel_bookings_cannot_be_changed_directly(self):
        self.ops.channel_message(message('X1', 1, 'NEW', 1, 2))
        with self.assertRaises(ChannelManaged):
            self.ops.cancel_with_fee('OTA.X1.r1', at(-3))
        with self.assertRaises(ChannelManaged):
            self.ops.modify_dates('OTA.X1.r1', 'k-1', DAY, DAY + timedelta(days=1), at(-3))

    def test_shuffled_duplicated_storm_converges_to_last_revision(self):
        for d in DAYS:
            self.ops.set_allotment('OTA', d, 2)
        rng = random.Random(7)
        expected, messages = {}, []
        for i in range(6):
            ext = f'S{i}'
            start = i % 3
            messages += [message(ext, 1, 'NEW', start, start + 1), message(ext, 2, 'MODIFY', start, start + 1)]
            if i % 2:
                messages.append(message(ext, 3, 'CANCEL'))
                expected[ext] = 'CANCELLED'
            else:
                expected[ext] = 'ACTIVE'
        messages = [m for m in messages for _ in range(rng.randint(2, 4))]
        rng.shuffle(messages)
        lock, pending = threading.Lock(), list(messages)

        def worker(_):
            ops = HotelOperations(self.path)
            while True:
                with lock:
                    if not pending:
                        return
                    item = pending.pop()
                try:
                    ops.channel_message(item)
                except OutOfOrder:
                    with lock:
                        pending.insert(0, item)  # channel redelivers later

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(worker, range(4)))
        with self.ops.read_snapshot() as c:
            final = {r['external_id']: (r['status'], r['revision']) for r in c.execute('SELECT * FROM channel_reservations')}
        for ext, status in expected.items():
            self.assertEqual(final[ext][0], status, ext)
            self.assertEqual(final[ext][1], 3 if status == 'CANCELLED' else 2, ext)
        self.healthy()


class IdempotencyKeyTests(OperationsBase):
    def test_lifecycle(self):
        ops = self.ops
        self.assertEqual(ops.idempotency_begin('key-1', 'POST /bookings', 'h1', 1000), ('PROCEED', None))
        with self.assertRaises(IdempotencyInProgress) as caught:
            ops.idempotency_begin('key-1', 'POST /bookings', 'h1', 1005)
        self.assertGreaterEqual(caught.exception.retry_after, 1)
        with self.assertRaises(IdempotencyConflict):
            ops.idempotency_begin('key-1', 'POST /bookings', 'other', 1005)
        ops.idempotency_complete('key-1', 201, {'ok': True})
        self.assertEqual(ops.idempotency_begin('key-1', 'POST /bookings', 'h1', 1006), ('REPLAY', (201, {'ok': True})))

    def test_expired_lease_is_taken_over_and_abandon_releases(self):
        ops = self.ops
        ops.idempotency_begin('key-2', 's', 'h', 1000)
        self.assertEqual(ops.idempotency_begin('key-2', 's', 'h', 1000 + 31), ('PROCEED', None))  # first worker crashed
        ops.idempotency_abandon('key-2')
        self.assertEqual(ops.idempotency_begin('key-2', 's', 'h', 1100), ('PROCEED', None))

    def test_purge_old_keys(self):
        self.ops.idempotency_begin('old-key', 's', 'h', 1000)
        self.ops.idempotency_complete('old-key', 200, {})
        self.assertEqual(self.ops.idempotency_purge(1000 + 24 * 3600 + 1), 1)


class UpgradeTests(unittest.TestCase):
    def test_v1_file_upgrades_in_place(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'old.db'
            with mock.patch.object(sqlite_store, 'STATEMENTS', V1_STATEMENTS), mock.patch.object(sqlite_store, 'VERSION', 1):
                old = sqlite_store.SQLiteHotel(path)
                old.initialize(configuration(), 'strict')
                old.reserve(req('LEGACY', 0, 2))
            ops = HotelOperations(path)
            result = ops.initialize(configuration(), 'strict')
            self.assertEqual(result['schema_version'], 2)
            self.assertEqual(ops.describe('LEGACY')['status'], 'BOOKED')
            self.assertEqual(ops.cancel_with_fee('LEGACY', at(-5))['fees'][0]['amount_cents'], 0)
            self.assertTrue(ops.reconcile()['healthy'])


if __name__ == '__main__':
    unittest.main()
