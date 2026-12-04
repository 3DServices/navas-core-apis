"""
waswa_drivers_fuel.py -- Waswa answers 3D Services staff about every
client's drivers and fuel refills.

Asked "which clients have drivers assigned to their vehicles, and which
vehicle?", Waswa had no tool that read drivers or refills, so it said the
platform does not hold that. It does (dll_drivers, dll_driver_assignments,
dll_fuel_issues). These tools read the same tables, through the same rules,
as the CMS's Driver & Fuel Monitor (staff_monitor.py):

    driver_fuel_overview   per client: drivers, permits, refills, losses
    driver_assignments     drivers and the vehicle each one is on now
    fuel_refills           refills with vehicle, driver, litres, cost,
                           checks and review, and totals per client
    driver_fuel_alerts     recent refills, flagged refills, confirmed fuel
                           losses, voided refills and permits expiring

All read-only. Offered only to 3D Services staff who may read every client
(waswa.fleet_all_clients); the data API also checks drivers.monitor for the
driver tools and fuel.monitor for the fuel tools (platform admins pass), and
records each read in the CMS audit only -- never in the client's own audit,
so clients are not told staff looked (as in the Monitor).

Driver details given to the model: name, status, phone, employee number,
permit number, classes and expiry, and vehicle. National ID, iButton,
emergency contacts and notes are left out: the model's answer does not need
them, and they would leave the platform in the request to the model provider.
Staff see them in the Monitor.
"""

from datetime import datetime, timedelta

import psycopg2.extras

from . import driver_rules, fuel_rules, staff_monitor as sm

DRIVERS = sm.DRIVERS
FUEL = sm.FUEL

LIST_LIMIT = 100
DAYS_DEFAULT = 30
DAYS_MAX = 366
ALERT_LIMIT = 40

# Which permission each tool needs (any one of them).
TOOL_PERMS = {
    'driver_fuel_overview': (DRIVERS, FUEL),
    'driver_assignments': (DRIVERS,),
    'fuel_refills': (FUEL,),
    'driver_fuel_alerts': (DRIVERS, FUEL),
}
TOOLS = frozenset(TOOL_PERMS)

_CLIENT = {'type': 'string', 'description': "One client's client_uid (client_find gives it from a name). Leave out for every client."}

TOOL_SPECS = [
    {
        'type': 'function',
        'function': {
            'name': 'driver_fuel_overview',
            'description': (
                "3D Services staff only. Per client: how many drivers (active, "
                "suspended, blacklisted, inactive, active without a vehicle), "
                "permits expiring within 30 days or expired, and fuel refills "
                "in the last N days (count, litres, cost, flagged, waiting for "
                "review, confirmed losses). Use for 'which clients use "
                "drivers / record fuel', totals, or who needs attention."),
            'parameters': {'type': 'object', 'properties': {
                'days': {'type': 'integer', 'description': 'Fuel period in days, default 30.'},
            }},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'driver_assignments',
            'description': (
                "3D Services staff only. Clients' drivers and the vehicle each "
                "is assigned to now (vehicle name and IMEI, since when), with "
                "status, phone, permit number and expiry. Use for 'which "
                "clients have drivers assigned', 'who drives vehicle X', "
                "'which drivers have no vehicle', 'whose permit expires'."),
            'parameters': {'type': 'object', 'properties': {
                'client_uid': _CLIENT,
                'assigned': {'type': 'string', 'enum': ['any', 'yes', 'no'],
                             'description': "yes: only drivers on a vehicle now; no: only drivers without one."},
                'status': {'type': 'string', 'enum': list(driver_rules.STATUSES)},
                'query': {'type': 'string', 'description': 'Part of a driver name, phone, permit number or vehicle name.'},
            }},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fuel_refills',
            'description': (
                "3D Services staff only. Fuel refills recorded by clients: "
                "when, vehicle, driver, litres, cost, station, the checks "
                "against the tracker, and review (open, explained, "
                "confirmed_loss), newest first, with totals per client."),
            'parameters': {'type': 'object', 'properties': {
                'client_uid': _CLIENT,
                'days': {'type': 'integer', 'description': 'Last N days, default 30 (ignored when from is given).'},
                'from': {'type': 'string', 'description': 'YYYY-MM-DD'},
                'to': {'type': 'string', 'description': 'YYYY-MM-DD'},
                'review': {'type': 'string', 'enum': ['open', 'explained', 'confirmed_loss', 'flagged']},
                'query': {'type': 'string', 'description': 'Part of a driver name, vehicle name or station.'},
            }},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'driver_fuel_alerts',
            'description': (
                "3D Services staff only. Recent driver and fuel events across "
                "clients, newest first: fuel refills, flagged refills (with "
                "why), confirmed fuel losses, voided refills, permits expiring "
                "or expired."),
            'parameters': {'type': 'object', 'properties': {
                'days': {'type': 'integer', 'description': 'Look back N days, default 7, at most 92.'},
                'kind': {'type': 'string', 'enum': [sm.REFILL, sm.REFILL_FLAGGED, sm.FUEL_LOSS,
                                                     sm.REFILL_VOIDED, sm.PERMIT_EXPIRING, sm.PERMIT_EXPIRED]},
            }},
        },
    },
]


# The same tools for a client's own users (the OLIWA console and mobile app):
# no client_uid -- the data API pins them to the caller's own company -- and
# words for a fleet owner rather than for 3D Services staff.
_CUSTOMER_TEXT = {
    'driver_fuel_overview': (
        "This account's drivers and fuel at a glance: how many drivers "
        "(active, suspended, blacklisted, inactive, active without a vehicle), "
        "permits expiring within 30 days or expired, and fuel refills in the "
        "last N days (count, litres, cost, flagged, waiting for review, "
        "confirmed losses)."),
    'driver_assignments': (
        "This account's drivers and the vehicle each one is assigned to now "
        "(since when), with status, phone, employee number, permit number, "
        "classes and expiry. Use for 'who drives vehicle X', 'which drivers "
        "have no vehicle', 'whose permit expires', or a driver's details."),
    'fuel_refills': (
        "This account's fuel refills: when, vehicle, driver, litres, cost, "
        "station, payment, km per litre, problems found against the tracker, "
        "and review (open, explained, confirmed_loss), newest first, with "
        "totals. Use for fuel spend, litres, refills per vehicle or driver, "
        "flagged refills and fuel losses."),
    'driver_fuel_alerts': (
        "This account's recent driver and fuel events, newest first: fuel "
        "refills, flagged refills (with why), confirmed fuel losses, voided "
        "refills, driver permits expiring or expired."),
}


_OWN_ONLY = {'type': 'string', 'description': "Not needed: only this account's own records can be read."}


def _customer_specs():
    """client_uid stays, described as not needed: without it a customer who
    named another client's id had it put in a search (see assistant._tools_for);
    with it the data API ignores the id and says so."""
    specs = []
    for spec in TOOL_SPECS:
        fn = spec['function']
        props = dict(fn['parameters']['properties'])
        props['client_uid'] = _OWN_ONLY
        specs.append({'type': 'function', 'function': {
            'name': fn['name'],
            'description': _CUSTOMER_TEXT[fn['name']],
            'parameters': {'type': 'object', 'properties': props},
        }})
    return specs


CUSTOMER_TOOL_SPECS = _customer_specs()


def _int(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _text(value, limit=80):
    return ' '.join(str(value or '').split())[:limit]


def _search(items, query, fields):
    """Items whose fields contain [query], and the query when it matched none.

    The model passes words from the question as the search ("driver", "fuel",
    "vehicle"): matching nothing, the tool said "no drivers" and the model
    told a customer they had none. A search that matches nothing is ignored
    instead, and the result says so."""
    if not query:
        return items, None
    hits = [i for i in items if any(query in str(v or '').lower() for v in fields(i))]
    if hits or not items:
        return hits, None
    return items, query


def _cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def _names(cur):
    cur.execute("SELECT client_uid, client_name FROM dll_client_accounts")
    return {r['client_uid']: r['client_name'] or r['client_uid'] for r in cur.fetchall()}


def _now():
    return sm._now()


def _vehicle_names(imeis):
    return sm._vehicle_names(imeis)


# ── tools ────────────────────────────────────────────────────────────────────

def _own_overview(rows, days, since, now):
    """A client's own figures (only_client): no other client, no platform count."""
    row = rows[0] if rows else None
    if row is None:
        return {'found': False, 'reason': 'Your account could not be found.'}
    row.pop('attention', None)
    out = {'found': True,
           'fuel_period': {'days': days, 'from': since.date().isoformat(), 'to': now.date().isoformat()},
           'drivers': row['drivers'], 'fuel': row['fuel'],
           'note': 'Drivers are as of now; fuel covers the period, voided refills not counted. '
                   'Times are East Africa Time; costs in UGX.'}
    if not row['drivers']['total'] and not row['fuel']['refills']:
        out['reason'] = 'No drivers are registered and no fuel refills were recorded in this period.'
    return out


def driver_fuel_overview(conn, allowed, days=None, only_client=None):
    days = _int(days, DAYS_DEFAULT, 1, DAYS_MAX)
    now = _now()
    since = datetime.combine(now.date() - timedelta(days=days - 1), datetime.min.time())
    # A client's own call reads its own rows only, in SQL -- never every
    # client's to filter afterwards.
    only = " AND client_uid = %s" if only_client else ""
    only_d = " WHERE d.client_uid = %s" if only_client else ""
    own = [only_client] if only_client else []
    with _cursor(conn) as cur:
        cur.execute("""SELECT client_uid, client_name FROM dll_client_accounts
                        WHERE (is_deleted = FALSE OR is_deleted IS NULL)""" + only, own)
        clients = cur.fetchall()
        drivers, fuel = [], []
        if DRIVERS in allowed:
            cur.execute("""SELECT d.client_uid, d.status, d.permit_expiry,
                                  EXISTS (SELECT 1 FROM dll_driver_assignments a
                                           WHERE a.driver_uid = d.driver_uid
                                             AND a.ended_at IS NULL) AS assigned
                             FROM dll_drivers d""" + only_d, own)
            drivers = cur.fetchall()
        if FUEL in allowed:
            cur.execute("""SELECT client_uid, litres, total_cost, review_state, flags, issued_at
                             FROM dll_fuel_issues
                            WHERE voided_at IS NULL AND issued_at >= %s""" + only,
                        [since] + own)
            fuel = cur.fetchall()
    rows = sm.overview_rows(clients, drivers, fuel, now.date())
    if only_client:
        return _own_overview(rows, days, since, now)
    used = [r for r in rows if r['drivers']['total'] or r['fuel']['refills']]
    for r in used:
        if DRIVERS not in allowed:
            r.pop('drivers')
        if FUEL not in allowed:
            r.pop('fuel')
        r.pop('attention', None)
    out = {
        'fuel_period': {'days': days, 'from': since.date().isoformat(), 'to': now.date().isoformat()},
        'clients_registered': len(rows),
        'clients_with_drivers_or_refills': len(used),
        'clients': used,
        'note': ('Clients with no drivers and no refills in the period are left '
                 'out of the list. Times are East Africa Time.'),
    }
    if DRIVERS not in allowed:
        out['not_shown'] = 'Driver figures: this staff member does not have drivers.monitor.'
    if FUEL not in allowed:
        out['not_shown'] = 'Fuel figures: this staff member does not have fuel.monitor.'
    return out


def driver_assignments(conn, allowed, client_uid=None, assigned=None, status=None, query=None):
    client = _text(client_uid)
    status = _text(status).lower()
    assigned = _text(assigned).lower() or 'any'
    query = _text(query).lower()
    # assigned_at is stamped NOW() (UTC): shown in EAT, like everything else.
    sql = f"""SELECT d.driver_uid, d.client_uid, d.full_name, d.phone, d.employee_number,
                    d.permit_number, d.permit_classes, d.permit_expiry, d.status,
                    a.device_imei AS current_imei, {sm._local('a.assigned_at')} AS assigned_at
               FROM dll_drivers d
               LEFT JOIN dll_driver_assignments a
                 ON a.driver_uid = d.driver_uid AND a.ended_at IS NULL
              WHERE TRUE"""
    args = []
    if client:
        sql += " AND d.client_uid = %s"
        args.append(client)
    if status in driver_rules.STATUSES:
        sql += " AND d.status = %s"
        args.append(status)
    if assigned == 'yes':
        sql += " AND a.device_imei IS NOT NULL"
    elif assigned == 'no':
        sql += " AND a.device_imei IS NULL"
    sql += " ORDER BY d.client_uid, LOWER(d.full_name)"
    with _cursor(conn) as cur:
        names = _names(cur)
        if client and client not in names:
            return {'found': False, 'reason': f'No client with id {client}. Use client_find for a name.'}
        cur.execute(sql, args)
        rows = cur.fetchall()
    vehicles = _vehicle_names(r['current_imei'] for r in rows)
    today = _now().date()
    drivers = []
    for r in rows:
        imei = r['current_imei']
        d = {
            'client_uid': r['client_uid'],
            'client_name': names.get(r['client_uid'], r['client_uid']),
            'driver_name': r['full_name'],
            'status': r['status'],
            'phone': r['phone'],
            'employee_number': r['employee_number'],
            'permit_number': r['permit_number'],
            'permit_classes': [c for c in str(r['permit_classes'] or '').split(',') if c],
            'permit_expiry': r['permit_expiry'].isoformat() if r['permit_expiry'] else None,
            'permit_state': driver_rules.permit_state(r['permit_expiry'], today),
            'vehicle_name': vehicles.get(imei, imei) if imei else None,
            'vehicle_imei': imei,
            'assigned_since': r['assigned_at'].isoformat() if r['assigned_at'] else None,
        }
        drivers.append(d)
    drivers, unmatched = _search(drivers, query, lambda d: (
        d['driver_name'], d['phone'], d['permit_number'], d['vehicle_name'], d['vehicle_imei']))
    by_client = {}
    for d in drivers:
        c = by_client.setdefault(d['client_uid'], {'client_uid': d['client_uid'],
                                                   'client_name': d['client_name'],
                                                   'drivers': 0, 'on_a_vehicle': 0})
        c['drivers'] += 1
        c['on_a_vehicle'] += 1 if d['vehicle_imei'] else 0
    out = {'found': bool(drivers), 'total_drivers': len(drivers),
           'clients': sorted(by_client.values(), key=lambda c: c['client_name'].lower()),
           'drivers': drivers[:LIST_LIMIT]}
    if len(drivers) > LIST_LIMIT:
        out['note'] = f'Only the first {LIST_LIMIT} of {len(drivers)} drivers are listed; the per-client counts cover all.'
    if unmatched:
        out['search_ignored'] = (f'Nothing matched "{unmatched}", so every driver is listed. '
                                 'Answer from this list.')
    if not drivers:
        if status or query or assigned != 'any':
            out['reason'] = ('No drivers on a vehicle right now.' if assigned == 'yes' and not (status or query)
                             else 'No drivers match.')
        elif client:
            out['reason'] = 'No drivers are registered for this account yet.'
        else:
            out['reason'] = 'No client has registered a driver yet.'
    return out


def fuel_refills(conn, allowed, client_uid=None, days=None, review=None, query=None, **dates):
    client = _text(client_uid)
    review = _text(review).lower()
    query = _text(query).lower()
    today = _now().date()
    start = driver_rules.parse_date(dates.get('from')) if dates.get('from') else None
    end = driver_rules.parse_date(dates.get('to')) if dates.get('to') else None
    end = end or today
    if start is None:
        start = end - timedelta(days=_int(days, DAYS_DEFAULT, 1, DAYS_MAX) - 1)
    if end < start:
        start, end = end, start
    if (end - start).days > DAYS_MAX:
        start = end - timedelta(days=DAYS_MAX)
    from .fuel_registry import _ISSUE_SELECT
    sql = _ISSUE_SELECT + """ WHERE f.voided_at IS NULL
                                AND f.issued_at >= %s AND f.issued_at < %s"""
    args = [datetime.combine(start, datetime.min.time()),
            datetime.combine(end + timedelta(days=1), datetime.min.time())]
    if client:
        sql += " AND f.client_uid = %s"
        args.append(client)
    if review in ('open', 'explained', 'confirmed_loss'):
        sql += " AND f.review_state = %s"
        args.append(review)
    sql += " ORDER BY f.issued_at DESC"
    with _cursor(conn) as cur:
        names = _names(cur)
        if client and client not in names:
            return {'found': False, 'reason': f'No client with id {client}. Use client_find for a name.'}
        cur.execute(sql, args)
        rows = cur.fetchall()
    vehicles = _vehicle_names(r['device_imei'] for r in rows)
    refills = []
    for r in rows:
        codes = sm._codes(r.get('flags'))
        problems = [fuel_rules.FLAGS[c][1] for c in codes
                    if fuel_rules.FLAGS.get(c, ('notice',))[0] == 'discrepancy']
        if review == 'flagged' and not problems:
            continue
        item = {
            'client_uid': r['client_uid'],
            'client_name': names.get(r['client_uid'], r['client_uid']),
            'issued_at': r['issued_at'].isoformat() if r['issued_at'] else None,
            'vehicle_name': vehicles.get(r['device_imei'], r['device_imei']),
            'vehicle_imei': r['device_imei'],
            'driver_name': r.get('driver_name'),
            'litres': fuel_rules._float(r.get('litres')),
            'total_cost_ugx': fuel_rules._float(r.get('total_cost')),
            'full_tank': bool(r.get('full_tank')),
            'station': r.get('station_name'),
            'payment_method': r.get('payment_method'),
            'km_per_l': fuel_rules._float(r.get('km_per_l')),
            'problems_found': problems,
            'review_state': r.get('review_state'),
            'review_note': r.get('review_note'),
        }
        refills.append(item)
    refills, unmatched = _search(refills, query, lambda f: (
        f['driver_name'], f['vehicle_name'], f['station']))
    totals = {}
    for f in refills:
        t = totals.setdefault(f['client_uid'], {'client_uid': f['client_uid'],
                                               'client_name': f['client_name'],
                                               'refills': 0, 'litres': 0.0, 'cost_ugx': 0.0,
                                               'flagged': 0, 'waiting_for_review': 0,
                                               'confirmed_losses': 0})
        t['refills'] += 1
        t['litres'] += f['litres'] or 0
        t['cost_ugx'] += f['total_cost_ugx'] or 0
        t['flagged'] += 1 if f['problems_found'] else 0
        t['waiting_for_review'] += 1 if f['review_state'] == 'open' else 0
        t['confirmed_losses'] += 1 if f['review_state'] == 'confirmed_loss' else 0
    for t in totals.values():
        t['litres'] = round(t['litres'], 1)
        t['cost_ugx'] = round(t['cost_ugx'])
    out = {'found': bool(refills),
           'period': {'from': start.isoformat(), 'to': end.isoformat()},
           'total_refills': len(refills),
           'per_client': sorted(totals.values(), key=lambda t: -t['cost_ugx']),
           'refills': refills[:LIST_LIMIT],
           'note': 'Voided refills are not counted. Times are East Africa Time; costs in UGX.'}
    if len(refills) > LIST_LIMIT:
        out['note'] += f' Only the newest {LIST_LIMIT} of {len(refills)} refills are listed; the totals cover all.'
    if unmatched:
        out['search_ignored'] = (f'Nothing matched "{unmatched}", so every refill in the '
                                 'period is listed. Answer from this list.')
    if not refills:
        out['reason'] = 'No fuel refills match in this period.'
    return out


def driver_fuel_alerts(conn, allowed, days=None, kind=None, only_client=None):
    days = _int(days, 7, 1, sm.ALERT_DAYS_MAX)
    kind = _text(kind)
    now = _now()
    since = now - timedelta(days=days)
    own = [only_client] if only_client else []
    found = []
    with _cursor(conn) as cur:
        if FUEL in allowed:
            created, reviewed, voided = (sm._local('f.created_at'), sm._local('f.reviewed_at'),
                                         sm._local('f.voided_at'))
            cur.execute(
                f"""SELECT f.issue_uid, f.client_uid, f.device_imei, f.driver_uid,
                           d.full_name AS driver_name, f.litres, f.total_cost,
                           f.flags, f.issued_at, {created} AS created_at,
                           f.review_state, f.review_note,
                           {reviewed} AS reviewed_at, {voided} AS voided_at, f.void_reason
                      FROM dll_fuel_issues f
                      LEFT JOIN dll_drivers d ON d.driver_uid = f.driver_uid
                     WHERE ({created} >= %s OR {reviewed} >= %s OR {voided} >= %s)"""
                + (" AND f.client_uid = %s" if only_client else ""),
                [since, since, since] + own)
            found += sm.fuel_alerts(cur.fetchall(), since)
        if DRIVERS in allowed:
            cur.execute(
                """SELECT d.driver_uid, d.client_uid, d.full_name, d.status,
                          d.permit_expiry, a.device_imei AS current_imei
                     FROM dll_drivers d
                     LEFT JOIN dll_driver_assignments a
                       ON a.driver_uid = d.driver_uid AND a.ended_at IS NULL
                    WHERE d.status = ANY(%s) AND d.permit_expiry <= %s"""
                + (" AND d.client_uid = %s" if only_client else ""),
                [list(driver_rules.REMINDED_STATUSES),
                 now.date() + timedelta(days=driver_rules.REMINDER_DAYS[0])] + own)
            found += sm.permit_alerts(cur.fetchall(), now.date(), since)
        names = _names(cur)
    if kind:
        found = [a for a in found if a['kind'] == kind]
    top = sorted(found, key=lambda a: a['at'], reverse=True)[:ALERT_LIMIT]
    alerts = sm.finish_alerts(top, names, _vehicle_names(a.get('device_imei') for a in top), ALERT_LIMIT)
    for a in alerts:
        for key in ('id', 'issue_uid', 'driver_uid', 'flags'):
            a.pop(key, None)
    out = {'found': bool(alerts), 'since': since.isoformat(timespec='minutes'),
           'total': len(found), 'alerts': alerts,
           'note': 'Times are East Africa Time; costs in UGX.'}
    if len(found) > ALERT_LIMIT:
        out['note'] += f' Only the newest {ALERT_LIMIT} of {len(found)} are listed.'
    if not alerts:
        out['reason'] = f'No driver or fuel events in the last {days} days.'
    missing = [p for p in (DRIVERS, FUEL) if p not in allowed]
    if missing:
        out['not_shown'] = f'Alerts needing {missing[0]} are not shown to this staff member.'
    return out


_DISPATCH = {
    'driver_fuel_overview': (driver_fuel_overview, {'days'}),
    'driver_assignments': (driver_assignments, {'client_uid', 'assigned', 'status', 'query'}),
    'fuel_refills': (fuel_refills, {'client_uid', 'days', 'from', 'to', 'review', 'query'}),
    'driver_fuel_alerts': (driver_fuel_alerts, {'days', 'kind'}),
}


def allowed_for(who, is_platform_admin):
    """The monitor permissions this caller holds (platform admins: both)."""
    if is_platform_admin:
        return {DRIVERS, FUEL}
    granted = (who or {}).get('_granted') or set()
    return {p for p in (DRIVERS, FUEL) if p in granted}


def refusal(name, allowed):
    """Why this caller may not run [name], or None."""
    needed = TOOL_PERMS[name]
    if any(p in allowed for p in needed):
        return None
    return {'found': False,
            'reason': ('Driver and fuel records are only for 3D Services staff '
                       f"with the {' or '.join(needed)} permission. Say you "
                       'cannot share them and that an administrator can grant it.')}


def dispatch(name, arguments, conn, allowed, only_client=None):
    """Run a tool. only_client: a client's own call -- whatever client_uid the
    model passed, it reads this client and no other."""
    fn, keys = _DISPATCH[name]
    args = {k: v for k, v in (arguments or {}).items() if k in keys}
    if only_client:
        args.pop('client_uid', None)
        if 'client_uid' in keys:
            args['client_uid'] = only_client
        else:
            args['only_client'] = only_client
    return fn(conn, allowed, **args)


def audit_target(name, arguments):
    """What a read covered, for the CMS audit entry."""
    client = _text((arguments or {}).get('client_uid'))
    return client or 'all clients'
