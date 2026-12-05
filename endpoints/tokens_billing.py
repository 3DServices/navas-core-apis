from flask import Flask
from flask import Blueprint
from flask import request
import psycopg2
from . import db_pool
from flask import json
from flask import jsonify
import datetime
import random
from flask import current_app
import base64
from decimal import Decimal, InvalidOperation
from .globals import reply
from . import token_values
import base64
import requests
from .globals import check_device
import uuid
import string
import pytz
from datetime import datetime
from .globals import SubscriptionManager
from zoneinfo import ZoneInfo
from .globals import (require_permission, require_staff,
                      resolve_wallet_owner, resolve_client_account)

_KLA = ZoneInfo("Africa/Kampala")


_token_billing = Blueprint("TokenBilling", __name__)

timezone = pytz.timezone('Africa/Nairobi')

_VALID_TYPES = {
    'time', 'parameter', 'event', 'volume',
    'distance', 'video', 'conditional', 'action', 'compliance'
}
_VALID_UNITS = {
    'hour', 'unit', 'event', 'km', 'meter',
    'mb', 'image', 'command', 'report', 'period', 'inference'
}
_VALID_TRIGGERS = {
    'continuous', 'on_read', 'on_event', 'on_distance',
    'on_threshold', 'on_command', 'on_schedule', 'on_consume'
}
_VALID_SCOPES = {'asset', 'driver', 'fleet', 'shipment'}

_DEFAULT_UNIT = {
    'time': 'hour', 'parameter': 'unit', 'event': 'event',
    'volume': 'mb', 'distance': 'km', 'video': 'image',
    'conditional': 'event', 'action': 'command', 'compliance': 'report',
}
_DEFAULT_TRIGGER = {
    'time': 'continuous', 'parameter': 'on_read', 'event': 'on_event',
    'volume': 'on_consume', 'distance': 'on_distance', 'video': 'on_consume',
    'conditional': 'on_threshold', 'action': 'on_command', 'compliance': 'on_schedule',
}

def response_out(status, message, statusCode, data):
    return jsonify({
        "status": status,
        "message": message,
        "data": data
    }), statusCode


def _fetch_product(cursor, product_uid):
    """Return product details dict from abi_products_manager, or None if not found.
    Billing now lives on the token itself, so products only carry their name."""
    if not product_uid:
        return None
    cursor.execute(
        "SELECT product_uid, product_name FROM abi_products_manager WHERE product_uid = %s",
        (str(product_uid),)
    )
    if cursor.rowcount == 0:
        return None
    row = cursor.fetchone()
    return {
        "product_uid": row[0],
        "product_name": row[1]
    }


def _optional_text(value):
    """Strip an optional text field; None when absent or blank."""
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _compose_token_name(product_name, token_name):
    """Prefix the entered token name with the product name in caps, e.g. ('oliwa', 'LITE') -> 'OLIWA_LITE'.
    Idempotent: avoids double-prefixing if the name already carries the prefix."""
    prefix = f"{str(product_name).upper()}_"
    token_name = str(token_name).strip()
    if token_name.upper().startswith(prefix):
        return token_name
    return f"{prefix}{token_name}"


@_token_billing.route("/tokens/create", methods=["POST"])
@require_permission('tokens.create')
def CreateToken():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()
    data = _payload['data']

    _TokenName            = data['token_name']
    _TokenType            = data['token_type']
    _Token_Product        = data['token_product_uid']
    _TokenParameters      = data.get('token_parameters', [])
    _BillingUnit          = data.get('billing_unit') or _DEFAULT_UNIT.get(_TokenType)
    _BillingTrigger       = data.get('billing_trigger') or _DEFAULT_TRIGGER.get(_TokenType)
    _BillingConditions    = data.get('billing_conditions', [])
    _BillingScope         = data.get('billing_scope', 'asset')
    _TokenCurrency        = str(data.get('token_currency', '')).strip().upper()
    _TokenSku             = _optional_text(data.get('token_sku'))
    _TokenDescription     = _optional_text(data.get('token_description'))
    _TokenID              = str(uuid.uuid4())
    _CreatedAt            = datetime.now(timezone).strftime("%d-%m-%Y %I:%M:%S%p")

    if _TokenType not in _VALID_TYPES:
        return response_out("error", f"Invalid token_type. Allowed: {sorted(_VALID_TYPES)}", 400, "")
    if _BillingUnit and _BillingUnit not in _VALID_UNITS:
        return response_out("error", f"Invalid billing_unit. Allowed: {sorted(_VALID_UNITS)}", 400, "")
    if _BillingTrigger and _BillingTrigger not in _VALID_TRIGGERS:
        return response_out("error", f"Invalid billing_trigger. Allowed: {sorted(_VALID_TRIGGERS)}", 400, "")
    if _BillingScope not in _VALID_SCOPES:
        return response_out("error", f"Invalid billing_scope. Allowed: {sorted(_VALID_SCOPES)}", 400, "")
    if _TokenType == 'conditional' and not _BillingConditions:
        return response_out("error", "billing_conditions is required for conditional tokens", 400, "")
    if not _TokenCurrency:
        return response_out("error", "token_currency is required", 400, "")
    try:
        _TokenAmount = Decimal(str(data['token_amount']))
    except (KeyError, InvalidOperation, ValueError, TypeError):
        return response_out("error", "token_amount must be a number", 400, "")
    if _TokenAmount < Decimal('0'):
        return response_out("error", "token_amount must be zero or greater", 400, "")

    with dbconnect:
        with dbconnect.cursor() as cursor:
            product = _fetch_product(cursor, _Token_Product)
            if product is None:
                return response_out("error", "Product not found", 404, "")

            # Tag the token to its product by prefixing the product name in caps, e.g. OLIWA_LITE
            _TokenName = _compose_token_name(product["product_name"], _TokenName)

            cursor.execute(
                "SELECT id FROM dll_tokens_registry WHERE token_name=%s AND token_type=%s",
                (str(_TokenName), str(_TokenType),)
            )

            if cursor.rowcount >= 1:
                return response_out("error", "Token already exists", 409, "")

            cursor.execute(
                "INSERT INTO dll_tokens_registry "
                "(token_id, token_name, token_type, token_product_uid, token_parameters, "
                " billing_unit, billing_trigger, billing_conditions, billing_scope, "
                " token_amount, token_currency, token_sku, token_description, date_created) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (_TokenID, _TokenName, _TokenType, str(_Token_Product),
                 json.dumps(_TokenParameters), _BillingUnit, _BillingTrigger,
                 json.dumps(_BillingConditions), _BillingScope,
                 _TokenAmount, _TokenCurrency, _TokenSku, _TokenDescription, _CreatedAt)
            )
            dbconnect.commit()
            return response_out("success", "Token created successfully", 201, {"token_id": _TokenID, "token_name": _TokenName})


@_token_billing.route("/tokens", methods=["GET"])
def ListTokens():
    # Read-only: one SELECT. The product comes from a join instead of one
    # _fetch_product round trip per token, which against the remote database
    # cost ~0.3 s each (125 tokens -> ~40 s, long enough for clients to give up).
    dbconnect = db_pool.connect(readonly=True)

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT t.token_id, t.token_name, t.token_type, t.token_parameters, t.date_created, "
                "t.token_product_uid, t.billing_unit, t.billing_trigger, t.billing_conditions, t.billing_scope, "
                "t.token_amount, t.token_currency, t.token_sku, t.token_description, "
                "p.product_uid, p.product_name "
                "FROM dll_tokens_registry t "
                "LEFT JOIN LATERAL ("
                "  SELECT product_uid, product_name FROM abi_products_manager "
                "  WHERE product_uid = t.token_product_uid LIMIT 1"
                ") p ON TRUE "
                "ORDER BY t.id DESC"
            )

            if cursor.rowcount == 0:
                return response_out("error", "No tokens found", 404, [])

            tokens = cursor.fetchall()
            _tokensBusket = []
            for token in tokens:
                _product_uid = token[5]
                # Same shape _fetch_product returns: dict, or None when missing.
                product = ({"product_uid": token[14], "product_name": token[15]}
                           if token[14] is not None else None)
                _tokensBusket.append({
                    "token_id": token[0],
                    "token_name": token[1],
                    "token_type": token[2],
                    "token_parameters": json.loads(token[3]) if token[3] else [],
                    "date_created": token[4],
                    "token_product_uid": _product_uid,
                    "billing_unit": token[6],
                    "billing_trigger": token[7],
                    "billing_conditions": token[8] if token[8] is not None else [],
                    "billing_scope": token[9],
                    "token_amount": float(token[10]) if token[10] is not None else None,
                    "token_currency": token[11],
                    "token_sku": token[12],
                    "token_description": token[13],
                    "product": product
                })
            return response_out("success", "Tokens retrieved successfully", 200, _tokensBusket)


@_token_billing.route("/tokens/product/<product_uid>/list", methods=["GET"])
def ListTokensByProduct(product_uid):
    """Return all tokens that belong to a specific product (by token_product_uid)."""
    if not product_uid or str(product_uid).strip() == "":
        return response_out("error", "product_uid is required", 400, [])

    dbconnect = db_pool.connect(readonly=True)  # read-only: SELECTs only

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT token_id, token_name, token_type, token_parameters, date_created, "
                "token_product_uid, billing_unit, billing_trigger, billing_conditions, billing_scope, "
                "token_amount, token_currency, token_sku, token_description "
                "FROM dll_tokens_registry WHERE token_product_uid = %s ORDER BY id DESC",
                (str(product_uid).strip(),)
            )

            if cursor.rowcount == 0:
                return response_out("success", "No tokens found for this product", 200, [])

            tokens = cursor.fetchall()
            product = _fetch_product(cursor, product_uid)
            _tokensList = []
            for token in tokens:
                _tokensList.append({
                    "token_id": token[0],
                    "token_name": token[1],
                    "token_type": token[2],
                    "token_parameters": json.loads(token[3]) if token[3] else [],
                    "date_created": token[4],
                    "token_product_uid": token[5],
                    "billing_unit": token[6],
                    "billing_trigger": token[7],
                    "billing_conditions": token[8] if token[8] is not None else [],
                    "billing_scope": token[9],
                    "token_amount": float(token[10]) if token[10] is not None else None,
                    "token_currency": token[11],
                    "token_sku": token[12],
                    "token_description": token[13],
                    "product": product
                })
            return response_out("success", "Tokens retrieved successfully", 200, _tokensList)


@_token_billing.route("/tokens/budget-offer", methods=["POST"])
def TokensBudgetOffer():
    """Given a currency and an amount, return the available tokens whose price
    (same currency, defined at token level) fits within that budget."""
    dbconnect = db_pool.connect(readonly=True)  # read-only: SELECTs only
    _payload = request.get_json()
    data = (_payload or {}).get('data', {})

    _Currency = data.get('currency')
    _Amount   = data.get('amount')

    if not _Currency or str(_Currency).strip() == "":
        return response_out("error", "currency is required", 400, [])
    if _Amount is None:
        return response_out("error", "amount is required", 400, [])

    try:
        _Budget = Decimal(str(_Amount))
    except (InvalidOperation, ValueError, TypeError):
        return response_out("error", "amount must be a number", 400, [])

    if _Budget <= Decimal('0'):
        return response_out("error", "amount must be greater than zero", 400, [])

    _Currency = str(_Currency).strip().upper()

    with dbconnect:
        with dbconnect.cursor() as cursor:
            # token_amount is stored as text, so guard against non-numeric values and cast to numeric
            cursor.execute(
                "SELECT t.token_id, t.token_name, t.token_type, t.token_product_uid, "
                "       t.billing_unit, t.billing_trigger, t.billing_scope, "
                "       t.token_amount, t.token_currency, p.product_name, "
                "       t.token_sku, t.token_description "
                "FROM dll_tokens_registry t "
                "LEFT JOIN abi_products_manager p ON t.token_product_uid = p.product_uid "
                "WHERE UPPER(t.token_currency) = %s "
                "  AND t.token_amount IS NOT NULL "
                "  AND t.token_amount <> '' "
                r"  AND t.token_amount ~ '^[0-9]+(\.[0-9]+)?$' "
                "  AND t.token_amount::numeric > 0 "
                "  AND t.token_amount::numeric <= %s "
                "ORDER BY t.token_amount::numeric ASC",
                (_Currency, _Budget)
            )

            if cursor.rowcount == 0:
                return response_out("success", "No tokens fit within this budget", 200, [])

            _offers = []
            for row in cursor.fetchall():
                _price = Decimal(str(row[7]))
                _offers.append({
                    "token_id": row[0],
                    "token_name": row[1],
                    "token_type": row[2],
                    "token_product_uid": row[3],
                    "billing_unit": row[4],
                    "billing_trigger": row[5],
                    "billing_scope": row[6],
                    "token_amount": float(_price),
                    "token_currency": row[8],
                    "product_name": row[9],
                    "token_sku": row[10],
                    "token_description": row[11],
                    "max_quantity_affordable": int(_Budget // _price)
                })

            return response_out("success", "Tokens within budget retrieved successfully", 200, {
                "currency": _Currency,
                "budget": float(_Budget),
                "tokens": _offers
            })


@_token_billing.route("/tokens/<string:token_id>", methods=["GET"])
def GetSingleToken(token_id):
    dbconnect = db_pool.connect(readonly=True)  # read-only: SELECTs only

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT token_id, token_name, token_type, token_parameters, date_created, "
                "token_product_uid, billing_unit, billing_trigger, billing_conditions, billing_scope, "
                "token_amount, token_currency, token_sku, token_description "
                "FROM dll_tokens_registry WHERE token_id=%s",
                (token_id,)
            )

            if cursor.rowcount == 0:
                return response_out("error", "Token not found", 404, [])

            row = cursor.fetchone()
            _product_uid = row[5]
            product = _fetch_product(cursor, _product_uid)

            token = {
                "token_id": row[0],
                "token_name": row[1],
                "token_type": row[2],
                "token_parameters": json.loads(row[3]) if row[3] else [],
                "date_created": row[4],
                "token_product_uid": _product_uid,
                "billing_unit": row[6],
                "billing_trigger": row[7],
                "billing_conditions": row[8] if row[8] is not None else [],
                "billing_scope": row[9],
                "token_amount": float(row[10]) if row[10] is not None else None,
                "token_currency": row[11],
                "token_sku": row[12],
                "token_description": row[13],
                "product": product
            }
            return response_out("success", "Token retrieved successfully", 200, token)


@_token_billing.route("/tokens/<string:token_id>", methods=["DELETE"])
@require_permission('tokens.delete')
def DeleteToken(token_id):
    dbconnect = psycopg2.connect(current_app.config['db_link'])

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute("DELETE FROM dll_tokens_registry WHERE token_id=%s", (token_id,))

            if cursor.rowcount == 0:
                return response_out("error", "Token not found", 404, [])

            dbconnect.commit()
            return response_out("success", "Token deleted successfully", 200, [])


@_token_billing.route("/tokens/<string:token_id>", methods=["PUT"])
@require_permission('tokens.update')
def UpdateToken(token_id):
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    data = _payload['data']
    _TokenName            = data['token_name']
    _TokenType            = data['token_type']
    _Token_Product        = data['token_product_uid']
    _TokenParameters      = data.get('token_parameters', [])
    _BillingUnit          = data.get('billing_unit') or _DEFAULT_UNIT.get(_TokenType)
    _BillingTrigger       = data.get('billing_trigger') or _DEFAULT_TRIGGER.get(_TokenType)
    _BillingConditions    = data.get('billing_conditions', [])
    _BillingScope         = data.get('billing_scope', 'asset')
    _TokenCurrency        = str(data.get('token_currency', '')).strip().upper()
    _TokenSku             = _optional_text(data.get('token_sku'))
    _TokenDescription     = _optional_text(data.get('token_description'))

    if _TokenType not in _VALID_TYPES:
        return response_out("error", f"Invalid token_type. Allowed: {sorted(_VALID_TYPES)}", 400, "")
    if not _TokenCurrency:
        return response_out("error", "token_currency is required", 400, [])
    try:
        _TokenAmount = Decimal(str(data['token_amount']))
    except (KeyError, InvalidOperation, ValueError, TypeError):
        return response_out("error", "token_amount must be a number", 400, [])
    if _TokenAmount < Decimal('0'):
        return response_out("error", "token_amount must be zero or greater", 400, [])

    with dbconnect:
        with dbconnect.cursor() as cursor:
            product = _fetch_product(cursor, _Token_Product)
            if product is None:
                return response_out("error", "Product not found", 404, [])

            # Keep the token tagged to its product by prefixing the product name in caps, e.g. OLIWA_LITE
            _TokenName = _compose_token_name(product["product_name"], _TokenName)

            cursor.execute(
                "UPDATE dll_tokens_registry "
                "SET token_name=%s, token_type=%s, token_product_uid=%s, token_parameters=%s, "
                "    billing_unit=%s, billing_trigger=%s, billing_conditions=%s, billing_scope=%s, "
                "    token_amount=%s, token_currency=%s, "
                "    token_sku=COALESCE(%s, token_sku), "
                "    token_description=COALESCE(%s, token_description) "
                "WHERE token_id=%s",
                (_TokenName, _TokenType, str(_Token_Product),
                 json.dumps(_TokenParameters), _BillingUnit, _BillingTrigger,
                 json.dumps(_BillingConditions), _BillingScope,
                 _TokenAmount, _TokenCurrency, _TokenSku, _TokenDescription, token_id)
            )

            if cursor.rowcount == 0:
                return response_out("error", "Token not found", 404, [])

            dbconnect.commit()
            return response_out("success", "Token updated successfully", 200, {"token_name": _TokenName})


def _safe_num(val):
    """Coerce a value to a number, returning 0 for non-numeric strings.

    Kept so the response shape does not change, but a 0 from here is not a
    measurement — the billing columns are text and hold sentences such as
    "column deprecated use token_units_left column" or
    "units_unfined_waiting_for_first_use". Callers should also emit
    _value_state() beside the number so a client can tell a real zero from an
    unreadable column.
    """
    n = token_values.number_or(val, None)
    if n is None:
        return 0
    return int(n) if n == int(n) else n


def _value_state(val):
    """Why the number beside this is what it is (see token_values)."""
    return token_values.state(val)

@_token_billing.route("/tokens/<string:client_uid>/balance", methods=["GET"])
@require_permission('tokens.view_balance')
def ClientToken_Balance(client_uid):
    # Read-only: five SELECTs, no writes (checked by AST, not by eye).
    dbconnect = db_pool.connect(readonly=True)

    with dbconnect:
        with dbconnect.cursor() as cursor:
            client_uid, owner_uids = resolve_wallet_owner(cursor, client_uid)

            cursor.execute(
                "SELECT client_uid, client_name FROM dll_client_accounts WHERE client_uid=%s",
                (client_uid,)
            )

            if cursor.rowcount == 0:
                return response_out("error", "Client not found", 404, {})

            client_info = cursor.fetchone()
            client_name = client_info[1]

            cursor.execute(
                # Oldest first: the wallet is a FIFO queue (the oldest pack is
                # consumed first), and without an ORDER BY Postgres returned
                # rows in whatever order it liked, so the app's queue did too.
                "SELECT token_hours_left, token_hours_used, token_balance, token_billing_uid, token_used_units, token_units_left, token_status "
                "FROM dll_user_token_accounts WHERE client_uid = ANY(%s) ORDER BY id ASC",
                (owner_uids,)
            )

            if cursor.rowcount == 0:
                return response_out("success", "Client has no tokens allocated", 200, {
                    "client_uid": client_uid,
                    "client_name": client_name,
                    "token_hours_left": 0,
                    "token_hours_used": 0,
                    "token_used_units": 0,
                    "token_units_left": 0,
                    "token_status": None,
                    "token_uid": None,
                    "token_name": "No tokens",
                    "token_billing_uid": None,
                    "product": None
                })

            def _resolve_token(cursor, token_uid):
                """Return (token_name, product_dict) for a token_id from dll_tokens_registry."""
                cursor.execute(
                    "SELECT token_name, token_product_uid "
                    "FROM dll_tokens_registry WHERE token_id=%s",
                    (token_uid,)
                )
                if cursor.rowcount == 0:
                    return "Token Deleted", None
                row = cursor.fetchone()
                product = _fetch_product(cursor, row[1])
                return row[0], product

            if cursor.rowcount == 1:
                token_balance = cursor.fetchone()
                token_name, product = _resolve_token(cursor, token_balance[2])
                return response_out("success", "Client token balance retrieved successfully", 200, {
                    "client_uid": client_uid,
                    "client_name": client_name,
                    "token_hours_left": _safe_num(token_balance[0]),
                    "token_hours_used": _safe_num(token_balance[1]),
                    "token_used_units": _safe_num(token_balance[4]),
                    "token_units_left": _safe_num(token_balance[5]),
                    # Whether those numbers were read or defaulted to 0.
                    "token_hours_state": _value_state(token_balance[0]),
                    "token_units_state": _value_state(token_balance[5]),
                    "token_status": token_balance[6],
                    "token_uid": token_balance[2],
                    "token_name": token_name,
                    "token_billing_uid": token_balance[3],
                    "product": product
                })

            elif cursor.rowcount > 1:
                _tokens_existing = cursor.fetchall()

                # Batch-resolve token names + products instead of running two
                # queries per row (an N+1 storm that made large accounts time
                # out). Two queries total, regardless of how many tokens.
                token_uids = list({t[2] for t in _tokens_existing if t[2]})
                reg_map = {}
                if token_uids:
                    cursor.execute(
                        "SELECT token_id, token_name, token_product_uid "
                        "FROM dll_tokens_registry WHERE token_id = ANY(%s)",
                        (token_uids,)
                    )
                    for r in cursor.fetchall():
                        reg_map[r[0]] = (r[1], r[2])

                product_uids = list({v[1] for v in reg_map.values() if v[1]})
                prod_map = {}
                if product_uids:
                    cursor.execute(
                        "SELECT product_uid, product_name "
                        "FROM abi_products_manager WHERE product_uid = ANY(%s)",
                        (product_uids,)
                    )
                    for r in cursor.fetchall():
                        prod_map[r[0]] = {"product_uid": r[0], "product_name": r[1]}

                _runningTokens = []
                for token in _tokens_existing:
                    reg = reg_map.get(token[2])
                    if reg is None:
                        token_name, product = "Token Deleted", None
                    else:
                        token_name = reg[0]
                        product = prod_map.get(reg[1])
                    _runningTokens.append({
                        "client_uid": client_uid,
                        "client_name": client_name,
                        "token_hours_left": _safe_num(token[0]),
                        "token_hours_used": _safe_num(token[1]),
                        "token_used_units": _safe_num(token[4]),
                        "token_units_left": _safe_num(token[5]),
                        "token_hours_state": _value_state(token[0]),
                        "token_units_state": _value_state(token[5]),
                        "token_status": token[6],
                        "token_uid": token[2],
                        "token_name": token_name,
                        "token_billing_uid": token[3],
                        "product": product
                    })
                return response_out("success", "Multiple tokens found", 200, _runningTokens)


#transfer token
@_token_billing.route("/tokens/transfer", methods=["POST"])
@require_staff('tokens.transfer', 'tokens.update')
def TransferToken():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    _SourceClientUID = _payload['data']['source_client_uid']
    _DestinationClientUID = _payload['data']['destination_client_uid']
    _TokenID = _payload['data']['token_billing_uid']

    with dbconnect:
        with dbconnect.cursor() as cursor:
            # A transfer writes a wallet row for the destination, so the
            # destination has to be a company — the same rule a purchase and a
            # grant follow. Moving a customer's tokens onto a staff login, or
            # onto a uid that was mistyped, would take them out of circulation
            # with no screen anywhere to show where they went.
            _ResolvedDestination = resolve_client_account(cursor, _DestinationClientUID)
            if _ResolvedDestination is None:
                return response_out(
                    "error", "No client account matches destination_client_uid", 400, [])
            _DestinationClientUID = _ResolvedDestination

            cursor.execute(
                "SELECT token_hours_left, token_balance FROM dll_user_token_accounts "
                "WHERE client_uid=%s AND token_billing_uid=%s",
                (_SourceClientUID, _TokenID)
            )

            if cursor.rowcount == 0:
                return response_out("error", "Source client or token not found", 404, [])

            _TransferToken_Details = cursor.fetchone()
            _SourceTokenHoursLeft = _TransferToken_Details[0]
            _SourceTokenUID = _TransferToken_Details[1]

            cursor.execute(
                "SELECT token_balance FROM dll_user_token_accounts "
                "WHERE client_uid=%s AND token_balance=%s AND token_status='expired'",
                (_DestinationClientUID, _SourceTokenUID)
            )
            if cursor.rowcount == 0:
                _TokenBilling_UID = str(uuid.uuid4())
                cursor.execute(
                    "INSERT INTO dll_user_token_accounts "
                    "(client_uid, token_balance, token_status, token_hours_used, token_hours_left, token_billing_uid) "
                    "VALUES(%s, %s, %s, %s, %s, %s)",
                    (_DestinationClientUID, _SourceTokenUID, 'active', 0, _SourceTokenHoursLeft, _TokenBilling_UID)
                )
                cursor.execute(
                    "DELETE FROM dll_user_token_accounts WHERE client_uid=%s AND token_billing_uid=%s",
                    (_SourceClientUID, _TokenID)
                )
                dbconnect.commit()
                return response_out("success", "Token transferred successfully", 200, [])

            elif cursor.rowcount == 1:
                _DestinationToken_Details = cursor.fetchone()
                _DestinationTokenHoursLeft = _DestinationToken_Details[0]

                if _SourceTokenHoursLeft > 0:
                    cursor.execute(
                        "UPDATE dll_user_token_accounts SET token_hours_left=%s "
                        "WHERE ctid IN (SELECT ctid FROM dll_user_token_accounts "
                        "WHERE client_uid=%s AND token_balance=%s AND token_status='expired' LIMIT 1)",
                        (_DestinationTokenHoursLeft + _SourceTokenHoursLeft, _DestinationClientUID, _SourceTokenUID)
                    )
                    cursor.execute(
                        "DELETE FROM dll_user_token_accounts WHERE client_uid=%s AND token_billing_uid=%s",
                        (_SourceClientUID, _TokenID)
                    )
                    dbconnect.commit()
                    return response_out("success", "Token transferred successfully", 200, [])

            return response_out("error", "Token transfer failed", 400, [])


#moving a unit to another token with more time to run
@_token_billing.route("/tokens/subscriptions/update", methods=["POST"])
def UpdateDevice_Subscription():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    _NewToken_BillingUID = _payload['data']['new_token_billing_uid']
    _deviceImei = _payload['data']['device_imei']

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT token_hours_left FROM dll_user_token_accounts WHERE token_billing_uid=%s",
                (str(_NewToken_BillingUID),)
            )

            if cursor.rowcount == 1:
                _TunnelData = cursor.fetchone()
                _TokenHours_Left = _TunnelData[0]

                if int(_TokenHours_Left) >= 1:
                    current_time = datetime.now(timezone).strftime("%I:%M:%S%p")
                    currentLocal_Date = datetime.now(timezone).strftime("%d-%m-%Y")

                    cursor.execute(
                        "SELECT id FROM dll_device_subscriptions WHERE device_imei_number=%s",
                        (str(_deviceImei),)
                    )

                    if cursor.rowcount == 1:
                        cursor.execute(
                            "UPDATE dll_device_subscriptions "
                            "SET subscription_status=%s, start_date=%s, start_counting_time=%s, token_billing_uid=%s "
                            "WHERE device_imei_number=%s",
                            ('active', str(currentLocal_Date), str(current_time),
                             str(_NewToken_BillingUID), str(_deviceImei))
                        )
                        dbconnect.commit()
                        return response_out("success", "Device Subscription Updated Successfully", 200, "")

                    elif cursor.rowcount == 0:
                        return response_out("error", "Device subscription not found", 404, "")

                elif int(_TokenHours_Left) < 1:
                    return response_out("error", "Token expired", 400, "")

            else:
                return response_out("error", "Token not found", 404, "")


#pause token billing
@_token_billing.route("/tokens/subscriptions/pause", methods=["POST"])
def PauseSubscription():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    _deviceImei = _payload['data']['device_imei']

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT subscription_status FROM dll_device_subscriptions WHERE device_imei_number=%s",
                (str(_deviceImei),)
            )

            if cursor.rowcount == 1:
                _subscription_status = cursor.fetchone()[0]

                if _subscription_status == 'active':
                    cursor.execute(
                        "UPDATE dll_device_subscriptions SET subscription_status=%s WHERE device_imei_number=%s",
                        ('paused', str(_deviceImei))
                    )
                    dbconnect.commit()
                    return response_out("success", "Device Subscription Paused Successfully", 200, "")

                elif _subscription_status == 'paused':
                    return response_out("error", "Device Subscription is already Paused", 400, "")

                elif _subscription_status == 'expired':
                    return response_out("error", "Device Subscription is Expired", 400, "")

            elif cursor.rowcount == 0:
                return response_out("error", "Device subscription not found", 404, "")


#restore token billing
@_token_billing.route("/tokens/subscriptions/restore", methods=["POST"])
def RestoreSubscription():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    _deviceImei = _payload['data']['device_imei']

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT subscription_status FROM dll_device_subscriptions WHERE device_imei_number=%s",
                (str(_deviceImei),)
            )

            if cursor.rowcount == 1:
                _subscription_status = cursor.fetchone()[0]

                if _subscription_status == 'paused':
                    cursor.execute(
                        "SELECT token_billing_uid FROM dll_device_subscriptions WHERE device_imei_number=%s",
                        (str(_deviceImei),)
                    )
                    if cursor.rowcount == 1:
                        _NewToken_BillingUID = cursor.fetchone()[0]

                        cursor.execute(
                            "SELECT token_status FROM dll_user_token_accounts WHERE token_billing_uid=%s",
                            (str(_NewToken_BillingUID),)
                        )
                        if cursor.rowcount == 1:
                            _Token_Status = cursor.fetchone()[0]
                            if _Token_Status == 'active':
                                cursor.execute(
                                    "UPDATE dll_device_subscriptions SET subscription_status=%s WHERE device_imei_number=%s",
                                    ('active', str(_deviceImei))
                                )
                                dbconnect.commit()
                                return response_out("success", "Device Subscription Restored Successfully", 200, "")

                            elif _Token_Status == 'expired':
                                return response_out("error", "Device Token is Expired", 400, "")
                        else:
                            return response_out("error", "Device Subscription Token Not Found For User Account", 400, "")
                    else:
                        return response_out("error", "Device Subscription Malfunctioning", 400, "")

                elif _subscription_status == 'active':
                    return response_out("error", "Device Subscription is already Active", 400, "")

                elif _subscription_status == 'expired':
                    return response_out("error", "Device Subscription is Expired", 400, "")

            elif cursor.rowcount == 0:
                return response_out("error", "Device subscription not found", 404, "")


@_token_billing.route("/subscriptions/token/<token_billing_uid>/devices", methods=["GET"])
def DevicesForToken(token_billing_uid):
    """List the devices subscribed to a specific token (by token_billing_uid).

    Returns the device IMEIs plus each subscription's status and start time,
    so the client can show 'which of my vehicles are on this token'.
    """
    try:
        dbconnect = psycopg2.connect(current_app.config['db_link'])
        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute(
                    "SELECT device_imei_number, subscription_status, start_date, start_counting_time "
                    "FROM dll_device_subscriptions WHERE token_billing_uid=%s",
                    (str(token_billing_uid),)
                )

                if cursor.rowcount == 0:
                    return response_out("success", "No devices on this token", 200, [])

                devices = []
                for row in cursor.fetchall():
                    devices.append({
                        "device_imei": row[0],
                        "subscription_status": row[1],
                        "start_date": str(row[2]) if row[2] else "",
                        "start_time": str(row[3]) if row[3] else ""
                    })

                return response_out("success", "Devices for token retrieved", 200, devices)

    except Exception as error:
        return response_out("error", str(error), 500, [])


@_token_billing.route("/subscriptions/device/status", methods=["POST"])
@require_permission('subscriptions.view_status')
def CheckSubscriptionStatus():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    _deviceImei = _payload['data']['device_imei']

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT subscription_status,start_date,start_counting_time FROM dll_device_subscriptions WHERE device_imei_number=%s AND subscription_status IN ('active', 'paused')",
                (str(_deviceImei),)
            )

            if cursor.rowcount == 1:
                _dataLink = cursor.fetchone()
                _subscription_status = _dataLink[0]
                _start_date = str(_dataLink[1])
                _start_time = str(_dataLink[2])

                return response_out("success", "Device Subscription Status Retrieved Successfully", 200, {"subscription_status": _subscription_status, "start_date": _start_date, "start_time": _start_time})

            elif cursor.rowcount == 0:
                return response_out("error", "Device subscription not found", 404, "")
            
@_token_billing.route("/subscriptions/device/renew", methods=["POST"])
@require_permission('subscriptions.renew')
def RenewSubscription():
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    _payload = request.get_json()

    _deviceImei = _payload['data']['device_imei']
    _token_billing_uid = _payload['data']['token_billing_uid']

    with dbconnect:
        with dbconnect.cursor() as cursor:
            cursor.execute(
                "SELECT subscription_status FROM dll_device_subscriptions WHERE device_imei_number=%s AND subscription_status IN ('expired', 'active')",
                (str(_deviceImei),)
            )

            if cursor.rowcount == 1:
                    now_kla    = datetime.now(_KLA)
                    current_time = now_kla.strftime("%H:%M:%S")
                    currentLocal_Date = now_kla.date().isoformat()
                    
                    cursor.execute("UPDATE dll_user_token_accounts SET token_status = %s WHERE token_billing_uid = %s;", ('active', str(_token_billing_uid),))

                    cursor.execute("UPDATE dll_device_subscriptions SET subscription_status = %s WHERE device_imei_number = %s", ('depleted', str(_deviceImei),))

                    cursor.execute(
                        "INSERT INTO dll_device_subscriptions (subscription_status, start_date, start_counting_time, device_imei_number, token_billing_uid) VALUES (%s, %s, %s, %s, %s)",
                        ('active', str(currentLocal_Date), str(current_time), str(_deviceImei), str(_token_billing_uid),)
                    )
                    dbconnect.commit()
                    return response_out("success", "Device Subscription Renewed Successfully", 200, "")

            elif cursor.rowcount == 0:
                    now_kla    = datetime.now(_KLA)
                    current_time = now_kla.strftime("%H:%M:%S")
                    currentLocal_Date = now_kla.date().isoformat()
                    
                    cursor.execute("UPDATE dll_user_token_accounts SET token_status = %s WHERE token_billing_uid = %s;", ('active', str(_token_billing_uid),))

                    cursor.execute("UPDATE dll_device_subscriptions SET subscription_status = %s WHERE device_imei_number = %s", ('depleted', str(_deviceImei),))

                    cursor.execute(
                        "INSERT INTO dll_device_subscriptions (subscription_status, start_date, start_counting_time, device_imei_number, token_billing_uid) VALUES (%s, %s, %s, %s, %s)",
                        ('active', str(currentLocal_Date), str(current_time), str(_deviceImei), str(_token_billing_uid),)
                    )
                    dbconnect.commit()
                    return response_out("success", "Device Subscription Started Successfully", 200, "")

# ── Auto-Renew settings ───────────────────────────────────────────────
# Per-client preference for automatically renewing device subscriptions from
# the client's existing wallet balance. These endpoints only read/write the
# preference; the actual automatic renewal runs in a separate worker (Phase 2).

_AUTO_RENEW_DEFAULTS = {
    "enabled": False,
    "paused": False,
    "target_hours": 50,
    "renewal_period": 1,
    "top_up_enabled": False,
    "top_up_token_uid": "",
    "top_up_quantity": 1,
    "momo_number": "",
    "daily_topup_limit": 1,
    "channels": "in_app",
    "consent": False,
}


@_token_billing.route("/subscriptions/auto-renew/<client_uid>", methods=["GET"])
def GetAutoRenewSettings(client_uid):
    """Return the client's auto-renew settings, or defaults if none saved yet."""
    try:
        dbconnect = psycopg2.connect(current_app.config['db_link'])
        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute(
                    "SELECT enabled, paused, target_hours, renewal_period, "
                    "top_up_enabled, top_up_token_uid, top_up_quantity, "
                    "momo_number, daily_topup_limit, channels, consent_at "
                    "FROM dll_auto_renew_settings WHERE client_uid=%s",
                    (str(client_uid),),
                )
                row = cursor.fetchone()
                if row is None:
                    data = dict(_AUTO_RENEW_DEFAULTS)
                    data["configured"] = False
                else:
                    data = {
                        "enabled": row[0],
                        "paused": row[1],
                        "target_hours": row[2],
                        "renewal_period": row[3],
                        "top_up_enabled": row[4],
                        "top_up_token_uid": row[5] or "",
                        "top_up_quantity": row[6] if row[6] is not None else 1,
                        "momo_number": row[7] or "",
                        "daily_topup_limit": row[8] if row[8] is not None else 1,
                        "channels": row[9] or "in_app",
                        "consent": row[10] is not None,
                        "configured": True,
                    }
                return response_out("success", "Auto-renew settings", 200, data)
    except Exception as error:
        return response_out("error", str(error), 500, "")


@_token_billing.route("/subscriptions/auto-renew", methods=["POST"])
def SaveAutoRenewSettings():
    """Create or update a client's auto-renew settings (upsert by client_uid)."""
    try:
        payload = request.get_json(silent=True) or {}
        data = payload.get('data') or {}

        client_uid = str(data.get('client_uid', '')).strip()
        if not client_uid:
            return response_out("error", "client_uid is required", 400, "")

        enabled = bool(data.get('enabled', False))
        paused = bool(data.get('paused', False))

        def _as_int(value, fallback):
            try:
                return int(value)
            except (TypeError, ValueError):
                return fallback

        target_hours = _as_int(data.get('target_hours', 50), 50)
        renewal_period = _as_int(data.get('renewal_period', 1), 1)
        if target_hours < 0:
            target_hours = 0
        if renewal_period < 1:
            renewal_period = 1

        # ── Auto top-up fields ─────────────────────────────────────────────
        top_up_enabled = bool(data.get('top_up_enabled', False))
        top_up_token_uid = str(data.get('top_up_token_uid', '')).strip()
        top_up_quantity = _as_int(data.get('top_up_quantity', 1), 1)
        if top_up_quantity < 1:
            top_up_quantity = 1
        momo_number = str(data.get('momo_number', '')).strip()
        daily_topup_limit = _as_int(data.get('daily_topup_limit', 1), 1)
        if daily_topup_limit < 1:
            daily_topup_limit = 1
        channels = str(data.get('channels', 'in_app')).strip() or 'in_app'
        # consent is sticky: once given it stays until explicitly withdrawn.
        consent = bool(data.get('consent', False))
        consent_clause = "NOW()" if consent else "NULL"

        dbconnect = psycopg2.connect(current_app.config['db_link'])
        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute(
                    f"""
                    INSERT INTO dll_auto_renew_settings
                        (client_uid, enabled, paused, target_hours, renewal_period,
                         top_up_enabled, top_up_token_uid, top_up_quantity,
                         momo_number, daily_topup_limit, channels,
                         consent_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            {consent_clause}, NOW())
                    ON CONFLICT (client_uid) DO UPDATE SET
                        enabled           = EXCLUDED.enabled,
                        paused            = EXCLUDED.paused,
                        target_hours      = EXCLUDED.target_hours,
                        renewal_period    = EXCLUDED.renewal_period,
                        top_up_enabled    = EXCLUDED.top_up_enabled,
                        top_up_token_uid  = EXCLUDED.top_up_token_uid,
                        top_up_quantity   = EXCLUDED.top_up_quantity,
                        momo_number       = EXCLUDED.momo_number,
                        daily_topup_limit = EXCLUDED.daily_topup_limit,
                        channels          = EXCLUDED.channels,
                        consent_at        = COALESCE(EXCLUDED.consent_at,
                                                     dll_auto_renew_settings.consent_at),
                        updated_at        = NOW()
                    """,
                    (client_uid, enabled, paused, target_hours, renewal_period,
                     top_up_enabled, top_up_token_uid, top_up_quantity,
                     momo_number, daily_topup_limit, channels),
                )
                dbconnect.commit()

        return response_out("success", "Auto-renew settings saved", 200, {
            "enabled": enabled,
            "paused": paused,
            "target_hours": target_hours,
            "renewal_period": renewal_period,
            "top_up_enabled": top_up_enabled,
            "top_up_token_uid": top_up_token_uid,
            "top_up_quantity": top_up_quantity,
            "momo_number": momo_number,
            "daily_topup_limit": daily_topup_limit,
            "channels": channels,
            "consent": consent,
            "configured": True,
        })
    except Exception as error:
        return response_out("error", str(error), 500, "")


@_token_billing.route("/subscriptions/auto-renew/run", methods=["POST"])
@require_permission('subscriptions.renew')
def RunAutoRenewSweep():
    """Manually trigger one auto-renew sweep (for testing or external cron).

    Body (optional): {"data": {"live": true|false}}. When 'live' is omitted the
    server's AUTO_RENEW_LIVE default is used; sending live:false forces a safe
    dry-run that only writes to dll_auto_renew_log.
    """
    try:
        from config import AUTO_RENEW_LIVE
        from .auto_renew_worker import run_auto_renew_sweep

        payload = request.get_json(silent=True) or {}
        data = payload.get('data') or {}
        live = data['live'] if isinstance(data.get('live'), bool) else AUTO_RENEW_LIVE

        summary = run_auto_renew_sweep(live=bool(live))
        return response_out("success", "Auto-renew sweep complete", 200, summary)
    except Exception as error:
        return response_out("error", str(error), 500, "")
