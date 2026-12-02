#!/usr/bin/env python3
"""
test_invoice_requests.py -- an invoice request is recorded, priced by the
server, for the caller's own client, and never claims an invoice was sent.

Runs the real functions against the real database INSIDE ONE TRANSACTION THAT
IS ALWAYS ROLLED BACK: migration 065's table and a test package in a currency
Mobile Money can't take are created in that transaction, so nothing persists
(and the migration need not be applied to run this).

Run:  python tests/test_invoice_requests.py
"""

import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

from config import DB_LINK  # noqa: E402
from endpoints import invoice_requests as ir  # noqa: E402

MIGRATION = os.path.join(ROOT, 'database', 'migrations', '065_invoice_requests.sql')
CUSTOMER_PREFIX = 'f8e17a96'      # the acceptance run's customer A login


def _setup(cur):
    with open(MIGRATION, encoding='utf-8') as handle:
        cur.execute(handle.read())
    cur.execute("SELECT account_uid, account_root FROM dll_access_relay "
                "WHERE account_uid LIKE %s AND access_status = 'active'",
                (CUSTOMER_PREFIX + '%',))
    login = cur.fetchone()
    usd, ugx = 'TEST-INV-' + uuid.uuid4().hex[:10], 'TEST-INV-' + uuid.uuid4().hex[:10]
    for token_id, currency, amount in ((usd, 'USD', '12.50'), (ugx, 'UGX', '5000')):
        cur.execute("INSERT INTO dll_tokens_registry (token_id, token_name, token_amount, "
                    "token_currency) VALUES (%s, %s, %s, %s)",
                    (token_id, 'Test pack ' + currency, amount, currency))
    return login, usd, ugx


def _run(test):
    conn = psycopg2.connect(DB_LINK)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            test(cur, *_setup(cur))
    finally:
        conn.rollback()         # never commit
        conn.close()


def t_a_request_is_recorded_open_and_priced_by_the_server(cur, login, usd, ugx):
    status, message, data = ir.create_request(cur, login['account_uid'], usd, 3)
    assert status == 201 and data['status'] == 'open', (status, message)
    assert data['reference'].startswith('INV-REQ-') and len(data['reference']) == 16
    assert data['currency'] == 'USD' and data['unit_price'] == '12.50'
    assert data['total'] == '37.50'
    assert data['client_uid'] == login['account_root']
    assert data['requested_by'] == login['account_uid']
    assert 'sent' not in message.lower()


def t_mobile_money_currencies_are_refused(cur, login, usd, ugx):
    status, message, data = ir.create_request(cur, login['account_uid'], ugx, 1)
    assert status == 400 and data is None and 'Mobile Money' in message


def t_an_unknown_package_or_caller_is_refused(cur, login, usd, ugx):
    assert ir.create_request(cur, login['account_uid'], 'no-such-token', 1)[0] == 404
    assert ir.create_request(cur, 'no-such-login', usd, 1)[0] == 400


def t_quantity_is_a_whole_number_in_range(cur, login, usd, ugx):
    assert ir._quantity('2') == 2 and ir._quantity(1000) == 1000
    for bad in (0, -1, '1.5', 'x', None, ir.MAX_QUANTITY + 1):
        assert ir._quantity(bad) is None, bad


def t_staff_mark_it_invoiced_once(cur, login, usd, ugx):
    _, _, data = ir.create_request(cur, login['account_uid'], usd, 1)
    status, _, done = ir.set_status(cur, data['request_uid'], 'invoiced', 'STAFF-1', 'INV-2026-001')
    assert status == 200 and done['status'] == 'invoiced'
    assert done['handled_by'] == 'STAFF-1' and done['staff_note'] == 'INV-2026-001'
    assert ir.set_status(cur, data['request_uid'], 'cancelled', 'STAFF-1')[0] == 409
    assert ir.set_status(cur, data['request_uid'], 'open', 'STAFF-1')[0] == 400
    assert ir.set_status(cur, str(uuid.uuid4()), 'invoiced', 'STAFF-1')[0] == 404


def t_references_are_unique(cur, login, usd, ugx):
    refs = {ir.create_request(cur, login['account_uid'], usd, 1)[2]['reference']
            for _ in range(20)}
    assert len(refs) == 20


TESTS = [v for k, v in sorted(globals().items()) if k.startswith('t_')]


def test_invoice_requests():
    for t in TESTS:
        _run(t)


if __name__ == '__main__':
    passed = failed = 0
    for t in TESTS:
        try:
            _run(t)
            passed += 1
            print('  ok    ' + t.__name__[2:])
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f'  FAIL  {t.__name__[2:]}: {error.__class__.__name__}: {error}')
    print(f'\n  {passed} passed, {failed} failed')
    sys.exit(1 if failed else 0)
