#!/usr/bin/env python3
"""
test_marketplace_scope.py -- VEBA reads are about the caller's own account.

GET /veba/listings, /veba/listings/<uid> and /veba/booking-requests took the
account from the query string (?account_root=). For a customer it now always
comes from the session, whatever the query names, and direction=all (every
account's requests) is refused. Staff may still name a client. My Listings in
the console asks for scope=owner, which returns the caller's own listings in
every status, so paused and archived ones can be reactivated / unarchived.

The real routes run through Flask; sign-in and the database are faked, and
the test reads the SQL parameters each route would have sent.

Run:  python tests/test_marketplace_scope.py      (or with pytest)
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import globals as gl  # noqa: E402
from endpoints import marketplace as mp  # noqa: E402

CUSTOMER = ('customer_tracker', 'client', 'CLIENT-A',
            ['can_browse_asset_listings', 'can_view_booking'])
STAFF = ('admin', 'inhouse', 'ENGINE', ['can_browse_asset_listings', 'can_view_booking'])


class _Cursor:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((' '.join(sql.split()), tuple(params or ())))

    def fetchall(self):
        return []

    def fetchone(self):
        return None


class _Conn:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self, **kwargs):
        return _Cursor(self.log)

    def close(self):
        pass


def _get(who, url):
    log, saved = [], (gl._extract_account_uid, gl._get_user_permissions, mp._open_conn)
    gl._extract_account_uid = lambda: 'LOGIN-1'
    gl._get_user_permissions = lambda uid: who
    mp._open_conn = lambda: _Conn(log)
    app = Flask(__name__)
    app.register_blueprint(mp.marketplace_bp)
    try:
        resp = app.test_client().get(url)
    finally:
        gl._extract_account_uid, gl._get_user_permissions, mp._open_conn = saved
    return resp.status_code, log


def test_my_listings_are_the_customers_own_in_every_status():
    status, log = _get(CUSTOMER, '/veba/listings?scope=owner')
    assert status == 200
    sql, params = log[0]
    assert 'WHERE account_root = %s' in sql and 'status' not in sql.split('WHERE')[1]
    assert params == ('CLIENT-A',)


def test_a_customer_cannot_read_another_accounts_listings():
    for url in ('/veba/listings?scope=owner&account_root=CLIENT-B',
                '/veba/listings?scope=tenant&account_root=CLIENT-B',
                '/veba/listings/L-1?account_root=CLIENT-B'):
        status, log = _get(CUSTOMER, url)
        assert status in (200, 404), (url, status)
        assert all('CLIENT-B' not in params for _, params in log), (url, log)
        assert any('CLIENT-A' in params for _, params in log), (url, log)


def test_a_customer_cannot_read_another_accounts_booking_requests():
    for direction in ('incoming', 'outgoing', 'both'):
        status, log = _get(CUSTOMER, '/veba/booking-requests?direction=%s'
                                     '&account_root=CLIENT-B' % direction)
        assert status == 200
        assert all('CLIENT-B' not in p for _, p in log) and 'CLIENT-A' in log[0][1]


def test_every_accounts_booking_requests_are_refused_to_customers():
    status, log = _get(CUSTOMER, '/veba/booking-requests?direction=all')
    assert status == 403 and log == []


def test_staff_may_still_name_a_client():
    status, log = _get(STAFF, '/veba/listings?scope=owner&account_root=CLIENT-B')
    assert status == 200 and log[0][1] == ('CLIENT-B',)
    status, log = _get(STAFF, '/veba/booking-requests?direction=all')
    assert status == 200


def test_the_public_marketplace_is_unchanged():
    status, log = _get(CUSTOMER, '/veba/listings')
    sql, params = log[0]
    assert status == 200 and "status = 'active' AND visibility = 'public'" in sql
    assert params == ()


if __name__ == '__main__':
    passed = failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            try:
                fn()
                passed += 1
                print('  ok    ' + name)
            except Exception as error:      # noqa: BLE001
                failed += 1
                print(f'  FAIL  {name}: {error.__class__.__name__}: {error}')
    print(f'\n  {passed} passed, {failed} failed')
    sys.exit(1 if failed else 0)
