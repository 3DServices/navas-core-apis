"""
waswa_platform.py -- company-wide figures and client lookup for 3D Services staff.

Waswa's fleet tools read one client at a time, so a staff question such as
"How many active configured clients do we have?" had nothing to answer from:
Waswa searched the documents, found nothing and said to ask the technical
team. These two tools answer it from the same tables the CMS shows:

    platform_summary   how many clients are registered, configured, subscribed
                       and recently active -- each figure with its definition,
                       because "active" and "configured" each mean something
                       different on different CMS screens
    client_find        a client's id from its name, or from the name of one of
                       its users ("How many vehicles does Timothy Mwandha have?")

Both are read-only. Only 3D Services staff holding waswa.fleet_all_clients get
them (waswa_data_api.run_tool checks; assistant.py offers them to no one else).
"""

import logging
import time

from . import waswa_fleet

_log = logging.getLogger(__name__)

# Figures are read at most this often; a dashboard question asked twice in a
# minute does not scan the device register twice.
_CACHE_SECONDS = 120
_cache = {'at': 0.0, 'value': None}

_FIND_LIMIT = 10

PLATFORM_TOOLS = frozenset({'platform_summary', 'client_find'})

TOOL_SPECS = [
    {
        'type': 'function',
        'function': {
            'name': 'platform_summary',
            'description': (
                "3D Services staff only. Company-wide client figures across ALL "
                "clients: how many clients are registered, how many have "
                "configured (installed) units, how many have an active "
                "subscription, how many are 'active configured clients', how "
                "many logged in during the last 24 hours, and how many units "
                "are configured. Use it for any question about how many "
                "clients, customers or units the company has. Every figure "
                "comes with its definition: say which one you are giving."),
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'client_find',
            'description': (
                "3D Services staff only. Find a client's client_uid from the "
                "client's name, or from the name of one of its users. Use it "
                "when a staff member names a client instead of giving its id, "
                "then pass the client_uid to the fleet tools."),
            'parameters': {
                'type': 'object',
                'properties': {
                    'name': {'type': 'string',
                             'description': 'Client or user name, or part of it.'},
                },
                'required': ['name'],
            },
        },
    },
]


def _figure(count, definition):
    return {'count': count, 'definition': definition}


def platform_summary(conn):
    """The figures, read from Postgres and the device register (Cassandra)."""
    now = time.monotonic()
    if _cache['value'] is not None and now - _cache['at'] < _CACHE_SECONDS:
        return _cache['value']

    with conn.cursor() as cur:
        cur.execute("SELECT client_uid FROM dll_client_accounts "
                    "WHERE is_deleted = FALSE OR is_deleted IS NULL")
        registered = {str(r[0]) for r in cur.fetchall()}
        cur.execute("SELECT DISTINCT client_uid FROM dll_user_token_accounts "
                    "WHERE token_status = 'active'")
        subscribed = {str(r[0]) for r in cur.fetchall() if r[0]} & registered
        cur.execute("SELECT DISTINCT client_uid FROM dll_user_token_accounts "
                    "WHERE token_status = 'expired'")
        expired_only = ({str(r[0]) for r in cur.fetchall() if r[0]}
                        & registered) - subscribed
        # The RBAC screen's "Active Clients" card (rbac.py, stats/active-clients).
        cur.execute(
            "SELECT COUNT(DISTINCT ar.account_root) FROM dll_access_relay ar "
            "JOIN dll_client_accounts ca ON ar.account_root = ca.client_uid "
            "WHERE ar.last_login_at >= NOW() - INTERVAL '24 hours' "
            "AND ar.access_status = 'active' "
            "AND (ca.is_deleted = FALSE OR ca.is_deleted IS NULL)")
        logged_in = cur.fetchone()[0]

    result = {
        'found': True,
        # First, so it is read before the figures.
        'how_to_answer': (
            "NAVAS has no single field called 'active configured clients'. For "
            "that question answer in one or two sentences: the "
            "active_configured_clients count with its definition, AND for "
            "context 'out of N registered clients, M have configured units'. "
            "For any other question give the matching figure and its "
            "definition. These are company-wide counts, not one client's."),
        'registered_clients': _figure(
            len(registered),
            'client accounts in NAVAS that are not deleted (the Tenant Tower '
            '"total clients" card)'),
        'clients_with_active_subscription': _figure(
            len(subscribed),
            'registered clients with at least one active token subscription'),
        'clients_with_only_expired_subscriptions': _figure(
            len(expired_only),
            'registered clients whose subscriptions have all expired'),
        'clients_logged_in_last_24h': _figure(
            logged_in,
            'clients with at least one user who signed in during the last 24 '
            'hours (the RBAC "Active Clients" card)'),
    }

    try:
        session = waswa_fleet._cassandra()
        if session is None:
            raise waswa_fleet.FleetUnavailable('no Cassandra session')
        rows = session.execute(
            "SELECT device_imei, device_client FROM dll_device_basic_data")
        units = [(r.device_imei, str(r.device_client or '')) for r in rows
                 if r.device_imei]
    except Exception as error:      # noqa: BLE001 - the register, mostly
        _log.warning('platform_summary: device register unreadable: %s', error)
        result['configured_note'] = (
            'The device register could not be read just now, so the figures '
            'about configured units and active configured clients are missing. '
            'Say so; do not guess them.')
    else:
        configured = {client for _, client in units if client} & registered
        result['clients_with_configured_units'] = _figure(
            len(configured),
            'registered clients with at least one unit in the device register '
            '(configured devices)')
        result['active_configured_clients'] = _figure(
            len(configured & subscribed),
            'registered clients that have at least one configured unit AND an '
            'active subscription')
        result['configured_units'] = _figure(
            len(units), 'units in the device register (configured devices)')
        result['configured_units_without_a_client'] = _figure(
            sum(1 for _, client in units if not client),
            'configured units not assigned to any client')

    _cache.update(at=now, value=result)
    return result


def client_find(conn, name=None):
    """Clients whose name, or one of whose users' names, contains [name]."""
    text = ' '.join(str(name or '').split())[:80]
    if len(text) < 2:
        return {'found': False, 'reason': 'Give at least two letters of a name.'}
    pattern = '%' + text.replace('\\', '').replace('%', '').replace('_', '') + '%'
    with conn.cursor() as cur:
        cur.execute(
            "SELECT ca.client_uid, ca.client_name, NULL AS matched_user "
            "  FROM dll_client_accounts ca "
            " WHERE (ca.is_deleted = FALSE OR ca.is_deleted IS NULL) "
            "   AND (ca.client_name ILIKE %s OR ca.client_uid = %s) "
            "UNION "
            "SELECT ca.client_uid, ca.client_name, ar.display_name "
            "  FROM dll_access_relay ar "
            "  JOIN dll_client_accounts ca ON ca.client_uid = ar.account_root "
            " WHERE (ca.is_deleted = FALSE OR ca.is_deleted IS NULL) "
            "   AND ar.access_status = 'active' "
            "   AND (ar.display_name ILIKE %s OR ar.account_uid = %s) "
            # Given an id, the model looked it up here and was told "no client
            # named like that" -- so an id (a client's or one of its users')
            # is matched exactly too.
            "LIMIT %s", (pattern, text, pattern, text, _FIND_LIMIT + 1))
        rows = cur.fetchall()
    # One entry per client: a client matched by its own name AND by a user's
    # name is still one client (it was offered as "two accounts").
    by_uid = {}
    for uid, client_name, user in rows:
        entry = by_uid.setdefault(str(uid), {'client_uid': str(uid),
                                             'client_name': client_name,
                                             'matched_user': None})
        entry['matched_user'] = entry['matched_user'] or user
    clients = list(by_uid.values())
    if not clients:
        return {'found': False,
                'reason': f'No registered client or client user is named like "{text}".'}
    out = {'found': True, 'clients': clients[:_FIND_LIMIT]}
    if len(clients) > 1:
        out['note'] = ('More than one match: ask which client is meant, unless '
                       'the question makes it clear.')
    return out


def dispatch(name, arguments, conn):
    if name == 'platform_summary':
        return platform_summary(conn)
    if name == 'client_find':
        return client_find(conn, **{k: v for k, v in (arguments or {}).items()
                                    if k == 'name'})
    return None
