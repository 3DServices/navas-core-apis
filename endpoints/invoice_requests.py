"""
invoice_requests.py -- real invoice requests for token packages Mobile Money
can't pay for.

WHY
A package priced in anything but UGX or KES can't be paid by Mobile Money, so
the OLIWA console offered "Request Invoice". It recorded nothing and told the
customer "Invoice for ... has been sent to your registered email." Nothing was
generated or sent: this server has no invoice generator and no email service.

WHAT
A request is now recorded, priced by the server from the package registry,
for the client the signed-in login belongs to, with a reference the customer
can quote. 3D Services staff issue the invoice themselves and mark the request
invoiced (or cancelled). Nothing here claims an invoice was sent: until staff
mark it, it is "open". When an email service exists, sending can be added at
the point a request is marked invoiced.

Routes
    POST /payments/invoice-requests                 customer: request one
         {data: {token_id, quantity}}
    GET  /payments/invoice-requests                 customer: their client's
    GET  /payments/invoice-requests/all[?status=]   staff: every client's
    PUT  /payments/invoice-requests/<uid>/status    staff: invoiced | cancelled
         {data: {status, note?}}
"""

import logging
import secrets
import uuid
from decimal import Decimal, InvalidOperation

import psycopg2
import psycopg2.extras
from flask import Blueprint, current_app, g, request

from .globals import (log_audit_event, reply, require_permission, require_staff,
                      resolve_client_account)

invoice_requests_bp = Blueprint('invoice_requests', __name__)
log = logging.getLogger(__name__)

# Paid in the console by Mobile Money (finance.BuyTokens); never by invoice.
MOBILE_MONEY_CURRENCIES = ('UGX', 'KES')
MAX_QUANTITY = 1000
STAFF_STATUSES = ('invoiced', 'cancelled')

_COLUMNS = ('request_uid, reference, client_uid, requested_by, token_id, token_name, '
            'quantity, unit_price, currency, total, contact_email, status, staff_note, '
            'handled_by, handled_at, created_at')


def _conn():
    return psycopg2.connect(current_app.config['db_link'])


def _public(row):
    out = dict(row)
    for key in ('unit_price', 'total'):
        if out.get(key) is not None:
            out[key] = str(out[key])
    for key in ('created_at', 'handled_at'):
        if out.get(key) is not None:
            out[key] = out[key].isoformat()
    return out


def _reference():
    """INV-REQ- and 8 characters a person can read out (no 0/O, 1/I)."""
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
    return 'INV-REQ-' + ''.join(secrets.choice(alphabet) for _ in range(8))


def _quantity(raw):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= MAX_QUANTITY else None


def create_request(cur, account_uid, token_id, quantity):
    """(status, message, data). Prices from the registry, never the client."""
    client_uid = resolve_client_account(cur, account_uid)
    if client_uid is None:
        return 400, "We couldn't tell which company this invoice is for.", None
    cur.execute("SELECT token_id, token_name, token_amount, token_currency "
                "FROM dll_tokens_registry WHERE token_id = %s", (str(token_id),))
    token = cur.fetchone()
    if token is None:
        return 404, 'Token package not found.', None
    currency = str(token['token_currency'] or '').strip().upper()
    if not currency:
        return 400, 'This package has no currency configured. Please contact support.', None
    if currency in MOBILE_MONEY_CURRENCIES:
        return 400, f'{currency} packages are paid by Mobile Money, not by invoice.', None
    try:
        unit_price = Decimal(str(token['token_amount']))
    except (InvalidOperation, TypeError):
        return 400, 'This package has no price configured. Please contact support.', None
    if unit_price <= 0:
        return 400, 'This package has no price configured. Please contact support.', None

    cur.execute("SELECT client_email FROM dll_client_accounts WHERE client_uid = %s",
                (client_uid,))
    row = cur.fetchone()
    email = (row or {}).get('client_email') or None
    if not email:
        cur.execute("SELECT email FROM dll_access_relay WHERE account_uid = %s",
                    (str(account_uid),))
        row = cur.fetchone()
        email = (row or {}).get('email') or None

    total = unit_price * quantity
    for _ in range(5):          # a clash on an 8-character reference is rare
        reference = _reference()
        try:
            cur.execute("SAVEPOINT invoice_ref")
            cur.execute(
                "INSERT INTO dll_invoice_requests (request_uid, reference, client_uid, "
                " requested_by, token_id, token_name, quantity, unit_price, currency, "
                " total, contact_email) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "RETURNING " + _COLUMNS,
                (str(uuid.uuid4()), reference, client_uid, str(account_uid),
                 token['token_id'], token['token_name'], quantity, unit_price,
                 currency, total, email))
            created = cur.fetchone()
            cur.execute("RELEASE SAVEPOINT invoice_ref")
            return 201, 'Invoice request received.', _public(created)
        except psycopg2.errors.UniqueViolation:
            cur.execute("ROLLBACK TO SAVEPOINT invoice_ref")
    return 500, 'Could not record the invoice request. Please try again.', None


def set_status(cur, request_uid, status, staff_uid, note=None):
    """(status, message, data). Only an open request can change."""
    if status not in STAFF_STATUSES:
        return 400, "status must be 'invoiced' or 'cancelled'.", None
    cur.execute(
        "UPDATE dll_invoice_requests SET status = %s, staff_note = %s, handled_by = %s, "
        " handled_at = NOW() WHERE request_uid = %s AND status = 'open' "
        "RETURNING " + _COLUMNS,
        (status, (note or '').strip()[:1000] or None, str(staff_uid), str(request_uid)))
    row = cur.fetchone()
    if row is not None:
        return 200, f'Invoice request marked {status}.', _public(row)
    cur.execute("SELECT status FROM dll_invoice_requests WHERE request_uid = %s",
                (str(request_uid),))
    existing = cur.fetchone()
    if existing is None:
        return 404, 'Invoice request not found.', None
    return 409, f"This request is already {existing['status']}.", None


# ── Routes ─────────────────────────────────────────────────────────────────

@invoice_requests_bp.route('/payments/invoice-requests', methods=['POST'])
@require_permission('finance.create')
def request_invoice():
    payload = (request.get_json(silent=True) or {}).get('data') or {}
    token_id = str(payload.get('token_id') or '').strip()
    quantity = _quantity(payload.get('quantity'))
    if not token_id:
        return reply('error', 400, 'token_id is required.', '')
    if quantity is None:
        return reply('error', 400, f'quantity must be a whole number from 1 to {MAX_QUANTITY}.', '')
    caller = g.current_user['account_uid']
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            status, message, data = create_request(cur, caller, token_id, quantity)
        if data is None:
            conn.rollback()
            return reply('error', status, message, '')
        conn.commit()
    except Exception:       # noqa: BLE001
        conn.rollback()
        log.exception('invoice request failed')
        return reply('error', 500, 'Could not record the invoice request. Please try again.', '')
    finally:
        conn.close()
    log_audit_event(actor=caller, action='INVOICE_REQUESTED', obj=data['reference'],
                    domain='BILLING', tenant_id=data['client_uid'],
                    ip_address=request.remote_addr,
                    meta={'token_id': data['token_id'], 'quantity': data['quantity'],
                          'currency': data['currency'], 'total': data['total']})
    return reply('success', status, message, data)


@invoice_requests_bp.route('/payments/invoice-requests', methods=['GET'])
@require_permission('finance.view')
def my_invoice_requests():
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            client_uid = resolve_client_account(cur, g.current_user['account_uid'])
            if client_uid is None:
                return reply('error', 400, "We couldn't tell which company you belong to.", '')
            cur.execute("SELECT " + _COLUMNS + " FROM dll_invoice_requests "
                        "WHERE client_uid = %s ORDER BY created_at DESC LIMIT 200",
                        (client_uid,))
            rows = [_public(r) for r in cur.fetchall()]
        conn.rollback()
    finally:
        conn.close()
    return reply('success', 200, f'{len(rows)} invoice requests', rows)


@invoice_requests_bp.route('/payments/invoice-requests/all', methods=['GET'])
@require_staff('finance.view')
def all_invoice_requests():
    status = request.args.get('status')
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if status:
                cur.execute("SELECT " + _COLUMNS + " FROM dll_invoice_requests "
                            "WHERE status = %s ORDER BY created_at DESC LIMIT 500", (status,))
            else:
                cur.execute("SELECT " + _COLUMNS + " FROM dll_invoice_requests "
                            "ORDER BY created_at DESC LIMIT 500")
            rows = [_public(r) for r in cur.fetchall()]
        conn.rollback()
    finally:
        conn.close()
    return reply('success', 200, f'{len(rows)} invoice requests', rows)


@invoice_requests_bp.route('/payments/invoice-requests/<request_uid>/status', methods=['PUT'])
@require_staff('finance.create')
def update_invoice_request(request_uid):
    payload = (request.get_json(silent=True) or {}).get('data') or {}
    staff = g.current_user['account_uid']
    conn = _conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            status, message, data = set_status(cur, request_uid,
                                               str(payload.get('status') or '').strip(),
                                               staff, payload.get('note'))
        if data is None:
            conn.rollback()
            return reply('error', status, message, '')
        conn.commit()
    finally:
        conn.close()
    log_audit_event(actor=staff, action='INVOICE_REQUEST_' + data['status'].upper(),
                    obj=data['reference'], domain='BILLING', tenant_id=data['client_uid'],
                    ip_address=request.remote_addr)
    return reply('success', status, message, data)
