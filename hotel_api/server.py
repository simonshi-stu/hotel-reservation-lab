"""HTTP API for the hotel operations layer (Python standard library only).

Unlike hotel_demo (a single-process teaching UI), this server holds no in-process
lock: every write is a SQLite BEGIN IMMEDIATE transaction, so several server
processes may share one database file behind a load balancer.

Write endpoints require an Idempotency-Key header. The key is claimed in the
database before the work starts:
- same key + same request, finished      -> stored response replayed (Idempotent-Replayed: true)
- same key + same request, still running -> 409 IDEMPOTENCY_IN_PROGRESS + Retry-After
- same key + different request           -> 422 IDEMPOTENCY_KEY_REUSED
- transient failure (database busy)      -> key released, 503 + Retry-After; retry with the same key

    set HOTEL_API_KEY=local-only-key
    python -m hotel_api.server --db runs/hotel-api.db --port 8020

Synthetic data only. Loopback by default; no TLS, accounts or payment.
"""
import argparse
from datetime import date, datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote, urlsplit

from hotel_sim.operations import (ChannelManaged, HOTEL_TZ, HotelOperations, IdempotencyInProgress,
                                  ModificationRejected, NotYetAllowed, OutOfOrder)
from hotel_sim.scenario import load_scenario
from hotel_sim.sqlite_store import (BookingNotFound, DataIntegrityError, DatabaseBusy, IdempotencyConflict,
                                    InvalidBookingState, canonical, is_busy)

ROOT = Path(__file__).resolve().parent.parent
MAX_BODY = 64 * 1024
KEY_PATTERN = re.compile(r'[A-Za-z0-9_.:-]{8,100}')
ID_PATTERN = re.compile(r'[A-Za-z0-9_.~-]{1,120}')


class ApiError(Exception):
    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers or {}


def error_response(exc):
    """Map domain exceptions to (status, body, headers)."""
    if isinstance(exc, ApiError):
        return exc.status, {'error': {'code': exc.code, 'message': exc.message}}, exc.headers
    table = [
        (IdempotencyInProgress, 409, 'IDEMPOTENCY_IN_PROGRESS', '同一 Idempotency-Key 的请求还在处理，请稍后用同一个键重试'),
        (OutOfOrder, 425, 'OUT_OF_ORDER', '还没收到这笔订单的 NEW 消息，请稍后重发'),
        (DatabaseBusy, 503, 'DATABASE_BUSY', '数据库繁忙，请稍后用同一个键重试'),
        (BookingNotFound, 404, 'BOOKING_NOT_FOUND', '订单不存在'),
        (ModificationRejected, 409, 'MODIFICATION_REJECTED', '新日期没有可用房间，原订单保持不变'),
        (ChannelManaged, 409, 'CHANNEL_MANAGED', '渠道订单只能通过渠道消息修改或取消'),
        (NotYetAllowed, 409, 'NOT_YET_ALLOWED', '还没到允许操作的时间'),
        (InvalidBookingState, 409, 'INVALID_BOOKING_STATE', '订单当前状态不允许这个操作'),
        (IdempotencyConflict, 422, 'IDEMPOTENCY_KEY_REUSED', '同一个键不能用于不同内容的请求'),
        (DataIntegrityError, 500, 'DATA_INTEGRITY_ERROR', '数据核对未通过，已拒绝写入'),
        ((ValueError, KeyError, TypeError), 400, 'VALIDATION_ERROR', '请检查请求字段和日期格式'),
    ]
    if isinstance(exc, sqlite3.OperationalError) and is_busy(exc):
        exc = DatabaseBusy()
    for kinds, status, code, message in table:
        if isinstance(exc, kinds):
            headers = {}
            if isinstance(exc, IdempotencyInProgress):
                headers['Retry-After'] = str(exc.retry_after)
            elif status in (425, 503):
                headers['Retry-After'] = '1'
            return status, {'error': {'code': code, 'message': message}}, headers
    return 500, {'error': {'code': 'RESULT_UNCONFIRMED', 'message': '结果未确认，请用同一个键重试核对'}}, {}


class HotelApiServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, ops, api_key, allow_simulated_clock=False):
        if not api_key:
            raise ValueError('an API key is required')
        self.ops, self.api_key = ops, api_key.encode()
        self.allow_simulated_clock = allow_simulated_clock
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = 'HotelApi/0.1'
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        pass  # no bodies, keys or guest data in logs

    # -------------------------------------------------------- plumbing

    def _send(self, status, body, headers=None):
        payload = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(payload)))
        self.send_header('Cache-Control', 'no-store')
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _authorize(self):
        provided = (self.headers.get('X-API-Key') or '').encode()
        if not hmac.compare_digest(provided, self.server.api_key):
            raise ApiError(401, 'UNAUTHORIZED', 'API Key 不正确')

    def _body(self):
        length = self.headers.get('Content-Length')
        if length is None or not length.isdigit() or int(length) > MAX_BODY:
            self.close_connection = True  # unread bytes would corrupt the next request
            raise ApiError(413 if length and length.isdigit() else 411, 'BAD_LENGTH', '请求体缺少长度或过大')
        raw = self.rfile.read(int(length)) if int(length) else b'{}'
        try:
            body = json.loads(raw)
        except ValueError:
            raise ApiError(400, 'BAD_JSON', '请求体不是 JSON') from None
        if not isinstance(body, dict):
            raise ApiError(400, 'BAD_JSON', '请求体必须是 JSON 对象')
        return body

    def _now(self):
        simulated = self.headers.get('X-Simulated-Now')
        if simulated:
            if not self.server.allow_simulated_clock:
                raise ApiError(400, 'SIMULATED_CLOCK_DISABLED', '服务未开启模拟时钟')
            value = datetime.fromisoformat(simulated)
            if value.tzinfo is None:
                raise ApiError(400, 'VALIDATION_ERROR', '模拟时间必须带时区')
            return value
        return datetime.now(HOTEL_TZ)

    def _segments(self):
        path = urlsplit(self.path).path
        parts = [unquote(p) for p in path.strip('/').split('/') if p]
        for part in parts:
            if not ID_PATTERN.fullmatch(part):
                raise ApiError(404, 'NOT_FOUND', '路径不存在')
        return parts

    def _dispatch(self, method):
        try:
            if self.headers.get('Host', '').split(':')[0] not in ('127.0.0.1', 'localhost', '[::1]'):
                self.close_connection = True
                raise ApiError(403, 'UNTRUSTED_HOST', '只接受本机访问')
            # Read the body before anything can fail, so a keep-alive connection stays in sync.
            body = self._body() if method in ('POST', 'PUT') else {}
            parts = self._segments()
            if parts == ['health']:
                return self._send(200, {'status': 'ok', 'data_source': 'synthetic'})
            self._authorize()
            route = self._route(method, parts)
            if route is None:
                raise ApiError(404, 'NOT_FOUND', '路径不存在')
            handler, idempotent = route
            if not idempotent:
                status, result = handler(body)
                return self._send(status, result)
            return self._idempotent(method, parts, body, handler)
        except Exception as exc:  # every failure becomes a JSON error
            status, result, headers = error_response(exc)
            self._send(status, result, headers)

    def _idempotent(self, method, parts, body, handler):
        key = self.headers.get('Idempotency-Key', '')
        if not KEY_PATTERN.fullmatch(key):
            raise ApiError(400, 'IDEMPOTENCY_KEY_REQUIRED', '写请求必须带 8-100 位的 Idempotency-Key')
        scope = method + ' /' + '/'.join(parts)
        fingerprint = hashlib.sha256(canonical({'scope': scope, 'body': body}).encode()).hexdigest()
        ops = self.server.ops
        decision, stored = ops.idempotency_begin(key, scope, fingerprint)
        if decision == 'REPLAY':
            return self._send(stored[0], stored[1], {'Idempotent-Replayed': 'true'})
        try:
            status, result = handler(body, key)
        except Exception as exc:
            status, result, headers = error_response(exc)
            if status >= 500 or status == 425:
                ops.idempotency_abandon(key)  # transient: the retry must run the operation again
            else:
                ops.idempotency_complete(key, status, result)  # deterministic business answer
            return self._send(status, result, headers)
        ops.idempotency_complete(key, status, result)
        return self._send(status, result)

    # -------------------------------------------------------- routes

    def _route(self, method, parts):
        ops = self.server.ops
        if method == 'GET':
            if parts == ['audit']:
                return (lambda body: (200, ops.reconcile(1000))), False
            if len(parts) == 2 and parts[0] == 'bookings':
                return (lambda body: (200, ops.describe(parts[1]))), False
            if len(parts) == 3 and parts[0] == 'channels' and parts[2] == 'allotments':
                return (lambda body: (200, {'channel': parts[1], 'allotments': ops.allotments(parts[1])})), False
            return None
        if method == 'PUT' and len(parts) == 3 and parts[0] == 'channels' and parts[2] == 'allotments':
            return (lambda body: (200, ops.set_allotment(parts[1], date.fromisoformat(body['night']),
                                                         body['allotment']))), False
        if method != 'POST':
            return None
        if parts == ['bookings']:
            return self._create_booking, True
        if len(parts) == 3 and parts[0] == 'bookings':
            booking, action = parts[1], parts[2]
            if action == 'cancel':
                return (lambda body, key: (200, ops.cancel_with_fee(booking, self._now()))), True
            if action == 'modify':
                return (lambda body, key: (200, ops.modify_dates(booking, key, date.fromisoformat(body['check_in']),
                                                                date.fromisoformat(body['check_out']),
                                                                self._now()))), True
            if action == 'check-in':
                return (lambda body, key: (200, ops.check_in(booking, self._now()))), True
            return None
        if parts == ['night-audit', 'no-shows']:
            # Naturally idempotent (each booking is charged at most once), so no key is needed.
            return (lambda body: (200, ops.process_no_shows(date.fromisoformat(body['business_date']),
                                                            self._now()))), False
        if len(parts) == 3 and parts[0] == 'channels' and parts[2] == 'messages':
            # Channel messages carry their own message_id, which is the idempotency key.
            return (lambda body: (200, ops.channel_message({**body, 'channel': parts[1]}))), False
        return None

    def _create_booking(self, body, key):
        allowed = {'check_in', 'check_out', 'requested_type', 'accepted_bed_types', 'adults', 'child_ages',
                   'allow_upgrade', 'allow_extra_bed', 'max_upgrade_cost_cents'}
        if set(body) - allowed:
            raise ValueError('unknown booking field')
        # The booking ID is derived from the key, so a retry that reaches a different
        # server process (or arrives after the key record expired) maps to the same booking.
        document = {**body, 'request_id': 'B-' + hashlib.sha256(key.encode()).hexdigest()[:20]}
        request = self.server.ops._request_from(document)
        record = self.server.ops.reserve(request)
        return (201 if record['status'] == 'BOOKED' else 409), (
            record if record['status'] == 'BOOKED'
            else {'error': {'code': 'NO_AVAILABILITY', 'message': '没有满足条件的房间',
                            'reasons': record['original_decision']['rejection_reasons']}, 'booking': record})

    def do_GET(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')

    def do_PUT(self):
        self._dispatch('PUT')


def build_server(db, scenario, mode, port, api_key, allow_simulated_clock=False, host='127.0.0.1'):
    ops = HotelOperations(db)
    data = scenario if isinstance(scenario, dict) else load_scenario(scenario)[0]
    ops.initialize(data, mode)  # safe when several processes start at once
    return HotelApiServer((host, port), ops, api_key, allow_simulated_clock)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Hotel operations HTTP API (synthetic, loopback only)')
    parser.add_argument('--db', required=True)
    parser.add_argument('--scenario', default=str(ROOT / 'data' / 'week.json'))
    parser.add_argument('--mode', default='protected_upgrade', choices=('strict', 'upgrade', 'protected_upgrade'))
    parser.add_argument('--port', type=int, default=8020)
    parser.add_argument('--allow-simulated-clock', action='store_true',
                        help='accept X-Simulated-Now for demos and tests; never enable in production')
    args = parser.parse_args(argv)
    key = os.environ.get('HOTEL_API_KEY', '')
    server = build_server(args.db, args.scenario, args.mode, args.port, key, args.allow_simulated_clock)
    print(json.dumps({'listening': f'http://127.0.0.1:{server.server_address[1]}', 'db': str(Path(args.db).name)}),
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
