"""
Staff monitoring of clients' drivers and fuel refills, for the CMS.

Read-only. 3D Services staff see every client's drivers (all their details,
photo included) and fuel refills (receipt photo included), and an alert feed
of what happened across all clients. Nothing here changes a client's records.

Clients are not told: opening a client's drivers or refills is written to the
audit trail with no tenant (tenant_id NULL, the client in meta), so it shows
in the CMS audit only -- a client's own audit list (GET /audit/events) is
limited to its own tenant_id.

Customer logins never reach these routes: require_staff refuses them, and
access_guard lists /staff/ among the staff-only prefixes.

  GET /staff/monitor/overview?days=30
        one row per client: driver counts and the period's refills
  GET /staff/monitor/alerts?since=&limit=
        refills recorded, refills flagged, confirmed fuel losses, voided
        refills and permits expiring or expired, newest first
  GET /staff/monitor/clients/<client_uid>/drivers?status=&q=
  GET /staff/monitor/clients/<client_uid>/drivers/<driver_uid>/photo
  GET /staff/monitor/clients/<client_uid>/scorecards?start_date=&end_date=
  GET /staff/monitor/clients/<client_uid>/fuel/issues?device_imei=&driver_uid=
        &from=&to=&review=&voided=&limit=
  GET /staff/monitor/clients/<client_uid>/fuel/summary?from=&to=
  GET /staff/monitor/clients/<client_uid>/fuel/issues/<issue_uid>/receipt

Permissions: drivers.monitor for the driver routes, fuel.monitor for the fuel
routes, either for the overview and the alerts (migration 068). Platform
admins pass without them.
"""

import logging
import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg2.extras
from flask import Blueprint, g, request, send_file

from . import db_pool, driver_rules, fuel_rules
from .globals import _is_platform_admin, log_audit_event, reply, require_staff

staff_monitor_bp = Blueprint('staff_monitor', __name__)
log = logging.getLogger('staff_monitor')

KAMPALA = ZoneInfo('Africa/Kampala')

DRIVERS = 'drivers.monitor'
FUEL = 'fuel.monitor'

OVERVIEW_DAYS_DEFAULT = 30
OVERVIEW_DAYS_MAX = 366
ALERT_DAYS_DEFAULT = 30
ALERT_DAYS_MAX = 92
ALERT_LIMIT_DEFAULT = 200
ALERT_LIMIT_MAX = 500

_NO_CLIENT = 'Client not found.'

# Alert kinds, and how serious each is for the CMS: info | warn | alarm.
REFILL = 'fuel_refill'
REFILL_FLAGGED = 'fuel_refill_flagged'
FUEL_LOSS = 'fuel_loss'
REFILL_VOIDED = 'fuel_refill_voided'
PERMIT_EXPIRING = 'permit_expiring'
PERMIT_EXPIRED = 'permit_expired'
SEVERITY = {
    REFILL: 'info',
    REFILL_FLAGGED: 'warn',
    FUEL_LOSS: 'alarm',
    REFILL_VOIDED: 'warn',
    PERMIT_EXPIRING: 'warn',
    PERMIT_EXPIRED: 'alarm',
}


def _now():
    """Local (EAT) time, naive, as the fuel and driver tables store it."""
    return datetime.now(KAMPALA).replace(tzinfo=None)


@contextmanager
def _cursor():
    # Every statement in this module is a SELECT (db_pool.connect's rule).
    connection = db_pool.connect(readonly=True)
    try:
        with connection:
            with connection.cursor(
                    cursor_factory=psycopg2.extras.RealDictCursor) as cursor:
                yield cursor
    finally:
        connection.close()


def _local(column):
    """SQL for a NOW()-stamped column (stored in the database's time zone,
    UTC) as naive EAT, the time issued_at and the app use."""
    return (f"(({column} AT TIME ZONE current_setting('TimeZone')) "
            f"AT TIME ZONE 'Africa/Kampala')")


def _audit(action, client_uid, meta=None):
    """CMS-only audit entry: no tenant, so the client never sees it."""
    try:
        log_audit_event(actor=g.current_user['account_uid'], action=action,
                        obj=client_uid, domain='CLIENT', tenant_id=None,
                        meta=dict(meta or {}, client_uid=client_uid))
    except Exception:                   # noqa: BLE001 -- never fail the read
        log.exception('staff monitor audit failed')


def _client_name(cur, client_uid):
    """The client's name, or None when there is no such (live) client."""
    cur.execute(
        """SELECT client_name FROM dll_client_accounts
            WHERE client_uid = %s AND (is_deleted = FALSE OR is_deleted IS NULL)""",
        (client_uid,))
    row = cur.fetchone()
    return (row['client_name'] or client_uid) if row else None


def _int_arg(name, default, low, high):
    try:
        return max(low, min(high, int(request.args.get(name) or default)))
    except ValueError:
        return default


def _vehicle_names(imeis):
    imeis = sorted({i for i in imeis if i})
    if not imeis:
        return {}
    try:
        from .fuel_registry import _device_names
        return _device_names(imeis)
    except Exception:                   # noqa: BLE001 -- names are a nicety
        return {i: i for i in imeis}


def _iso(value):
    return value.isoformat() if value else None


def _codes(text):
    """The flag codes stored on a refill ('a,b' -> ['a', 'b'])."""
    return [c for c in str(text or '').split(',') if c]


# ── overview ─────────────────────────────────────────────────────────────────

def overview_rows(clients, drivers, fuel, today):
    """One row per client, worst first.

    clients  [{client_uid, client_name}]
    drivers  [{client_uid, status, permit_expiry, assigned}] every driver
    fuel     [{client_uid, litres, total_cost, review_state, flags,
               issued_at}] the period's refills that are not voided
    """
    rows = {}
    for c in clients:
        rows[c['client_uid']] = {
            'client_uid': c['client_uid'],
            'client_name': c['client_name'] or c['client_uid'],
            'drivers': {'total': 0, 'active': 0, 'suspended': 0, 'blacklisted': 0,
                        'inactive': 0, 'active_without_vehicle': 0,
                        'permits_expiring': 0, 'permits_expired': 0},
            'fuel': {'refills': 0, 'litres': 0.0, 'cost': 0.0, 'flagged': 0,
                     'open_reviews': 0, 'confirmed_losses': 0,
                     'last_refill_at': None},
        }
    for d in drivers:
        row = rows.get(d['client_uid'])
        if row is None:
            continue
        counts = row['drivers']
        counts['total'] += 1
        status = d.get('status')
        if status in counts:
            counts[status] += 1
        if status == 'active' and not d.get('assigned'):
            counts['active_without_vehicle'] += 1
        # Only drivers who may drive: a blacklisted or inactive driver's
        # permit is nobody's problem.
        if status in driver_rules.REMINDED_STATUSES:
            state = driver_rules.permit_state(d.get('permit_expiry'), today)
            if state == 'expiring':
                counts['permits_expiring'] += 1
            elif state == 'expired':
                counts['permits_expired'] += 1
    for f in fuel:
        row = rows.get(f['client_uid'])
        if row is None:
            continue
        totals = row['fuel']
        totals['refills'] += 1
        totals['litres'] += float(f['litres'] or 0)
        totals['cost'] += float(f['total_cost'] or 0)
        if fuel_rules.review_state_for(_codes(f.get('flags'))) == 'open':
            totals['flagged'] += 1
        if f.get('review_state') == 'open':
            totals['open_reviews'] += 1
        elif f.get('review_state') == 'confirmed_loss':
            totals['confirmed_losses'] += 1
        at = f.get('issued_at')
        if at and (totals['last_refill_at'] is None or at > totals['last_refill_at']):
            totals['last_refill_at'] = at
    for row in rows.values():
        row['fuel']['litres'] = round(row['fuel']['litres'], 1)
        row['fuel']['cost'] = round(row['fuel']['cost'])
        row['fuel']['last_refill_at'] = _iso(row['fuel']['last_refill_at'])
        d, f = row['drivers'], row['fuel']
        row['attention'] = (f['confirmed_losses'] + f['open_reviews']
                            + d['permits_expired'] + d['permits_expiring'])

    def order(r):
        return (-r['attention'], -r['fuel']['refills'], -r['drivers']['total'],
                r['client_name'].lower())
    return sorted(rows.values(), key=order)


@staff_monitor_bp.route('/staff/monitor/overview', methods=['GET'])
@require_staff(DRIVERS, FUEL)
def overview():
    days = _int_arg('days', OVERVIEW_DAYS_DEFAULT, 1, OVERVIEW_DAYS_MAX)
    now = _now()
    since = datetime.combine(now.date() - timedelta(days=days - 1), datetime.min.time())
    try:
        with _cursor() as cur:
            cur.execute(
                """SELECT client_uid, client_name FROM dll_client_accounts
                    WHERE is_deleted = FALSE OR is_deleted IS NULL""")
            clients = cur.fetchall()
            cur.execute(
                """SELECT d.client_uid, d.status, d.permit_expiry,
                          EXISTS (SELECT 1 FROM dll_driver_assignments a
                                   WHERE a.driver_uid = d.driver_uid
                                     AND a.ended_at IS NULL) AS assigned
                     FROM dll_drivers d""")
            drivers = cur.fetchall()
            cur.execute(
                """SELECT client_uid, litres, total_cost, review_state, flags,
                          issued_at
                     FROM dll_fuel_issues
                    WHERE voided_at IS NULL AND issued_at >= %s""", (since,))
            fuel = cur.fetchall()
        return reply('success', 200, 'Client driver and fuel overview', {
            'days': days,
            'from': since.date().isoformat(),
            'to': now.date().isoformat(),
            'clients': overview_rows(clients, drivers, fuel, now.date()),
        })
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor overview failed')
        return reply('error', 500, 'Could not load the overview.', '')


# ── alerts ───────────────────────────────────────────────────────────────────

def fuel_alerts(rows, since):
    """Alerts from refill rows (with driver_name), each at or after since.

    A refill gives up to three: recorded (flagged when a discrepancy opened
    a review), voided, and a confirmed loss when its review said so."""
    alerts = []
    for r in rows:
        codes = _codes(r.get('flags'))
        base = {
            'client_uid': r['client_uid'],
            'issue_uid': r['issue_uid'],
            'device_imei': r.get('device_imei'),
            'driver_uid': r.get('driver_uid'),
            'driver_name': r.get('driver_name'),
            'litres': fuel_rules._float(r.get('litres')),
            'total_cost': fuel_rules._float(r.get('total_cost')),
            'issued_at': _iso(r.get('issued_at')),
            'flags': fuel_rules.flag_list(r.get('flags')),
        }
        created = r.get('created_at')
        if created and created >= since:
            flagged = fuel_rules.review_state_for(codes) == 'open'
            kind = REFILL_FLAGGED if flagged else REFILL
            reasons = [fuel_rules.FLAGS[c][1] for c in codes
                       if fuel_rules.FLAGS.get(c, ('notice',))[0] == 'discrepancy']
            alerts.append(dict(base, kind=kind, at=created,
                               detail=' '.join(reasons) or None))
        reviewed = r.get('reviewed_at')
        if r.get('review_state') == 'confirmed_loss' and reviewed and reviewed >= since:
            alerts.append(dict(base, kind=FUEL_LOSS, at=reviewed,
                               detail=r.get('review_note')))
        voided = r.get('voided_at')
        if voided and voided >= since:
            alerts.append(dict(base, kind=REFILL_VOIDED, at=voided,
                               detail=r.get('void_reason')))
    return alerts


def permit_alerts(drivers, today, since):
    """Alerts for drivers who may drive and whose permit has reached a
    reminder stage (driver_rules.REMINDER_DAYS), dated the day it reached the
    stage it is in now, so each stage is a new alert."""
    alerts = []
    for d in drivers:
        if d.get('status') not in driver_rules.REMINDED_STATUSES:
            continue
        expiry = d.get('permit_expiry')
        stage = driver_rules.reminder_stage(expiry, today)
        if stage is None:
            continue
        expired = expiry < today
        day = expiry + timedelta(days=1) if expired else expiry - timedelta(days=stage)
        at = datetime.combine(day, datetime.min.time())
        if at < since:
            continue
        alerts.append({
            'kind': PERMIT_EXPIRED if expired else PERMIT_EXPIRING,
            'at': at,
            'client_uid': d['client_uid'],
            'driver_uid': d['driver_uid'],
            'driver_name': d.get('full_name'),
            'device_imei': d.get('current_imei'),
            'permit_expiry': expiry.isoformat(),
            'days_left': (expiry - today).days,
            'detail': driver_rules.reminder_message(d.get('full_name'), expiry, today)[1],
            'stage': stage,
        })
    return alerts


def alert_id(alert):
    """Stable across calls, so the CMS knows which alerts it has shown."""
    if alert['kind'] in (PERMIT_EXPIRING, PERMIT_EXPIRED):
        return f"{alert['kind']}:{alert['driver_uid']}:{alert['permit_expiry']}:{alert['stage']}"
    return f"{alert['kind']}:{alert['issue_uid']}"


def finish_alerts(alerts, names, vehicles, limit):
    """Newest first, at most limit, each with its id, severity, client name
    and vehicle name."""
    alerts = sorted(alerts, key=lambda a: a['at'], reverse=True)[:limit]
    out = []
    for a in alerts:
        a = dict(a)
        a['id'] = alert_id(a)
        a['severity'] = SEVERITY[a['kind']]
        a['client_name'] = names.get(a['client_uid'], a['client_uid'])
        imei = a.get('device_imei')
        a['vehicle_name'] = vehicles.get(imei, imei) if imei else None
        a['at'] = _iso(a['at'])
        a.pop('stage', None)
        out.append(a)
    return out


@staff_monitor_bp.route('/staff/monitor/alerts', methods=['GET'])
@require_staff(DRIVERS, FUEL)
def alerts():
    now = _now()
    limit = _int_arg('limit', ALERT_LIMIT_DEFAULT, 1, ALERT_LIMIT_MAX)
    floor = now - timedelta(days=ALERT_DAYS_MAX)
    since = now - timedelta(days=ALERT_DAYS_DEFAULT)
    raw = (request.args.get('since') or '').strip()
    if raw:
        parsed = fuel_rules.parse_datetime(raw)
        if parsed is None:
            return reply('error', 400, 'since must be a date and time.', '')
        since = max(parsed.replace(tzinfo=None), floor)
    user = g.current_user
    perms = set(user.get('permissions') or ())
    everything = _is_platform_admin(user.get('role'), user.get('account_type'))
    try:
        found = []
        with _cursor() as cur:
            if everything or FUEL in perms:
                created, reviewed, voided = (_local('f.created_at'),
                                             _local('f.reviewed_at'),
                                             _local('f.voided_at'))
                cur.execute(
                    f"""SELECT f.issue_uid, f.client_uid, f.device_imei, f.driver_uid,
                               d.full_name AS driver_name, f.litres, f.total_cost,
                               f.flags, f.issued_at, {created} AS created_at,
                               f.review_state, f.review_note,
                               {reviewed} AS reviewed_at, {voided} AS voided_at,
                               f.void_reason
                          FROM dll_fuel_issues f
                          LEFT JOIN dll_drivers d ON d.driver_uid = f.driver_uid
                         WHERE {created} >= %s OR {reviewed} >= %s
                            OR {voided} >= %s""", (since, since, since))
                found += fuel_alerts(cur.fetchall(), since)
            if everything or DRIVERS in perms:
                cur.execute(
                    """SELECT d.driver_uid, d.client_uid, d.full_name, d.status,
                              d.permit_expiry, a.device_imei AS current_imei
                         FROM dll_drivers d
                         LEFT JOIN dll_driver_assignments a
                           ON a.driver_uid = d.driver_uid AND a.ended_at IS NULL
                        WHERE d.status = ANY(%s) AND d.permit_expiry <= %s""",
                    (list(driver_rules.REMINDED_STATUSES),
                     now.date() + timedelta(days=driver_rules.REMINDER_DAYS[0])))
                found += permit_alerts(cur.fetchall(), now.date(), since)
            cur.execute("SELECT client_uid, client_name FROM dll_client_accounts")
            names = {r['client_uid']: r['client_name'] or r['client_uid']
                     for r in cur.fetchall()}
        top = sorted(found, key=lambda a: a['at'], reverse=True)[:limit]
        vehicles = _vehicle_names(a.get('device_imei') for a in top)
        return reply('success', 200, 'Driver and fuel alerts', {
            'since': since.isoformat(),
            'now': now.isoformat(),
            'alerts': finish_alerts(top, names, vehicles, limit),
        })
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor alerts failed')
        return reply('error', 500, 'Could not load the alerts.', '')


# ── one client: drivers ──────────────────────────────────────────────────────

_DRIVER_COLUMNS = (
    'driver_uid, full_name, phone, permit_number, permit_expiry, '
    'permit_classes, ibutton_id, national_id, employee_number, photo_file, '
    'emergency_name, emergency_phone, home_branch, notes, status, '
    'status_reason, created_at')


@staff_monitor_bp.route('/staff/monitor/clients/<client_uid>/drivers', methods=['GET'])
@require_staff(DRIVERS)
def client_drivers(client_uid):
    status = (request.args.get('status') or '').strip().lower()
    query = (request.args.get('q') or '').strip()
    try:
        with _cursor() as cur:
            name = _client_name(cur, client_uid)
            if name is None:
                return reply('error', 404, _NO_CLIENT, '')
            sql = f"""SELECT d.{_DRIVER_COLUMNS.replace(', ', ', d.')},
                             a.device_imei AS current_imei,
                             {_local('a.assigned_at')} AS assigned_at
                        FROM dll_drivers d
                        LEFT JOIN dll_driver_assignments a
                          ON a.driver_uid = d.driver_uid AND a.ended_at IS NULL
                       WHERE d.client_uid = %s"""
            args = [client_uid]
            if status in driver_rules.STATUSES:
                sql += " AND d.status = %s"
                args.append(status)
            if query:
                like = '%' + query.lower() + '%'
                sql += """ AND (LOWER(d.full_name) LIKE %s OR d.phone LIKE %s
                               OR LOWER(d.permit_number) LIKE %s
                               OR LOWER(COALESCE(d.employee_number, '')) LIKE %s)"""
                args += [like, '%' + query + '%', like, like]
            sql += " ORDER BY LOWER(d.full_name)"
            cur.execute(sql, args)
            today = _now().date()
            drivers = [driver_rules.public(r, today) for r in cur.fetchall()]
        vehicles = _vehicle_names(d['current_imei'] for d in drivers)
        for d in drivers:
            d.pop('deletable', None)
            d['vehicle_name'] = vehicles.get(d['current_imei']) if d['current_imei'] else None
        _audit('STAFF_VIEW_DRIVERS', client_uid)
        return reply('success', 200, 'Client drivers',
                     {'client_uid': client_uid, 'client_name': name, 'drivers': drivers})
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor drivers failed')
        return reply('error', 500, 'Could not load the drivers.', '')


@staff_monitor_bp.route('/staff/monitor/clients/<client_uid>/drivers/<driver_uid>/photo',
                        methods=['GET'])
@require_staff(DRIVERS)
def driver_photo(client_uid, driver_uid):
    from .driver_registry import PHOTO_DIR
    try:
        with _cursor() as cur:
            cur.execute("SELECT photo_file FROM dll_drivers "
                        "WHERE driver_uid = %s AND client_uid = %s",
                        (driver_uid, client_uid))
            row = cur.fetchone()
        if not row or not row['photo_file']:
            return reply('error', 404, 'No photo.', '')
        name = os.path.basename(row['photo_file'])
        path = os.path.join(PHOTO_DIR, name)
        if not os.path.isfile(path):
            return reply('error', 404, 'No photo.', '')
        _audit('STAFF_VIEW_DRIVER_PHOTO', client_uid, {'driver_uid': driver_uid})
        kind = name.rsplit('.', 1)[-1]
        response = send_file(path, mimetype=driver_rules.PHOTO_MIME.get(kind, 'image/jpeg'))
        response.headers['Cache-Control'] = 'private, max-age=3600'
        return response
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor driver photo failed')
        return reply('error', 500, 'Could not load the photo.', '')


@staff_monitor_bp.route('/staff/monitor/clients/<client_uid>/scorecards', methods=['GET'])
@require_staff(DRIVERS)
def client_scorecards(client_uid):
    from . import driver_scoring
    from .drivers import _period_json, _summary, load_scorecards, period
    try:
        start, end = period(request.args)
    except ValueError as error:
        return reply('error', 400, str(error), '')
    try:
        with _cursor() as cur:
            if _client_name(cur, client_uid) is None:
                return reply('error', 404, _NO_CLIENT, '')
            cards, rules = load_scorecards(cur, client_uid, start, end)
        return reply('success', 200, 'Driver scorecards', {
            **_period_json(start, end),
            'start_score': driver_scoring.START,
            'rules': rules,
            'drivers': [_summary(c) for c in cards],
        })
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor scorecards failed')
        return reply('error', 500, 'Could not load the scorecards.', '')


# ── one client: fuel ─────────────────────────────────────────────────────────

@staff_monitor_bp.route('/staff/monitor/clients/<client_uid>/fuel/issues', methods=['GET'])
@require_staff(FUEL)
def client_fuel_issues(client_uid):
    from .fuel_registry import _ISSUE_SELECT
    args = request.args
    review = (args.get('review') or '').strip().lower()
    limit = _int_arg('limit', 200, 1, 1000)
    try:
        with _cursor() as cur:
            name = _client_name(cur, client_uid)
            if name is None:
                return reply('error', 404, _NO_CLIENT, '')
            sql = _ISSUE_SELECT + " WHERE f.client_uid = %s"
            params = [client_uid]
            if args.get('device_imei'):
                sql += " AND f.device_imei = %s"
                params.append(args['device_imei'].strip())
            if args.get('driver_uid'):
                sql += " AND f.driver_uid = %s"
                params.append(args['driver_uid'].strip())
            start = driver_rules.parse_date(args.get('from')) if args.get('from') else None
            end = driver_rules.parse_date(args.get('to')) if args.get('to') else None
            if start:
                sql += " AND f.issued_at >= %s"
                params.append(datetime.combine(start, datetime.min.time()))
            if end:
                sql += " AND f.issued_at < %s"
                params.append(datetime.combine(end + timedelta(days=1), datetime.min.time()))
            if review in ('open', 'explained', 'confirmed_loss'):
                sql += " AND f.review_state = %s"
                params.append(review)
            elif review == 'reviewed':
                sql += " AND f.review_state IN ('explained', 'confirmed_loss')"
            if (args.get('voided') or '').lower() != 'include':
                sql += " AND f.voided_at IS NULL"
            sql += " ORDER BY f.issued_at DESC LIMIT %s"
            params.append(limit)
            cur.execute(sql, params)
            issues = [fuel_rules.public_issue(r) for r in cur.fetchall()]
        vehicles = _vehicle_names(i['device_imei'] for i in issues)
        for i in issues:
            i['vehicle_name'] = vehicles.get(i['device_imei'], i['device_imei'])
        _audit('STAFF_VIEW_FUEL', client_uid)
        return reply('success', 200, 'Client fuel refills',
                     {'client_uid': client_uid, 'client_name': name, 'issues': issues})
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor fuel issues failed')
        return reply('error', 500, 'Could not load the fuel refills.', '')


@staff_monitor_bp.route('/staff/monitor/clients/<client_uid>/fuel/summary', methods=['GET'])
@require_staff(FUEL)
def client_fuel_summary(client_uid):
    from .fuel_registry import _ISSUE_SELECT, _PROFILE_COLUMNS
    today = _now().date()

    def day(value, default):
        parsed = driver_rules.parse_date(value) if value else None
        return parsed or default
    start = day(request.args.get('from'), today.replace(day=1))
    end = day(request.args.get('to'), today)
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        return reply('error', 400, 'Choose at most a year.', '')
    try:
        with _cursor() as cur:
            if _client_name(cur, client_uid) is None:
                return reply('error', 404, _NO_CLIENT, '')
            cur.execute(
                _ISSUE_SELECT + """ WHERE f.client_uid = %s AND f.voided_at IS NULL
                                     AND f.issued_at >= %s AND f.issued_at < %s""",
                (client_uid, datetime.combine(start, datetime.min.time()),
                 datetime.combine(end + timedelta(days=1), datetime.min.time())))
            issues = cur.fetchall()
            cur.execute(
                f"SELECT {_PROFILE_COLUMNS} FROM dll_fuel_vehicle_profiles "
                "WHERE client_uid = %s", (client_uid,))
            profiles = {r['device_imei']: r for r in cur.fetchall()}
        result = fuel_rules.summarise(issues, profiles)
        vehicles = _vehicle_names(v['device_imei'] for v in result['vehicles'])
        for v in result['vehicles']:
            v['vehicle_name'] = vehicles.get(v['device_imei'], v['device_imei'])
        result.update({'from': start.isoformat(), 'to': end.isoformat()})
        return reply('success', 200, 'Client fuel summary', result)
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor fuel summary failed')
        return reply('error', 500, 'Could not load the fuel summary.', '')


@staff_monitor_bp.route('/staff/monitor/clients/<client_uid>/fuel/issues/<issue_uid>/receipt',
                        methods=['GET'])
@require_staff(FUEL)
def fuel_receipt(client_uid, issue_uid):
    from .fuel_registry import RECEIPT_DIR
    try:
        with _cursor() as cur:
            cur.execute("SELECT receipt_file FROM dll_fuel_issues "
                        "WHERE issue_uid = %s AND client_uid = %s",
                        (issue_uid, client_uid))
            row = cur.fetchone()
        if not row or not row['receipt_file']:
            return reply('error', 404, 'No receipt.', '')
        name = os.path.basename(row['receipt_file'])
        path = os.path.join(RECEIPT_DIR, name)
        if not os.path.isfile(path):
            return reply('error', 404, 'No receipt.', '')
        _audit('STAFF_VIEW_FUEL_RECEIPT', client_uid, {'issue_uid': issue_uid})
        kind = name.rsplit('.', 1)[-1]
        response = send_file(path, mimetype=driver_rules.PHOTO_MIME.get(kind, 'image/jpeg'))
        response.headers['Cache-Control'] = 'private, max-age=3600'
        return response
    except Exception:                   # noqa: BLE001
        log.exception('staff monitor receipt failed')
        return reply('error', 500, 'Could not load the receipt.', '')
