"""Operations a real front desk and channel manager need on top of booking/cancel.

Everything here runs inside SQLite write transactions (BEGIN IMMEDIATE), so the
same file can be shared by several server processes. Each operation is safe to
retry with the same key:

- modify_dates: cancel old stay + book new stay atomically; failure keeps the old stay.
- cancel_with_fee: tiered cancellation fee recorded with the cancellation.
- check_in / process_no_shows: night audit charges the first night and releases the stay.
- channel_message: OTA pushes (NEW / MODIFY / CANCEL) that arrive duplicated and out of order.
- idempotency keys: generic HTTP Idempotency-Key records with an IN_PROGRESS state.

All data is synthetic. Fees and rules are simulation parameters, not hotel policy.
"""
from dataclasses import replace
from datetime import date, datetime, time as clock_time, timedelta, timezone
import hashlib
import json
import time

from .scenario import parse_requests
from .sqlite_store import (BookingNotFound, DataIntegrityError, IdempotencyConflict, InvalidBookingState,
                           SQLiteHotel, canonical, digest)

HOTEL_TZ = timezone(timedelta(hours=8))  # Asia/Shanghai has no daylight saving time
CHECK_IN_TIME = clock_time(14, 0)
NO_SHOW_CUTOFF = clock_time(6, 0)       # next morning; night audit may run after this
IDEMPOTENCY_LEASE_SECONDS = 30
IDEMPOTENCY_RETENTION_SECONDS = 24 * 3600


class ModificationRejected(InvalidBookingState):
    """The new dates cannot be booked; the original stay was kept unchanged."""


class ChannelManaged(InvalidBookingState):
    """Channel bookings change only through channel messages."""


class OutOfOrder(RuntimeError):
    """A MODIFY/CANCEL arrived before its NEW. Not recorded; the channel should redeliver later."""


class IdempotencyInProgress(RuntimeError):
    def __init__(self, retry_after):
        super().__init__('the same Idempotency-Key is still being processed')
        self.retry_after = retry_after


class NotYetAllowed(InvalidBookingState):
    """The business clock has not reached the time this action is allowed."""


def hotel_time(value):
    if value.tzinfo is None:
        raise ValueError('business time must be timezone-aware')
    return value.astimezone(HOTEL_TZ)


def cancellation_fee(first_night_cents, check_in_day, now):
    """>=72h before 14:00 on arrival day: free; >=24h: 50% of first night; later: 100%."""
    hours = (datetime.combine(check_in_day, CHECK_IN_TIME, HOTEL_TZ) - hotel_time(now)).total_seconds() / 3600
    if hours >= 72:
        return 0, 'free:>=72h'
    if hours >= 24:
        return first_night_cents // 2, '50%_first_night:24-72h'
    return first_night_cents, '100%_first_night:<24h'


class HotelOperations(SQLiteHotel):
    def __init__(self, path, timeout_ms=5000, begin_retry_seconds=10.0):
        super().__init__(path, timeout_ms)
        self.begin_retry_seconds = begin_retry_seconds

    # ------------------------------------------------------------ helpers

    def _booking(self, connection, request_id):
        row = self._fetch(connection, request_id)
        return row, json.loads(row['request_json']), json.loads(row['decision_json'])

    @staticmethod
    def _request_from(document):
        return parse_requests({'requests': [document]})[0]

    def _first_night_rate(self, connection, decision):
        config, _ = self._configuration(connection)
        night = decision['nights'][0]
        typ = decision['assigned_type']
        for rate in config['daily_rates']:
            if rate['room_type'] == typ and rate['date'] == night:
                return rate['rate_cents']
        return next(t['base_rate_cents'] for t in config['room_types'] if t['code'] == typ)

    def _channel_of(self, connection, request_id):
        return connection.execute('SELECT * FROM channel_reservations WHERE request_id=?', (request_id,)).fetchone()

    def _stay_event(self, connection, request_id):
        row = connection.execute('SELECT kind FROM stay_events WHERE request_id=?', (request_id,)).fetchone()
        return row['kind'] if row else None

    def _fee(self, connection, request_id, kind):
        row = connection.execute('SELECT * FROM folio_entries WHERE request_id=? AND kind=?', (request_id, kind)).fetchone()
        return dict(row) if row else None

    def _with_extras(self, connection, record):
        key = record['request_id']
        record = dict(record)
        record['stay_event'] = self._stay_event(connection, key)
        record['fees'] = [dict(r) for r in connection.execute(
            'SELECT kind,amount_cents,basis,business_time FROM folio_entries WHERE request_id=? ORDER BY kind', (key,))]
        link = connection.execute('SELECT to_request_id FROM booking_links WHERE from_request_id=?', (key,)).fetchone()
        record['replaced_by'] = link['to_request_id'] if link else None
        return record

    def describe(self, request_id):
        with self.read_snapshot() as connection:
            return self._with_extras(connection, self._public(self._fetch(connection, request_id)))

    # ------------------------------------------------------------ guest-facing changes

    def modify_dates(self, request_id, link_key, check_in, check_out, now):
        """Change dates. Old stay is released and the new one booked in ONE transaction.

        If the new dates cannot be booked the transaction rolls back and the guest keeps
        the original room; a naive "cancel, then try to book" would lose it.
        """
        now = hotel_time(now)
        fingerprint = digest(canonical({'request_id': request_id, 'check_in': check_in.isoformat(),
                                        'check_out': check_out.isoformat()}))
        with self.transaction() as connection:
            link = connection.execute('SELECT * FROM booking_links WHERE link_key=?', (link_key,)).fetchone()
            if link is not None:
                if link['request_sha256'] != fingerprint:
                    raise IdempotencyConflict('modification key already used for a different change')
                return self._with_extras(connection, self._public(self._fetch(connection, link['to_request_id'])))
            row, document, _ = self._booking(connection, request_id)
            if row['status'] != 'BOOKED':
                raise InvalidBookingState('only a BOOKED reservation can change dates')
            if self._channel_of(connection, request_id) is not None:
                raise ChannelManaged('channel bookings change through the channel')
            if self._stay_event(connection, request_id) is not None:
                raise InvalidBookingState('guest already checked in or was marked no-show')
            if date.fromisoformat(document['check_in']) <= now.date():
                raise InvalidBookingState('arrival day has started; change at the front desk instead')
            new_id = f"{request_id.split('~')[0]}~{hashlib.sha256(link_key.encode()).hexdigest()[:10]}"
            new_request = replace(self._request_from(document), request_id=new_id,
                                  check_in=check_in, check_out=check_out)
            self._cancel_in(connection, request_id)
            booked = self._reserve_in(connection, new_request)
            if booked['status'] != 'BOOKED':
                # Raising rolls back the cancellation AND the rejected record.
                raise ModificationRejected(','.join(booked['original_decision']['rejection_reasons']))
            connection.execute('INSERT INTO booking_links(link_key,request_sha256,kind,from_request_id,to_request_id) '
                               "VALUES(?,?,'MODIFY',?,?)", (link_key, fingerprint, request_id, new_id))
            return self._with_extras(connection, booked)

    def cancel_with_fee(self, request_id, now):
        now = hotel_time(now)
        with self.transaction() as connection:
            row, _, decision = self._booking(connection, request_id)
            if row['status'] == 'CANCELLED':
                return self._with_extras(connection, self._public(row))  # retry: same fee, charged once
            if row['status'] != 'BOOKED':
                raise InvalidBookingState('only a BOOKED reservation can be cancelled')
            if self._channel_of(connection, request_id) is not None:
                raise ChannelManaged('channel bookings are cancelled through the channel')
            if self._stay_event(connection, request_id) is not None:
                raise InvalidBookingState('guest already checked in; use check-out instead')
            amount, basis = cancellation_fee(self._first_night_rate(connection, decision),
                                             date.fromisoformat(decision['nights'][0]), now)
            self._cancel_in(connection, request_id)
            connection.execute("INSERT INTO folio_entries VALUES(?,'CANCELLATION_FEE',?,?,?)",
                               (request_id, amount, basis, now.isoformat()))
            return self._with_extras(connection, self._public(self._fetch(connection, request_id)))

    def check_in(self, request_id, now):
        now = hotel_time(now)
        with self.transaction() as connection:
            row, _, decision = self._booking(connection, request_id)
            event = self._stay_event(connection, request_id)
            if event == 'CHECKED_IN':
                return self._with_extras(connection, self._public(row))
            if row['status'] != 'BOOKED' or event is not None:
                raise InvalidBookingState('only an active booking can check in')
            arrival = date.fromisoformat(decision['nights'][0])
            cutoff = datetime.combine(arrival + timedelta(days=1), NO_SHOW_CUTOFF, HOTEL_TZ)
            if now.date() < arrival:
                raise NotYetAllowed('too early: check-in opens on the arrival day')
            if now >= cutoff:
                raise InvalidBookingState('arrival window closed; booking is due for no-show processing')
            connection.execute("INSERT INTO stay_events VALUES(?,'CHECKED_IN',?)", (request_id, now.isoformat()))
            return self._with_extras(connection, self._public(row))

    def process_no_shows(self, business_date, now, batch_limit=200):
        """Night audit. Small transaction per booking, so a crash mid-run loses nothing and a re-run is safe."""
        now = hotel_time(now)
        if now < datetime.combine(business_date + timedelta(days=1), NO_SHOW_CUTOFF, HOTEL_TZ):
            raise NotYetAllowed('no-show processing opens at 06:00 the next morning')
        with self.read_snapshot() as connection:
            candidates = [r['request_id'] for r in connection.execute(
                "SELECT b.request_id,b.decision_json FROM bookings b LEFT JOIN stay_events s USING(request_id) "
                "WHERE b.status='BOOKED' AND s.request_id IS NULL ORDER BY b.request_id")
                if json.loads(r['decision_json'])['nights'][0] == business_date.isoformat()][:batch_limit]
        charged = 0
        for request_id in candidates:
            with self.transaction() as connection:
                row, _, decision = self._booking(connection, request_id)
                # Re-check inside the write transaction: the guest may have checked in meanwhile,
                # or another night-audit process may have handled this booking already.
                if row['status'] != 'BOOKED' or self._stay_event(connection, request_id) is not None:
                    continue
                amount = self._first_night_rate(connection, decision)
                channel = self._channel_of(connection, request_id)
                if channel is not None:
                    self._release_allotment(connection, channel['channel'], decision['nights'])
                    connection.execute("UPDATE channel_reservations SET status='CANCELLED' WHERE channel=? AND external_id=?",
                                       (channel['channel'], channel['external_id']))
                self._cancel_in(connection, request_id)
                connection.execute("INSERT INTO stay_events VALUES(?,'NO_SHOW',?)", (request_id, now.isoformat()))
                connection.execute("INSERT INTO folio_entries VALUES(?,'NO_SHOW_FEE',?,?,?)",
                                   (request_id, amount, '100%_first_night:no_show', now.isoformat()))
                charged += 1
        return {'business_date': business_date.isoformat(), 'candidates': len(candidates), 'charged': charged,
                'skipped': len(candidates) - charged}

    # ------------------------------------------------------------ channel manager

    def set_allotment(self, channel, night, allotment):
        with self.transaction() as connection:
            config, _ = self._configuration(connection)
            start, end = date.fromisoformat(config['horizon_start']), date.fromisoformat(config['horizon_end'])
            if not start <= night < end:
                raise ValueError('night outside inventory horizon')
            if type(allotment) is not int or allotment < 0:
                raise ValueError('allotment must be a non-negative integer')
            connection.execute('INSERT INTO channel_allotments(channel,night,allotment) VALUES(?,?,?) '
                               'ON CONFLICT(channel,night) DO UPDATE SET allotment=excluded.allotment',
                               (channel, night.isoformat(), allotment))
            row = connection.execute('SELECT * FROM channel_allotments WHERE channel=? AND night=?',
                                     (channel, night.isoformat())).fetchone()
            return dict(row)

    def allotments(self, channel):
        with self.read_snapshot() as connection:
            return [dict(r) for r in connection.execute(
                'SELECT night,allotment,sold FROM channel_allotments WHERE channel=? ORDER BY night', (channel,))]

    @staticmethod
    def _allotment_free(connection, channel, nights):
        # Read under the write lock held by BEGIN IMMEDIATE, so it cannot change before
        # the conditional UPDATE below. On PostgreSQL lock the rows (FOR UPDATE) first.
        for night in nights:
            row = connection.execute('SELECT allotment,sold FROM channel_allotments WHERE channel=? AND night=?',
                                     (channel, night)).fetchone()
            if row is None or row['sold'] >= row['allotment']:
                return False
        return True

    @staticmethod
    def _consume_allotment(connection, channel, nights):
        for night in nights:
            cursor = connection.execute('UPDATE channel_allotments SET sold=sold+1 WHERE channel=? AND night=? '
                                        'AND sold+1<=allotment', (channel, night))
            if cursor.rowcount != 1:
                raise DataIntegrityError('channel allotment changed under the write lock')

    @staticmethod
    def _release_allotment(connection, channel, nights):
        for night in nights:
            cursor = connection.execute('UPDATE channel_allotments SET sold=sold-1 WHERE channel=? AND night=? AND sold>=1',
                                        (channel, night))
            if cursor.rowcount != 1:
                raise DataIntegrityError('channel allotment would underflow')

    def channel_message(self, message):
        """Apply one OTA push. Same message_id twice returns the first outcome.

        Revisions order the messages of one reservation: anything at or below the
        applied revision is stale and acknowledged without effect. A MODIFY/CANCEL
        for a reservation we have never seen raises OutOfOrder and is NOT recorded,
        so the channel's redelivery is processed normally after the NEW arrives.
        """
        channel, message_id = message['channel'], message['message_id']
        external_id, revision, kind = message['external_id'], message['revision'], message['kind']
        if kind not in ('NEW', 'MODIFY', 'CANCEL') or type(revision) is not int or revision < 1:
            raise ValueError('invalid channel message')
        payload = digest(canonical(message))
        with self.transaction() as connection:
            old = connection.execute('SELECT * FROM channel_messages WHERE channel=? AND message_id=?',
                                     (channel, message_id)).fetchone()
            if old is not None:
                if old['payload_sha256'] != payload:
                    raise IdempotencyConflict('message ID reused with different content')
                return self._message_result(connection, old['outcome'], channel, external_id, replayed=True)
            res = connection.execute('SELECT * FROM channel_reservations WHERE channel=? AND external_id=?',
                                     (channel, external_id)).fetchone()
            if res is None and kind != 'NEW':
                raise OutOfOrder('reservation not seen yet; redeliver later')
            if res is not None and revision <= res['revision']:
                outcome = 'STALE_REVISION'
            elif kind == 'NEW' and res is not None:
                outcome = 'DUPLICATE_NEW'
            elif kind == 'NEW':
                outcome = self._channel_book(connection, channel, external_id, revision, message['stay'], None)
            elif kind == 'MODIFY':
                outcome = self._channel_modify(connection, res, revision, message['stay'])
            else:
                outcome = self._channel_cancel(connection, res, revision)
            connection.execute('INSERT INTO channel_messages(channel,message_id,external_id,revision,kind,payload_sha256,outcome) '
                               'VALUES(?,?,?,?,?,?,?)', (channel, message_id, external_id, revision, kind, payload, outcome))
            return self._message_result(connection, outcome, channel, external_id, replayed=False)

    def _message_result(self, connection, outcome, channel, external_id, replayed):
        res = connection.execute('SELECT * FROM channel_reservations WHERE channel=? AND external_id=?',
                                 (channel, external_id)).fetchone()
        return {'outcome': outcome, 'replayed': replayed,
                'reservation': dict(res) if res else None}

    def _channel_request(self, channel, external_id, revision, stay):
        document = dict(stay)
        document['request_id'] = f'{channel}.{external_id}.r{revision}'
        return self._request_from(document)

    def _channel_book(self, connection, channel, external_id, revision, stay, existing):
        request = self._channel_request(channel, external_id, revision, stay)
        nights = [(request.check_in + timedelta(days=i)).isoformat()
                  for i in range((request.check_out - request.check_in).days)]
        if not self._allotment_free(connection, channel, nights):
            outcome, status, request_id = 'ALLOTMENT_EXHAUSTED', 'REJECTED', None
        else:
            booked = self._reserve_in(connection, request)
            if booked['status'] == 'BOOKED':
                self._consume_allotment(connection, channel, nights)
                outcome, status, request_id = 'BOOKED', 'ACTIVE', request.request_id
            else:
                outcome, status, request_id = 'REJECTED_NO_ROOM', 'REJECTED', request.request_id
        if existing is None:
            connection.execute('INSERT INTO channel_reservations VALUES(?,?,?,?,?)',
                               (channel, external_id, revision, request_id, status))
        return outcome

    def _channel_modify(self, connection, res, revision, stay):
        if res['status'] != 'ACTIVE':
            connection.execute('UPDATE channel_reservations SET revision=? WHERE channel=? AND external_id=?',
                               (revision, res['channel'], res['external_id']))
            return 'IGNORED_NOT_ACTIVE'
        old_id = res['request_id']
        _, _, decision = self._booking(connection, old_id)
        if self._stay_event(connection, old_id) is not None:
            return 'REJECTED_ALREADY_ARRIVED'
        connection.execute('SAVEPOINT channel_modify')
        self._release_allotment(connection, res['channel'], decision['nights'])
        self._cancel_in(connection, old_id)
        request = self._channel_request(res['channel'], res['external_id'], revision, stay)
        nights = [(request.check_in + timedelta(days=i)).isoformat()
                  for i in range((request.check_out - request.check_in).days)]
        booked = None
        if self._allotment_free(connection, res['channel'], nights):
            booked = self._reserve_in(connection, request)
        if booked is None or booked['status'] != 'BOOKED':
            # Undo the release and cancellation: the guest keeps the current booking.
            connection.execute('ROLLBACK TO channel_modify')
            connection.execute('RELEASE channel_modify')
            return 'MODIFY_REJECTED_KEPT_ORIGINAL'
        self._consume_allotment(connection, res['channel'], nights)
        connection.execute('RELEASE channel_modify')
        connection.execute('UPDATE channel_reservations SET revision=?,request_id=? WHERE channel=? AND external_id=?',
                           (revision, request.request_id, res['channel'], res['external_id']))
        return 'MODIFIED'

    def _channel_cancel(self, connection, res, revision):
        if res['status'] == 'ACTIVE':
            if self._stay_event(connection, res['request_id']) == 'CHECKED_IN':
                return 'REJECTED_ALREADY_ARRIVED'
            _, _, decision = self._booking(connection, res['request_id'])
            self._release_allotment(connection, res['channel'], decision['nights'])
            self._cancel_in(connection, res['request_id'])
            outcome = 'CANCELLED'
        else:
            outcome = 'ALREADY_INACTIVE'
        connection.execute("UPDATE channel_reservations SET revision=?,status=CASE WHEN status='ACTIVE' THEN 'CANCELLED' "
                           "ELSE status END WHERE channel=? AND external_id=?",
                           (revision, res['channel'], res['external_id']))
        return outcome

    # ------------------------------------------------------------ HTTP idempotency keys

    def idempotency_begin(self, key, scope, request_hash, now_epoch=None):
        """Claim a key before doing the work.

        Returns ('PROCEED', None) when this caller should execute the operation, or
        ('REPLAY', (status, body)) with the stored response. Raises IdempotencyConflict when
        the key was used for a different request, IdempotencyInProgress while another
        caller holds an unexpired lease. An expired lease is taken over: the operations
        themselves are idempotent, so running them again cannot double-book.
        """
        now = int(time.time()) if now_epoch is None else now_epoch
        with self.transaction() as connection:
            row = connection.execute('SELECT * FROM idempotency_keys WHERE idempotency_key=?', (key,)).fetchone()
            if row is not None and row['created_at'] < now - IDEMPOTENCY_RETENTION_SECONDS:
                connection.execute('DELETE FROM idempotency_keys WHERE idempotency_key=?', (key,))
                row = None
            if row is None:
                connection.execute("INSERT INTO idempotency_keys(idempotency_key,scope,request_sha256,status,locked_until,created_at) "
                                   "VALUES(?,?,?,'IN_PROGRESS',?,?)", (key, scope, request_hash, now + IDEMPOTENCY_LEASE_SECONDS, now))
                return 'PROCEED', None
            if row['scope'] != scope or row['request_sha256'] != request_hash:
                raise IdempotencyConflict('Idempotency-Key reused for a different request')
            if row['status'] == 'COMPLETED':
                return 'REPLAY', (row['response_status'], json.loads(row['response_json']))
            if row['locked_until'] > now:
                raise IdempotencyInProgress(max(1, row['locked_until'] - now))
            connection.execute('UPDATE idempotency_keys SET locked_until=? WHERE idempotency_key=?',
                               (now + IDEMPOTENCY_LEASE_SECONDS, key))
            return 'PROCEED', None

    def idempotency_complete(self, key, status, body):
        with self.transaction() as connection:
            connection.execute("UPDATE idempotency_keys SET status='COMPLETED',response_status=?,response_json=? "
                               "WHERE idempotency_key=? AND status='IN_PROGRESS'", (status, canonical(body), key))

    def idempotency_abandon(self, key):
        """Transient failure (busy, crash before a result): let the next retry run it again."""
        with self.transaction() as connection:
            connection.execute("DELETE FROM idempotency_keys WHERE idempotency_key=? AND status='IN_PROGRESS'", (key,))

    def idempotency_purge(self, now_epoch=None, limit=1000):
        now = int(time.time()) if now_epoch is None else now_epoch
        with self.transaction() as connection:
            cursor = connection.execute(
                'DELETE FROM idempotency_keys WHERE idempotency_key IN (SELECT idempotency_key FROM idempotency_keys '
                'WHERE created_at<? LIMIT ?)', (now - IDEMPOTENCY_RETENTION_SECONDS, limit))
            return cursor.rowcount
