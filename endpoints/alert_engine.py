"""
alert_engine — event-rule alerts, decided on the server.

Event rules (dll_device_events) are created in the app and the console and
attached to units. This module checks them on a schedule:

    load the rules -> the units attached to each -> what is new for each unit
    since the last sweep (positions, ignition, heartbeat) -> what each rule
    makes of it (alert_conditions.py) -> write an alert only when the answer
    CHANGED, and remember the answer for next time.

Conditions checked: speed_threshold, ignition_change, device_offline and
geofence_breach. low_battery rules are counted but not checked — battery
readings from the trackers do not reach the server (alert_conditions.UNSUPPORTED).

Each sweep also sends driver permit reminders (permit_reminders.py) — built
in for every client, no rule needed — and checks the client-wide driver rules
(driver_permit_expiry, driver_unauthorised; driver_sweep below). A client with
a driver_permit_expiry rule of its own gets that rule's alerts instead of the
built-in reminders, so nobody is told twice.

Every alert records the driver it concerns where there is one (migration
060): the driver assigned to the unit when it fired, the driver a fuel issue
was made to, or the driver a driver rule is about.

Where the facts come from
-------------------------
Positions are read from Cassandra (location_store), from where this unit was
read up to last time (dll_alert_unit_cursor). Until migration 054 the engine
read the Postgres copy of dll_location_registry, whose newest row is from
August 2025, so every unit was "stale" and no geofence alert could fire.

Ignition is the unit's configured ignition input (dll_device_local_configs,
'ignition_detection') read from each fix's IO events. A unit without one is
not guessed from its speed, which would invent an "ignition on" every time a
parked vehicle's GPS drifted.

Offline is the unit's last heartbeat (dll_pulse_status_registry). A unit held
dark by a pause rule is not reported.

First sightings
---------------
The first time a rule meets a unit, its answer is recorded and nothing is sent
(except a unit already over a speed limit, which IS speeding). So attaching a
rule, or deploying this engine, does not announce every parked vehicle inside
a zone or every unit that died months ago.

Run it with POST /alerts/run (staff, or an internal caller sending
X-Service-Key), or let the app run it on a timer with ALERT_ENGINE_ENABLED=true.
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras
from flask import Blueprint, current_app, g, request

from . import alert_conditions as conditions
from . import location_store
from .globals import reply, require_staff, log_audit_event
from .notifier import parse_channels
from .owner_root import client_root

log = logging.getLogger(__name__)

alerts_bp = Blueprint('alerts', __name__)

GEOFENCE_CONDITION = conditions.GEOFENCE

KAMPALA = ZoneInfo('Africa/Kampala')

# Positions are local (EAT) by date; record_timestamp is UTC. EAT is fixed +3.
_UTC_OFFSET = timedelta(hours=3)


def _max_position_age_days():
    try:
        return max(1, int(os.environ.get('ALERT_MAX_POSITION_AGE_DAYS', '2')))
    except ValueError:
        return 2


def _now_local():
    return datetime.now(KAMPALA).replace(tzinfo=None)


# ── Geometry ─────────────────────────────────────────────────────────────────

def point_in_ring(lat, lng, ring):
    """Ray casting. `ring` is a list of [lng, lat] pairs, as stored in
    dll_geozones.geozone_points (the console uses the same test)."""
    inside = False
    count = len(ring)
    if count < 3:
        return False
    j = count - 1
    for i in range(count):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and \
                (lng < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _ring(raw):
    """dll_geozones.geozone_points -> [[lng, lat], ...] (empty when unusable)."""
    if not raw:
        return []
    points = raw
    if isinstance(points, str):
        try:
            points = json.loads(points)
        except (TypeError, ValueError):
            return []
    ring = []
    for point in points if isinstance(points, list) else []:
        try:
            if isinstance(point, dict):
                lng = float(point.get('lng', point.get('longitude')))
                lat = float(point.get('lat', point.get('latitude')))
            else:
                lng, lat = float(point[0]), float(point[1])
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        ring.append([lng, lat])
    return ring


# ── Loading ──────────────────────────────────────────────────────────────────

def load_rules(cur):
    """The rules the engine can check, and a count of those it cannot.

    Returns ({event_uid: rule}, skipped) where a rule is
    {event_uid, name, owner_uid, condition, config, channels} and skipped is
    {'unsupported': {condition: n}, 'invalid': n, 'unknown': n}.
    """
    cur.execute("SELECT * FROM dll_device_events")
    rules = {}
    skipped = {'unsupported': {}, 'invalid': 0, 'unknown': 0}
    for row in cur.fetchall():
        rule, why = parse_rule(row)
        if rule is not None:
            rules[rule['event_uid']] = rule
        elif why in ('invalid', 'unknown'):
            skipped[why] += 1
        else:
            skipped['unsupported'][why] = skipped['unsupported'].get(why, 0) + 1
    return rules, skipped


def parse_rule(row):
    """(rule, None) for a dll_device_events row the engine can check, else
    (None, why): 'invalid', 'unknown', or the unsupported condition."""
    condition = str(row.get('event_condition') or '').strip().lower()
    if condition in conditions.UNSUPPORTED:
        return None, condition
    if condition not in conditions.SUPPORTED:
        return None, 'unknown'
    config = conditions.parse_config(condition, row.get('event_condition_value'))
    if config is None:
        return None, 'invalid'
    return {
        'event_uid': str(row.get('event_local_uid')),
        'name': row.get('event_display_name') or 'Alert',
        'owner_uid': str(row.get('owner_org_uid') or ''),
        'condition': condition,
        'config': config,
        'channels': parse_channels(_alert_channels(row)),
    }, None


def _alert_channels(row):
    raw = row.get('notification_alert_method') or row.get('alert_channels') or ''
    if isinstance(raw, str) and raw.strip().startswith('['):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw
    return raw


def load_zones(cur, zone_uids):
    """{geozone_uid: {'name':.., 'ring':[[lng,lat],..]}} for the zones in use."""
    if not zone_uids:
        return {}
    cur.execute(
        "SELECT geozone_uid, geozone_name, geozone_points FROM dll_geozones "
        "WHERE geozone_uid = ANY(%s)", (list(zone_uids),)
    )
    zones = {}
    for row in cur.fetchall():
        ring = _ring(row.get('geozone_points'))
        if ring:
            zones[str(row.get('geozone_uid'))] = {
                'name': row.get('geozone_name') or 'Zone',
                'ring': ring,
            }
    return zones


def load_units(session):
    """Units and the rules attached to each: [{imei, name, client, events}].

    Attachment lives in the unit registry (dll_device_basic_data.events_attached),
    which is what /devices/events/<event_uid>/attach writes.
    """
    rows = session.execute(
        "SELECT device_imei, device_name, device_client, events_attached "
        "FROM dll_device_basic_data"
    )
    units = []
    for row in rows:
        attached = row.events_attached
        if isinstance(attached, str):
            try:
                attached = json.loads(attached)
            except (TypeError, ValueError):
                attached = []
        units.append({
            'imei': str(row.device_imei),
            'name': row.device_name or str(row.device_imei),
            'client': str(row.device_client or ''),
            'events': [str(e) for e in (attached or [])],
        })
    return units


def all_vehicle_rules(cur, rules, units):
    """{client: [rule]} for the rules that apply to every vehicle of a client.

    The console says of a rule's vehicles "Leave empty to apply to all
    devices", and rules were saved that way -- but a rule only ever ran
    for the vehicles it was attached to, so those rules never fired. A rule
    attached to no vehicle in the register now covers all of its owner's
    client's vehicles, including ones added later.

    Only the owner's own client: rules are owned by the login that made them,
    so the client is client_root(owner). A rule whose owner resolves to no
    client (an unknown login resolves to itself, which is no vehicle's client)
    covers nothing, and a vehicle with no client is never covered -- "all"
    never reaches past one client. Driver rules are client-wide already and
    are left out.
    """
    attached = {e for unit in units for e in unit['events']}
    out = {}
    for uid, rule in rules.items():
        if uid in attached or rule['condition'] in conditions.CLIENT_WIDE:
            continue
        # Geofence rules choose their vehicles per zone: geofence_rules_for_unit.
        if rule['condition'] == conditions.GEOFENCE:
            continue
        client = client_root(cur, rule['owner_uid']) if rule.get('owner_uid') else ''
        if client:
            out.setdefault(client, []).append(rule)
    return out


def load_zone_vehicles(cur):
    """{geozone_uid: {imei, ...}}: the vehicles attached to each geofence in
    Geofences & Zones (dll_geozone_attachments, one JSON list per vehicle).
    Empty when the table can't be read: attachments then add nothing."""
    try:
        cur.execute("SAVEPOINT zone_vehicles")
        cur.execute("SELECT device_imei, attached_geozones FROM dll_geozone_attachments")
        rows = cur.fetchall()
        cur.execute("RELEASE SAVEPOINT zone_vehicles")
    except Exception as error:          # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT zone_vehicles")
        log.warning('geofence attachments not read: %s', error)
        return {}
    out = {}
    for row in rows:
        imei = row['device_imei'] if isinstance(row, dict) else row[0]
        raw = row['attached_geozones'] if isinstance(row, dict) else row[1]
        try:
            zones = json.loads(raw) if isinstance(raw, str) else (raw or [])
        except (TypeError, ValueError):
            zones = []
        for zone in zones if isinstance(zones, list) else []:
            out.setdefault(str(zone), set()).add(str(imei))
    return out


def geofence_rules_for_unit(unit, rules, zone_vehicles, rule_clients, tagged_anywhere):
    """The geofence rules to check for [unit], each limited to the zones it
    watches this unit at.

    Attaching vehicles to a geofence used to change nothing for alerts. Now,
    for each zone of a geofence rule, the rule watches:
      - the vehicles ticked in the rule (all of its zones, as before), and
      - the vehicles attached to that zone in Geofences & Zones;
      - and, when the rule ticks no vehicles at all, every vehicle of the
        rule owner's client at a zone that has no vehicles attached.
    Attachment and "every vehicle" only ever reach the rule owner's own
    client (rule_clients); write_alert refuses anything else anyway.

    Returns copies of the rules whose config['zones'] holds only those
    zones, so sweep_unit evaluates them unchanged.
    """
    imei = str(unit['imei'])
    client = str(unit.get('client') or '').strip()
    out = []
    for uid, rule in rules.items():
        if rule['condition'] != conditions.GEOFENCE:
            continue
        zones = rule['config'].get('zones') or []
        if uid in unit['events']:
            chosen = list(zones)
        elif client and rule_clients.get(uid) == client:
            chosen = [z for z in zones
                      if imei in zone_vehicles.get(z, ())
                      or (uid not in tagged_anywhere and not zone_vehicles.get(z))]
        else:
            chosen = []
        if chosen:
            out.append(dict(rule, config=dict(rule['config'], zones=chosen)))
    return out


def rules_for_unit(unit, rules, everyone):
    """The rules the sweep checks for [unit]: those attached to it, then its
    client's all-vehicle rules; once each, in that order."""
    seen, out = set(), []
    attached = [rules[e] for e in unit['events'] if e in rules]
    client = str(unit.get('client') or '').strip()
    for rule in attached + (everyone.get(client, []) if client else []):
        if rule['event_uid'] in seen:
            continue
        seen.add(rule['event_uid'])
        out.append(rule)
    return out


def load_paused(cur):
    """IMEIs a pause rule is holding dark on purpose (no offline alerts)."""
    try:
        cur.execute("SAVEPOINT paused")
        cur.execute("SELECT target_uid FROM dll_pause_rules WHERE active = TRUE")
        found = {str(r.get('target_uid')) for r in cur.fetchall()}
        cur.execute("RELEASE SAVEPOINT paused")
        return found
    except psycopg2.Error:
        cur.execute("ROLLBACK TO SAVEPOINT paused")
        return set()


def _tables_ready(cur):
    cur.execute("SELECT to_regclass('dll_alert_rule_state') IS NOT NULL AS a, "
                "to_regclass('dll_alert_unit_cursor') IS NOT NULL AS b")
    row = cur.fetchone() or {}
    return bool(row.get('a')) and bool(row.get('b'))


# ── What is new for one unit ─────────────────────────────────────────────────

def _day(d):
    return d.strftime('%d-%m-%Y')


def new_fixes(cur, session, imei, now_local):
    """(fixes oldest first, new cursor) — the positions since the last sweep.

    With no cursor, or one older than ALERT_MAX_POSITION_AGE_DAYS, the newest
    fix alone is taken: hours-old positions are not worth alerting on, and it
    gives every rule a starting answer.
    """
    cur.execute("SELECT last_fix_utc FROM dll_alert_unit_cursor WHERE device_imei = %s",
                (imei,))
    row = cur.fetchone()
    after = row.get('last_fix_utc') if row else None
    today = now_local.date()

    oldest = now_local - timedelta(days=_max_position_age_days())
    if after is None or after + _UTC_OFFSET < oldest:
        for day in (today, today - timedelta(days=1)):
            fix = location_store.latest_fix(session, imei, _day(day))
            if fix is not None:
                if fix['at'] is not None and fix['at'] < oldest:
                    return [], None
                return [fix], fix['at_utc']
        return [], None

    fixes, day = [], (after + _UTC_OFFSET).date()
    while day <= today:
        fixes.extend(location_store.fixes_after(session, imei, _day(day), after))
        day += timedelta(days=1)
    fixes.sort(key=lambda f: f['at_utc'] or f['at'] or datetime.min)
    newest = max((f['at_utc'] for f in fixes if f['at_utc'] is not None), default=None)
    return fixes, newest


def save_cursor(cur, imei, last_fix_utc):
    cur.execute(
        """
        INSERT INTO dll_alert_unit_cursor (device_imei, last_fix_utc, updated_at)
        VALUES (%s, %s, NOW())
        ON CONFLICT (device_imei) DO UPDATE
            SET last_fix_utc = GREATEST(dll_alert_unit_cursor.last_fix_utc,
                                        EXCLUDED.last_fix_utc),
                updated_at = NOW()
        """, (imei, last_fix_utc))


def ignition_source(session, imei):
    """The unit's configured ignition IO channel, or None."""
    rows = list(session.execute(
        "SELECT config_param_data_source_uid FROM dll_device_local_configs "
        "WHERE config_parameter=%s AND local_device_imei=%s ALLOW FILTERING;",
        ('ignition_detection', imei)))
    if len(rows) != 1:
        return None
    source = str(getattr(rows[0], 'config_param_data_source_uid', '') or '').strip()
    return source or None


def attach_ignition(session, fixes, source):
    """Set fix['ignition'] to 'ON', 'OFF' or None from each fix's IO events."""
    from .io_events_store import events_for
    events = events_for(session, [f.get('io_uid') for f in fixes if f.get('io_uid')])
    for fix in fixes:
        fix['ignition'] = None
        for event in events.get(str(fix.get('io_uid') or '').strip(), ()):
            if str(event.get('event_uid') or '').strip() != source:
                continue
            try:
                value = int(float(str(event.get('value')).strip()))
            except (TypeError, ValueError):
                break
            fix['ignition'] = {1: 'ON', 0: 'OFF'}.get(value)
            break


def last_heartbeat(session, statement, imei):
    """The unit's last heartbeat as a local datetime, or None."""
    row = session.execute(statement, (imei,)).one()
    if row is None:
        return None
    return location_store._stamp(getattr(row, 'last_heartbeat_date', None),
                                 getattr(row, 'last_heartbeat_time', None))


# ── Memory ───────────────────────────────────────────────────────────────────

def load_states(cur, imei):
    cur.execute("SELECT event_uid, condition, state FROM dll_alert_rule_state "
                "WHERE device_imei = %s", (imei,))
    return {str(r.get('event_uid')): r for r in cur.fetchall()}


def save_state(cur, rule, imei, state, alerted):
    cur.execute(
        """
        INSERT INTO dll_alert_rule_state
            (event_uid, device_imei, condition, state, last_alert_at, updated_at)
        VALUES (%s, %s, %s, %s::jsonb, CASE WHEN %s THEN NOW() END, NOW())
        ON CONFLICT (event_uid, device_imei) DO UPDATE
            SET condition = EXCLUDED.condition,
                state = EXCLUDED.state,
                last_alert_at = COALESCE(EXCLUDED.last_alert_at,
                                         dll_alert_rule_state.last_alert_at),
                updated_at = NOW()
        """,
        (rule['event_uid'], imei, rule['condition'], json.dumps(state), bool(alerted)),
    )


def load_presence(cur, imei):
    cur.execute(
        "SELECT geozone_uid, is_inside, last_position_ref FROM dll_geozone_presence "
        "WHERE device_imei = %s", (str(imei),)
    )
    return {str(r.get('geozone_uid')): r for r in cur.fetchall()}


def save_presence(cur, imei, zone_uid, inside, position_ref):
    cur.execute(
        """
        INSERT INTO dll_geozone_presence
            (device_imei, geozone_uid, is_inside, last_position_ref, last_checked)
        VALUES (%s, %s, %s, %s, NOW())
        ON CONFLICT (device_imei, geozone_uid) DO UPDATE
            SET is_inside = EXCLUDED.is_inside,
                last_position_ref = EXCLUDED.last_position_ref,
                last_checked = NOW()
        """,
        (str(imei), str(zone_uid), bool(inside), str(position_ref)),
    )


# Whether dll_event_notifications has driver_uid / driver_name (migration
# 060). Checked once per process; alerts are written without them until then.
_DRIVER_COLUMNS = None


def _driver_columns(cur):
    global _DRIVER_COLUMNS
    if _DRIVER_COLUMNS is None:
        cur.execute(
            "SELECT COUNT(*) AS n FROM information_schema.columns "
            "WHERE table_name = 'dll_event_notifications' "
            "AND column_name IN ('driver_uid', 'driver_name')")
        row = cur.fetchone()
        n = row['n'] if isinstance(row, dict) else row[0]
        if n == 2:
            _DRIVER_COLUMNS = True      # only remember the good answer
        else:
            return False
    return _DRIVER_COLUMNS


def unit_driver(cur, imei):
    """{'driver_uid', 'full_name'} of the driver assigned to [imei] now, or
    None."""
    if not imei:
        return None
    cur.execute(
        """SELECT d.driver_uid, d.full_name
             FROM dll_driver_assignments a
             JOIN dll_drivers d ON d.driver_uid = a.driver_uid
            WHERE a.device_imei = %s AND a.ended_at IS NULL
            LIMIT 1""", (str(imei),))
    row = cur.fetchone()
    if not row:
        return None
    if not isinstance(row, dict):
        row = {'driver_uid': row[0], 'full_name': row[1]}
    return {'driver_uid': row['driver_uid'], 'full_name': row['full_name']}


def _alert_client(cur, rule, unit):
    """(client the alert would be filed under, may it be filed).

    An alert about a vehicle belongs to the vehicle's CURRENT client. It used
    to be filed under the rule owner's client, so a rule left attached to a
    vehicle that now belongs to someone else (a transfer, a mistake) put that
    vehicle's alerts -- its name, where it was, how fast -- in the wrong
    customer's Alerts screen and in Waswa's answers. A rule may only alert on
    a vehicle of its own client; a vehicle with no client yet keeps the old
    behaviour (filed under the rule owner's client).
    """
    unit_client = str(unit.get('client') or '').strip()
    rule_client = client_root(cur, rule['owner_uid']) if rule.get('owner_uid') else ''
    if not unit_client:
        return rule_client, True
    if rule_client and rule_client != unit_client:
        return unit_client, False
    return unit_client, True


_REFUSED_LOGGED = set()


def write_alert(cur, rule, unit, alert, driver=None):
    """One row in the alerts list the console and the app read — filed under
    the client (account_root) the vehicle belongs to, which is what they ask
    for, not under the user who created the rule.

    Returns False, writing nothing, when the rule belongs to another client
    than the vehicle (_alert_client), so no path can file one client's vehicle
    under another; callers count that as refused, not sent.

    driver  {'driver_uid', 'full_name'} the alert is about; when None, the
            driver assigned to the unit right now (if any)."""
    owner, allowed = _alert_client(cur, rule, unit)
    if not allowed:
        key = (rule.get('event_uid'), unit.get('imei'))
        if key not in _REFUSED_LOGGED:
            _REFUSED_LOGGED.add(key)
            log.warning('alert refused: rule %s is attached to unit %s, which '
                        'belongs to another client (%s)', rule.get('event_uid'),
                        unit.get('imei'), owner)
        return False
    values = [
        str(uuid.uuid4()), rule['event_uid'], rule['name'],
        unit['imei'], unit['name'], rule['condition'],
        alert['trigger_value'], alert.get('geozone_name') or '',
        alert.get('breach_type') or '',
        json.dumps(rule['channels']),
        owner,
    ]
    columns = ('notification_uid, event_uid, event_name, device_imei, device_name, '
               'condition, trigger_value, geozone_name, breach_type, alert_channels, '
               'owner_uid')
    if _driver_columns(cur):
        who = driver if driver is not None else unit_driver(cur, unit['imei'])
        columns += ', driver_uid, driver_name'
        values += [(who or {}).get('driver_uid'), (who or {}).get('full_name')]
    marks = ', '.join(['%s'] * len(values))
    cur.execute(
        f"INSERT INTO dll_event_notifications ({columns}, is_read, date_triggered) "
        f"VALUES ({marks}, FALSE, NOW())", values)
    return True


# ── The sweep ────────────────────────────────────────────────────────────────

def _count(summary, key, condition, n=1):
    summary[key][condition] = summary[key].get(condition, 0) + n


def sweep_unit(cur, session, unit, unit_rules, zones, now_local, live, summary,
               heartbeat_stmt, paused):
    """Check every rule attached to one unit. Writes only when live."""
    imei = unit['imei']
    wanted = {r['condition'] for r in unit_rules}

    fixes, cursor = [], None
    if wanted & {conditions.SPEED, conditions.IGNITION, conditions.GEOFENCE}:
        fixes, cursor = new_fixes(cur, session, imei, now_local)
        if not fixes:
            summary['units_no_new_positions'] += 1

    if conditions.IGNITION in wanted and fixes:
        source = ignition_source(session, imei)
        if source is None:
            summary['units_without_ignition_input'] += 1
            for fix in fixes:
                fix['ignition'] = None
        else:
            attach_ignition(session, fixes, source)

    states = load_states(cur, imei)
    seen = None
    if conditions.OFFLINE in wanted:
        seen = last_heartbeat(session, heartbeat_stmt, imei)

    def remembered(rule):
        row = states.get(rule['event_uid'])
        if row is None or row.get('condition') != rule['condition']:
            return None
        state = row.get('state')
        if isinstance(state, str):
            try:
                state = json.loads(state)
            except (TypeError, ValueError):
                return None
        return state if isinstance(state, dict) else None

    def deliver(rule, alerts):
        for alert in alerts:
            if live and write_alert(cur, rule, unit, alert) is False:
                _count(summary, 'alerts_refused', 'rule_of_another_client')
                continue
            _count(summary, 'alerts_by_condition', rule['condition'])
            summary['alerts'] += 1

    for rule in unit_rules:
        condition = rule['condition']
        if condition == conditions.GEOFENCE:
            continue
        prior = remembered(rule)
        if condition == conditions.SPEED:
            if not fixes:
                continue
            alerts, state = conditions.evaluate_speed(rule['config'], prior, fixes)
        elif condition == conditions.IGNITION:
            if not fixes:
                continue
            alerts, state = conditions.evaluate_ignition(rule['config'], prior, fixes)
        elif condition == conditions.OFFLINE:
            alerts, state = conditions.evaluate_offline(
                rule['config'], prior, seen, now_local, paused=imei in paused)
        else:
            continue
        deliver(rule, alerts)
        if live and state != prior:
            save_state(cur, rule, imei, state, bool(alerts))

    geofence_rules = [r for r in unit_rules if r['condition'] == conditions.GEOFENCE]
    if geofence_rules and fixes:
        watched = {z for r in geofence_rules for z in r['config']['zones'] if z in zones}
        known = load_presence(cur, imei)
        presence = {z: bool(known[z].get('is_inside')) for z in watched if z in known}
        summary['first_seen'] += len(watched - set(presence))

        def contains(zone_uid, lat, lon):
            zone = zones.get(zone_uid)
            return None if zone is None else point_in_ring(lat, lon, zone['ring'])

        crossings, inside = conditions.geofence_crossings(watched, presence, fixes, contains)
        names = {z: zones[z]['name'] for z in watched}
        for rule in geofence_rules:
            deliver(rule, conditions.geofence_alerts(rule['config'], crossings, names))
        if live:
            ref = fixes[-1].get('at_utc') or fixes[-1].get('data_idx') or ''
            for zone_uid, now_inside in inside.items():
                save_presence(cur, imei, zone_uid, now_inside, ref)

    if live and cursor is not None:
        save_cursor(cur, imei, cursor)


def _permit_reminders(connection, cur, live, summary):
    """Driver permit reminders (permit_reminders.py), counted in the summary
    like any other alert. A failure is reported, not raised."""
    from . import permit_reminders
    try:
        if not permit_reminders.tables_ready(cur):
            summary['errors'].append(
                'migration 056 has not been applied (dll_driver_permit_reminders)')
            connection.rollback()
            return
        # A client with its own driver_permit_expiry rule gets that rule's
        # alerts (driver_sweep) instead, so nobody is told twice.
        cur.execute("SELECT DISTINCT owner_org_uid FROM dll_device_events "
                    "WHERE LOWER(event_condition) = %s", (conditions.DRIVER_PERMIT,))
        own_rules = {client_root(cur, r['owner_org_uid']) for r in cur.fetchall()
                     if r.get('owner_org_uid')}
        result = permit_reminders.send_reminders(
            cur, _now_local().date(), live=live, skip_clients=own_rules)
        connection.commit()
    except Exception as error:          # noqa: BLE001
        connection.rollback()
        summary['errors'].append(f'permit reminders: {error}')
        return
    summary['permit_reminders'] = result
    if result['sent']:
        _count(summary, 'alerts_by_condition', permit_reminders.CONDITION, result['sent'])
        summary['alerts'] += result['sent']


# ── Drivers (client-wide rules) ──────────────────────────────────────────────

def _driver_key(driver_uid):
    """dll_alert_rule_state.device_imei for a driver: the table is keyed per
    rule per subject, and a driver rule's subject is the driver."""
    return f'driver:{driver_uid}'


def rules_by_client(cur, rules):
    """{client_uid: [rule, ...]} for the client-wide rules among [rules]."""
    out = {}
    for rule in rules:
        if rule['condition'] in conditions.CLIENT_WIDE and rule['owner_uid']:
            out.setdefault(client_root(cur, rule['owner_uid']), []).append(rule)
    return out


def load_drivers(cur, clients):
    """The drivers of [clients] who may drive or hold a vehicle, with the
    unit each holds now."""
    cur.execute(
        """SELECT d.driver_uid, d.client_uid, d.full_name, d.status,
                  d.permit_expiry, a.device_imei AS current_imei
             FROM dll_drivers d
             LEFT JOIN dll_driver_assignments a
               ON a.driver_uid = d.driver_uid AND a.ended_at IS NULL
            WHERE d.client_uid = ANY(%s)
              AND (d.status IN ('active', 'suspended') OR a.device_imei IS NOT NULL)""",
        (list(clients),))
    return cur.fetchall()


def _vehicle_names(imeis):
    if not imeis:
        return {}
    try:
        from .fuel_registry import _device_names
        return _device_names(sorted(imeis))
    except Exception:                   # noqa: BLE001 -- names are a nicety
        return {i: i for i in imeis}


def driver_sweep(cur, rules, today, live, summary):
    """Check every client-wide driver rule against the client's drivers.
    The caller owns the transaction."""
    by_client = rules_by_client(cur, rules)
    if not by_client:
        return
    drivers = load_drivers(cur, by_client)
    names = _vehicle_names({d['current_imei'] for d in drivers if d.get('current_imei')})
    rule_uids = [r['event_uid'] for rs in by_client.values() for r in rs]
    cur.execute("SELECT event_uid, device_imei, condition, state "
                "FROM dll_alert_rule_state WHERE event_uid = ANY(%s)", (rule_uids,))
    states = {}
    for row in cur.fetchall():
        state = row.get('state')
        if isinstance(state, str):
            try:
                state = json.loads(state)
            except (TypeError, ValueError):
                state = None
        states[(str(row['event_uid']), row['device_imei'])] = (row.get('condition'), state)

    for driver in drivers:
        imei = driver.get('current_imei') or ''
        subject = dict(driver, current_name=names.get(imei, imei) if imei else '')
        who = {'driver_uid': driver['driver_uid'], 'full_name': driver['full_name']}
        unit = {'imei': imei, 'name': driver['full_name'], 'client': driver['client_uid']}
        key = _driver_key(driver['driver_uid'])
        summary['drivers_checked'] = summary.get('drivers_checked', 0) + 1
        for rule in by_client.get(driver['client_uid'], ()):
            condition, prior = states.get((rule['event_uid'], key), (None, None))
            if condition != rule['condition']:
                prior = None
            if rule['condition'] == conditions.DRIVER_PERMIT:
                if driver.get('status') not in ('active', 'suspended'):
                    continue
                alerts, state = conditions.evaluate_permit(rule['config'], prior, subject, today)
            else:
                alerts, state = conditions.evaluate_expired_assignment(
                    rule['config'], prior, subject, today)
            for alert in alerts:
                _count(summary, 'alerts_by_condition', rule['condition'])
                summary['alerts'] += 1
                if live:
                    write_alert(cur, rule, unit, alert, driver=who)
            if live and state != (prior or {}):
                save_state(cur, rule, key, state, bool(alerts))


def _driver_rules(connection, cur, rules, live, summary):
    """driver_sweep in its own transaction; a failure is reported, not
    raised, so the vehicle rules still run."""
    if not any(r['condition'] in conditions.CLIENT_WIDE for r in rules.values()):
        return
    try:
        driver_sweep(cur, rules.values(), _now_local().date(), live, summary)
        connection.commit()
    except Exception as error:          # noqa: BLE001
        connection.rollback()
        summary['errors'].append(f'driver rules: {error}')


def blocked_assignment_alerts(cur, client, driver, imei, reason):
    """Alerts for a refused attempt to assign [driver] to [imei], from the
    client's driver_unauthorised rules that watch for it. Written with the
    caller's cursor (RealDictCursor) and transaction. Returns how many.

    driver  a dll_drivers row (driver_uid, full_name)"""
    cur.execute("SELECT * FROM dll_device_events WHERE LOWER(event_condition) = %s",
                (conditions.DRIVER_UNAUTHORISED,))
    rules = [rule for rule, _ in (parse_rule(r) for r in cur.fetchall()) if rule]
    mine = rules_by_client(cur, rules).get(client, [])
    if not mine:
        return 0
    vehicle = _vehicle_names({imei}).get(imei, imei)
    who = {'driver_uid': driver['driver_uid'], 'full_name': driver['full_name']}
    unit = {'imei': imei, 'name': driver['full_name'], 'client': client}
    written = 0
    for rule in mine:
        for alert in conditions.blocked_assignment_alerts(
                rule['config'], driver['full_name'], vehicle, reason):
            if write_alert(cur, rule, unit, alert, driver=who) is not False:
                written += 1
    return written


def run_alert_sweep(live=True):
    """Check every unit attached to a rule once.

    live=False does everything except writing alerts and state, so a sweep can
    be inspected before it is allowed to notify anyone.
    Returns a summary dict — safe to log.
    """
    summary = {
        'rules': 0, 'rules_by_condition': {}, 'rules_not_checked': {},
        'units_checked': 0, 'units_no_new_positions': 0,
        'units_without_ignition_input': 0, 'first_seen': 0,
        'alerts': 0, 'alerts_by_condition': {}, 'alerts_refused': {},
        'live': bool(live), 'errors': [],
    }
    from .devices import get_cassandra_session

    connection = psycopg2.connect(current_app.config['db_link'])
    try:
        with connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Driver permits first, in their own transaction: they need no
            # rules or units, so the early returns below must not skip them.
            _permit_reminders(connection, cur, live, summary)

            if not _tables_ready(cur):
                summary['errors'].append(
                    'migration 054 has not been applied (dll_alert_rule_state)')
                return summary

            rules, skipped = load_rules(cur)
            summary['rules'] = len(rules)
            for rule in rules.values():
                _count(summary, 'rules_by_condition', rule['condition'])
            summary['rules_not_checked'] = {
                **{c: f'{n} rule(s): {conditions.UNSUPPORTED[c]}'
                   for c, n in skipped['unsupported'].items()},
                **({'invalid_value': skipped['invalid']} if skipped['invalid'] else {}),
                **({'unknown_condition': skipped['unknown']} if skipped['unknown'] else {}),
            }
            if not rules:
                return summary

            # Client-wide driver rules: their own transaction, no units needed.
            _driver_rules(connection, cur, rules, live, summary)

            zone_uids = {z for r in rules.values()
                         if r['condition'] == conditions.GEOFENCE
                         for z in r['config']['zones']}
            zones = load_zones(cur, zone_uids)
            paused = load_paused(cur)
            connection.commit()

            session = get_cassandra_session()
            if session is None:
                summary['errors'].append('unit registry unavailable')
                return summary
            try:
                units = load_units(session)
                heartbeat_stmt = session.prepare(
                    "SELECT last_heartbeat_date, last_heartbeat_time "
                    "FROM dll_pulse_status_registry WHERE device_data_imei = ? LIMIT 1")
            except Exception as error:      # noqa: BLE001
                summary['errors'].append(f'unit registry: {error}')
                return summary

            everyone = all_vehicle_rules(cur, rules, units)
            zone_vehicles = load_zone_vehicles(cur)
            tagged_anywhere = {e for unit in units for e in unit['events']}
            rule_clients = {uid: client_root(cur, r['owner_uid'])
                            for uid, r in rules.items()
                            if r['condition'] == conditions.GEOFENCE and r.get('owner_uid')}
            connection.commit()
            summary['rules_on_all_vehicles'] = sum(len(r) for r in everyone.values())

            now_local = _now_local()
            for unit in units:
                unit_rules = [r for r in rules_for_unit(unit, rules, everyone)
                              if r['condition'] not in conditions.ON_FUEL_ISSUE
                              and r['condition'] not in conditions.CLIENT_WIDE
                              and r['condition'] != conditions.GEOFENCE]
                unit_rules += geofence_rules_for_unit(unit, rules, zone_vehicles,
                                                      rule_clients, tagged_anywhere)
                if not unit_rules:
                    continue
                summary['units_checked'] += 1
                # One unit's failure must not lose the others' work, so each
                # unit is its own transaction.
                try:
                    sweep_unit(cur, session, unit, unit_rules, zones, now_local,
                               live, summary, heartbeat_stmt, paused)
                    connection.commit()
                except Exception as error:      # noqa: BLE001
                    connection.rollback()
                    if len(summary['errors']) < 20:
                        summary['errors'].append(f"{unit['imei']}: {error}")
    finally:
        connection.close()
    return summary


# ── Fuel issues ──────────────────────────────────────────────────────────────

def unit_with_rules(session, imei):
    """{imei, name, client, events} for one unit, or None."""
    stmt = session.prepare(
        "SELECT device_imei, device_name, device_client, events_attached "
        "FROM dll_device_basic_data WHERE device_imei = ?")
    row = session.execute(stmt, (str(imei),)).one()
    if row is None:
        return None
    attached = row.events_attached
    if isinstance(attached, str):
        try:
            attached = json.loads(attached)
        except (TypeError, ValueError):
            attached = []
    return {'imei': str(row.device_imei), 'name': row.device_name or str(row.device_imei),
            'client': str(row.device_client or ''),
            'events': [str(e) for e in (attached or [])]}


def fuel_issue_alerts(cur, issue, profile):
    """Alerts for one FuelMath issue just recorded, from the fuel rules
    attached to its vehicle. Returns how many were written.

    cur      the recording's cursor (RealDictCursor); the alerts commit with
             the issue
    issue    fuel_rules.public_issue() of the new issue
    profile  the vehicle's fuel profile row, or None
    """
    from .devices import get_cassandra_session
    session = get_cassandra_session()
    if session is None:
        return 0
    unit = unit_with_rules(session, issue.get('device_imei'))
    if unit is None:
        return 0
    cur.execute("SELECT * FROM dll_device_events WHERE LOWER(event_condition) = ANY(%s)",
                (list(conditions.ON_FUEL_ISSUE),))
    fuel_rules = {}
    for row in cur.fetchall():
        rule, _ = parse_rule(row)
        if rule is not None:
            fuel_rules[rule['event_uid']] = rule
    if not fuel_rules:
        return 0
    # The fuel rules attached to this vehicle, and its client's fuel rules
    # attached to no vehicle at all (all_vehicle_rules). Only when the client
    # has such a candidate is the whole register read, to be sure it really is
    # attached nowhere.
    client = str(unit.get('client') or '').strip()
    candidates = {uid: r for uid, r in fuel_rules.items()
                  if uid not in unit['events'] and client
                  and client_root(cur, r['owner_uid']) == client}
    everyone = (all_vehicle_rules(cur, candidates, load_units(session))
                if candidates else {})
    written = 0
    for rule in rules_for_unit(unit, fuel_rules, everyone):
        if rule['condition'] == conditions.FUEL_FLAGGED:
            alerts = conditions.evaluate_fuel_flagged(rule['config'], issue)
        else:
            alerts = conditions.evaluate_fuel_consumption(rule['config'], issue, profile)
        driver = ({'driver_uid': issue.get('driver_uid'),
                   'full_name': issue.get('driver_name')}
                  if issue.get('driver_uid') else None)
        for alert in alerts:
            if write_alert(cur, rule, unit, alert, driver=driver) is not False:
                written += 1
    return written


# ── Routes ───────────────────────────────────────────────────────────────────

@alerts_bp.route("/alerts/run", methods=["POST"])
def run_alerts():
    """Run one sweep now. Internal callers send X-Service-Key; staff may also
    run it by hand. Body: {"data": {"live": true}} — live=false is a dry run."""
    if not getattr(g, 'service_call', False):
        user = getattr(g, 'current_user', None)
        if not user:
            return reply('error', 401, 'Please sign in to continue.', '')

    payload = request.get_json(silent=True) or {}
    data = payload.get('data') or {}
    live = data.get('live', True)
    live = str(live).lower() not in ('false', '0', 'no')

    try:
        summary = run_alert_sweep(live=live)
    except Exception as error:
        return reply('error', 500, f'Alert sweep failed: {error}', '')

    if summary.get('alerts') and live:
        by = ', '.join(f'{n} {c}' for c, n in summary['alerts_by_condition'].items())
        log_audit_event(
            actor='alert-engine', action='ALERTS_SENT',
            obj=f"{summary['alerts']} alert(s) ({by}) from {summary['units_checked']} unit(s)",
            domain='ALARM', severity='Info',
        )
    return reply('success', 200, 'Alert sweep complete', summary)


@alerts_bp.route("/alerts/health", methods=["GET"])
@require_staff('alarms.view', 'devices.view')
def alerts_health():
    """What the engine knows right now — for the ops screen."""
    connection = psycopg2.connect(current_app.config['db_link'])
    try:
        with connection:
            with connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                rules, skipped = load_rules(cur)
                by_condition = {}
                for rule in rules.values():
                    by_condition[rule['condition']] = by_condition.get(rule['condition'], 0) + 1
                cur.execute("SELECT COUNT(*) AS units, MAX(last_checked) AS last_checked "
                            "FROM dll_geozone_presence")
                presence = cur.fetchone() or {}
                last_sweep, units = presence.get('last_checked'), None
                if _tables_ready(cur):
                    cur.execute("SELECT COUNT(*) AS units, MAX(updated_at) AS last "
                                "FROM dll_alert_unit_cursor")
                    row = cur.fetchone() or {}
                    units = row.get('units', 0)
                    last_sweep = row.get('last') or last_sweep
                cur.execute("SELECT condition, COUNT(*) AS n FROM dll_event_notifications "
                            "WHERE condition = ANY(%s) "
                            "AND date_triggered > NOW() - INTERVAL '24 hours' "
                            "GROUP BY condition", (list(conditions.SUPPORTED),))
                recent = {r['condition']: r['n'] for r in cur.fetchall()}
    finally:
        connection.close()
    return reply('success', 200, 'Alert engine status', {
        'rules_by_condition': by_condition,
        'rules_not_checked': {**skipped['unsupported'],
                              'invalid_value': skipped['invalid'],
                              'unknown_condition': skipped['unknown']},
        'geofence_rules': by_condition.get(conditions.GEOFENCE, 0),
        'tracked_unit_zones': presence.get('units', 0),
        'tracked_units': units,
        'migration_054_applied': units is not None,
        'last_sweep': str(last_sweep or ''),
        'alerts_last_24h': recent,
    })
