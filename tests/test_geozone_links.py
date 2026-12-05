#!/usr/bin/env python3
"""
test_geozone_links.py -- attaching vehicles to a geofence and deleting one
keep vehicles and alert rules consistent.

  - Attach handles every vehicle (it stopped at the first one already
    attached and skipped the rest), and refuses a geofence that doesn't exist.
  - Delete takes the geofence out of every vehicle's attachments and every
    entry/exit rule's zones (its old cleanup compared a JSON list with one id
    and never matched), and reports rules left with no geofence.

Runs against the real tables INSIDE ONE TRANSACTION THAT IS ALWAYS ROLLED
BACK; the routes are given that transaction's connection, so nothing they do
is committed.

Run:  python tests/test_geozone_links.py
"""

import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402
from flask import Flask  # noqa: E402

from config import DB_LINK  # noqa: E402
from endpoints import geozones as gz  # noqa: E402


class _NoCommit:
    """The test transaction, as the routes' connection: `with conn:` would
    commit a real connection, so it does nothing here."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self, *args, **kwargs):
        return self.conn.cursor(*args, **kwargs)

    def close(self):
        pass


def _zone(cur):
    uid = 'TEST-GZ-' + uuid.uuid4().hex[:12]
    cur.execute("INSERT INTO dll_geozones (geozone_uid, geozone_name) VALUES (%s, %s)",
                (uid, 'test zone ' + uid[-4:]))
    return uid


def _vehicle(cur, zones):
    imei = 'TEST' + uuid.uuid4().hex[:11]
    cur.execute("INSERT INTO dll_geozone_attachments (device_imei, attached_geozones) "
                "VALUES (%s, %s)", (imei, json.dumps(zones)))
    return imei


def _rule(cur, zones):
    uid = 'TEST-EV-' + uuid.uuid4().hex[:12]
    cur.execute("INSERT INTO dll_device_events (event_local_uid, event_display_name, "
                "event_condition, event_condition_value) VALUES (%s, %s, %s, %s)",
                (uid, 'test rule', 'geofence_breach',
                 json.dumps({'zones': zones, 'breach_type': 'both'})))
    return uid


def _zones_of(cur, imei):
    cur.execute("SELECT attached_geozones FROM dll_geozone_attachments WHERE device_imei=%s",
                (imei,))
    return gz._zone_list(cur.fetchone()[0])


def _rule_zones(cur, uid):
    cur.execute("SELECT event_condition_value FROM dll_device_events WHERE event_local_uid=%s",
                (uid,))
    return json.loads(cur.fetchone()[0])['zones']


def _route(conn, method, url, body=None):
    saved = gz.psycopg2.connect
    gz.psycopg2.connect = lambda dsn: _NoCommit(conn)
    app = Flask(__name__)
    app.config['db_link'] = 'test'
    app.register_blueprint(gz.geozones_bp)
    try:
        client = app.test_client()
        resp = client.open(url, method=method, json=body)
    finally:
        gz.psycopg2.connect = saved
    return resp.status_code, resp.get_json()


def _run(test):
    conn = psycopg2.connect(DB_LINK)
    try:
        with conn.cursor() as cur:
            test(conn, cur)
    finally:
        conn.rollback()     # never commit
        conn.close()


def t_attach_handles_every_vehicle(conn, cur):
    zone = _zone(cur)
    already = _vehicle(cur, [zone])
    other = _vehicle(cur, [])
    new = 'TEST' + uuid.uuid4().hex[:11]
    status, body = _route(conn, 'POST', f'/geozones/{zone}/attach',
                          {'data': {'devices': [already, other, new]}})
    assert status == 200, body
    assert body['data'] == {'attached': [other, new], 'already_attached': [already]}, body
    assert _zones_of(cur, other) == [zone] and _zones_of(cur, new) == [zone]


def t_attach_refuses_a_geofence_that_does_not_exist(conn, cur):
    status, _ = _route(conn, 'POST', '/geozones/TEST-GZ-missing00/attach',
                       {'data': {'devices': ['TEST1']}})
    assert status == 404


def t_delete_unlinks_vehicles_and_rules(conn, cur):
    zone, keep = _zone(cur), _zone(cur)
    v1, v2 = _vehicle(cur, [zone, keep]), _vehicle(cur, [keep])
    both, only = _rule(cur, [zone, keep]), _rule(cur, [zone])
    status, body = _route(conn, 'DELETE', f'/geozones/{zone}/delete')
    assert status == 200, body
    assert _zones_of(cur, v1) == [keep] and _zones_of(cur, v2) == [keep]
    assert _rule_zones(cur, both) == [keep] and _rule_zones(cur, only) == []
    data = body['data']
    assert data['vehicles_detached'] == [v1]
    assert set(data['rules_updated']) == {both, only}
    assert [r['event_uid'] for r in data['rules_without_geofence']] == [only]
    cur.execute("SELECT 1 FROM dll_geozones WHERE geozone_uid=%s", (zone,))
    assert cur.fetchone() is None


TESTS = [v for k, v in sorted(globals().items()) if k.startswith('t_')]


def test_geozone_links():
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
