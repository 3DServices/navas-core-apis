"""
GET /fleet/<client_uid>/summary -- the dashboard's fleet status and geofence
presence in one call.

What it reads, once per request:

  * the units registered to the client (Cassandra unit register);
  * every unit's latest live position, in one Redis MGET of the
    device:location:<imei> snapshots the live feed keeps (the same keys the
    device listings read);
  * for a unit with no usable snapshot, its last heartbeat
    (dll_pulse_status_registry), so a quiet unit still gets a "silent for"
    age -- fired together, as fleet_liveness does;
  * the client's geofences, filtered by the caller's resource grants exactly
    as the geofence list is;
  * the last two days' geofence alerts: today's are the entries and exits,
    and entry -> exit pairs give dwell times (a visit that began yesterday
    and ended today still counts).

The arithmetic is in fleet_summary.py. The geofence part can fail on its own:
the fleet status still comes back and `zones` is null with a note.
"""

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import psycopg2.extras
import requests
from flask import Blueprint

from . import db_pool, fleet_summary
from .alert_engine import _ring, point_in_ring
from .device_listing import _redis
from .globals import reply, require_auth
from .resources import resource_policy
from .waswa_fleet import FleetUnavailable, _cassandra, _stamp, _units_of

fleet_bp = Blueprint('fleet', __name__)
log = logging.getLogger('fleet')

MGET_CHUNK = 500

# How far back crossings are read to pair today's exits with their entries.
CROSSINGS_LOOKBACK = timedelta(days=2)

# Heartbeat point reads for units the live feed has no snapshot for. A fleet
# with more such units than this gets the rest counted as unread, and says so.
MAX_HEARTBEAT_LOOKUPS = 500


# The live feed (narvasocket) serves the same snapshots Redis holds, one
# stream per unit. A development machine has no Redis, so the dashboard's
# fleet status and Waswa's fleet_status could never be read there. With
# LIVE_FEED_URL set, an unreachable Redis is read through the feed instead.
# Unset -- the server -- an unreachable Redis is still an outage.
LIVE_FEED_URL = os.environ.get('LIVE_FEED_URL', '').strip().rstrip('/')
LIVE_FEED_WAIT_S = 8
# The whole read of one unit. The feed takes about 2.5 s a unit alone but
# serves them one after another: 35 at once took 7-10 s each (9 Nov), and an
# 8 s limit cut off all but one, every vehicle then counted as having
# nothing live -- UA 628BV, moving at 23 km/h, came out no_position.
LIVE_FEED_DEADLINE_S = 25
LIVE_FEED_PARALLEL = 64

# After Redis fails, live reads skip it for this long (straight to the live
# feed, or "store down") instead of each waiting out the failed connection.
REDIS_RETRY_AFTER_S = 60
_redis_down_until = 0.0

# A unit the feed did not answer for: not checked, unlike one it has nothing
# for (absent from the snapshots).
UNREAD = object()


class _LiveStoreDown(Exception):
    pass


class _FeedCutOff(Exception):
    pass


def _feed_snapshot(imei):
    """The unit's snapshot from the live feed: its first position frame, None
    when the feed says it has nothing (or stays quiet). Raises on a failed
    connection, so a feed that is down is not read as a fleet with no data.

    The read timeout is per gap between reads: a stream of heartbeats alone
    never trips it, so the whole read is also held to LIVE_FEED_DEADLINE_S.
    Past it the read fails (the unit is not checked); it is not read as a
    unit with nothing live."""
    url = '%s/data-stream/%s/x-location' % (LIVE_FEED_URL, imei)
    deadline = time.monotonic() + LIVE_FEED_DEADLINE_S
    with requests.get(url, stream=True, timeout=(5, LIVE_FEED_WAIT_S),
                      headers={'Accept': 'text/event-stream'}) as response:
        response.raise_for_status()
        # A byte at a time: by default lines are only handed over once 512
        # bytes have come, so a short frame waited for the read timeout and
        # the deadline below was not checked for many heartbeats. A unit's
        # stream is a few KB at most before its first frame.
        for line in response.iter_lines(chunk_size=1, decode_unicode=True):
            if time.monotonic() > deadline:
                raise _FeedCutOff('no frame within %d s' % LIVE_FEED_DEADLINE_S)
            if not line or not line.startswith('data:'):
                continue
            try:
                message = json.loads(line[5:])
            except ValueError:
                continue
            state = str(message.get('status') or '').lower()
            if state == 'heartbeat':
                continue
            if state == 'success' and isinstance(message.get('data'), dict):
                return message['data']
            return None
    return None


def _feed_snapshots(imeis):
    """{imei: snapshot} through the live feed; UNREAD for a unit it did not
    answer for. Raises _LiveStoreDown when no unit could be read at all."""
    def read(imei):
        try:
            return imei, _feed_snapshot(imei), None
        except Exception as error:      # noqa: BLE001
            return imei, None, error
    out, failed = {}, []
    with ThreadPoolExecutor(max_workers=min(LIVE_FEED_PARALLEL, max(1, len(imeis)))) as pool:
        for imei, snapshot, error in pool.map(read, imeis):
            if error is not None:
                failed.append(error)
                out[imei] = UNREAD
            elif snapshot is not None:
                out[imei] = snapshot
    if imeis and len(failed) == len(imeis):
        raise _LiveStoreDown('the live feed could not be read: %s' % failed[0])
    if failed:
        log.warning('fleet summary: %d of %d units unreadable on the live feed',
                    len(failed), len(imeis))
    return out


def _snapshots(imeis):
    """{imei: snapshot dict}. Raises _LiveStoreDown when Redis cannot be read:
    an unreachable store must not be reported as a fleet with no positions.
    With LIVE_FEED_URL set, the live feed is read instead.

    Once Redis has failed it is not tried again for REDIS_RETRY_AFTER_S:
    every live read used to wait out the failed connection first."""
    global _redis_down_until
    if time.monotonic() < _redis_down_until:
        if LIVE_FEED_URL:
            return _feed_snapshots(imeis)
        raise _LiveStoreDown('Redis unreachable (not retried for %d s)'
                             % REDIS_RETRY_AFTER_S)
    out = {}
    for start in range(0, len(imeis), MGET_CHUNK):
        chunk = imeis[start:start + MGET_CHUNK]
        try:
            raw = _redis().mget(['device:location:%s' % imei for imei in chunk])
        except Exception as error:      # noqa: BLE001
            _redis_down_until = time.monotonic() + REDIS_RETRY_AFTER_S
            if LIVE_FEED_URL:
                log.info('fleet summary: Redis unreachable (%s); reading the live feed', error)
                return _feed_snapshots(imeis)
            raise _LiveStoreDown(str(error)) from error
        for imei, value in zip(chunk, raw):
            if not value:
                continue
            try:
                snapshot = json.loads(value)
            except ValueError:
                continue
            if isinstance(snapshot, dict):
                out[imei] = snapshot
    return out


def _snapshot_seen(snapshot):
    """When the snapshot was written: last_update_epoch, else its local
    date and time. None when neither reads."""
    epoch = snapshot.get('last_update_epoch')
    if epoch:
        try:
            return datetime.fromtimestamp(float(epoch))
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return _stamp(snapshot.get('local_system_datestamp'),
                  snapshot.get('local_system_timestamp'))


def _heartbeats(imeis):
    """{imei: datetime | 'never' | 'unread'} from the heartbeat registry."""
    out = {imei: 'unread' for imei in imeis}
    if not imeis:
        return out
    try:
        session = _cassandra()
        if session is None:
            return out
        stmt = session.prepare(
            "SELECT last_heartbeat_date, last_heartbeat_time "
            "FROM dll_pulse_status_registry WHERE device_data_imei = ? LIMIT 1")
    except Exception as error:          # noqa: BLE001
        log.warning('fleet summary: heartbeat registry unavailable: %s', error)
        return out

    pending = []
    for imei in imeis:
        try:
            pending.append((imei, session.execute_async(stmt, (imei,))))
        except Exception:               # noqa: BLE001
            pass
    for imei, future in pending:
        try:
            row = future.result().one()
        except Exception:               # noqa: BLE001
            continue
        if row is None:
            out[imei] = 'never'
            continue
        seen = _stamp(getattr(row, 'last_heartbeat_date', None),
                      getattr(row, 'last_heartbeat_time', None))
        if seen is not None:
            out[imei] = seen
    return out


def _readings(units):
    """One fleet_summary reading per unit, plus any notes on what was not
    checked."""
    imeis = [u['imei'] for u in units if u.get('imei')]
    snapshots = _snapshots(imeis)

    readings = {}
    need_heartbeat = []
    for unit in units:
        imei = unit.get('imei')
        if not imei:
            continue
        snapshot = snapshots.get(imei)
        if snapshot is UNREAD:
            # The feed did not answer: its last position is unknown, and a
            # heartbeat alone would call a moving unit no_position or silent.
            readings[imei] = {'imei': imei, 'name': unit.get('name'),
                              'snapshot': None, 'seen': None, 'unread': True,
                              'never': False}
            continue
        seen = _snapshot_seen(snapshot) if snapshot else None
        readings[imei] = {'imei': imei, 'name': unit.get('name'),
                          'snapshot': snapshot, 'seen': seen, 'unread': False,
                          'never': False}
        if seen is None:
            need_heartbeat.append(imei)

    notes = []
    looked_up = need_heartbeat[:MAX_HEARTBEAT_LOOKUPS]
    if len(need_heartbeat) > len(looked_up):
        notes.append('%d units have no live position and were not looked up '
                     'in the heartbeat registry; they are counted as unread.'
                     % (len(need_heartbeat) - len(looked_up)))
    beats = _heartbeats(looked_up)
    for imei in need_heartbeat:
        beat = beats.get(imei, 'unread')
        if beat == 'unread':
            readings[imei]['unread'] = True
        elif beat == 'never':
            # No heartbeat row -- and only "never" with no live snapshot
            # either: a snapshot that could not be dated still reported.
            readings[imei]['never'] = not readings[imei]['snapshot']
        else:
            readings[imei]['seen'] = beat
    return list(readings.values()), notes


def _zones_and_crossings(client_uid, since):
    """(zones, crossings since `since`) for the client, as the caller may see
    them."""
    policy = resource_policy()
    connection = db_pool.connect()
    try:
        with connection:
            with connection.cursor(
                    cursor_factory=psycopg2.extras.RealDictCursor) as cursor:
                # SELECT *: zones made before migrations 043 and 048 have no
                # geozone_shape or geozone_category column.
                cursor.execute(
                    "SELECT * FROM dll_geozones "
                    "WHERE geozone_owner = %s OR geozone_uid = ANY(%s)",
                    (str(client_uid), policy.granted_uids('geozone')))
                rows = [dict(r) for r in cursor.fetchall()]
                cursor.execute(
                    "SELECT device_imei, geozone_name, breach_type, date_triggered "
                    "FROM dll_event_notifications "
                    "WHERE owner_uid = %s AND COALESCE(geozone_name, '') <> '' "
                    "AND date_triggered >= %s",
                    (str(client_uid), since))
                crossings = [{'imei': r.get('device_imei'),
                              'zone': r.get('geozone_name'),
                              'type': r.get('breach_type'),
                              'at': r.get('date_triggered')}
                             for r in cursor.fetchall()]
    finally:
        connection.close()

    rows = policy.apply('geozone', rows, 'geozone_uid')
    zones = [{'name': r.get('geozone_name') or 'Zone',
              'ring': _ring(r.get('geozone_points')),
              'shape': r.get('geozone_shape') or 'polygon',
              'category': r.get('geozone_category')} for r in rows]
    return zones, crossings


@fleet_bp.route('/fleet/<client_uid>/summary', methods=['GET'])
@require_auth
def fleet_summary_route(client_uid):
    try:
        units = _units_of(str(client_uid))
    except FleetUnavailable as error:
        log.warning('fleet summary: unit register unavailable: %s', error)
        return reply('error', 503,
                     'The unit register is temporarily unavailable, '
                     'please retry', '')

    try:
        readings, notes = _readings(units)
    except _LiveStoreDown as error:
        log.warning('fleet summary: live store unavailable: %s', error)
        return reply('error', 503,
                     'Live positions are temporarily unavailable, '
                     'please retry', '')
    except Exception as error:          # noqa: BLE001
        log.exception('fleet summary failed: %s', error)
        return reply('error', 500, 'Could not build the fleet summary', '')

    now = datetime.now()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    zones = None
    try:
        zone_rows, crossings = _zones_and_crossings(
            client_uid, midnight - CROSSINGS_LOOKBACK)
        zones = fleet_summary.zone_presence(
            readings, zone_rows, now, point_in_ring, crossings, since=midnight)
    except Exception as error:          # noqa: BLE001
        log.warning('fleet summary: geofences unavailable: %s', error)
        notes.append('Geofence presence could not be read.')

    return reply('success', 200, 'Fleet summary', {
        'client_uid': str(client_uid),
        'generated_at': now.isoformat(sep=' ', timespec='seconds'),
        'silent_after_minutes': int(
            fleet_summary.SILENT_AFTER.total_seconds() // 60),
        'units_registered': len(units),
        'fleet': fleet_summary.fleet_status(readings, now),
        # Each unit's state, for screens that list units (Live Monitoring
        # tells Offline from No data with it: it reads only the live feed).
        'unit_states': {r['imei']: fleet_summary.classify(r, now) for r in readings},
        'zones': zones,
        'notes': notes,
    })
