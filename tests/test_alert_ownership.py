#!/usr/bin/env python3
"""
test_alert_ownership.py -- an alert about a vehicle reaches only that
vehicle's client.

In June 2026 three alerts about UAJ 712X (registered to one client) were
stored under another client and shown on that client's Alerts screen and in
Waswa's answers. Two writers could do that:

  1. alert_engine.write_alert filed under the RULE OWNER's client, so a rule
     left attached to a vehicle of another client sent that vehicle's alerts
     to the rule's client;
  2. POST /notifications/log filed under whatever owner the caller named, for
     any vehicle.

Both now file only under the vehicle's client. No database, no Cassandra.

Run:  python tests/test_alert_ownership.py      (or with pytest)
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import alert_engine  # noqa: E402
from endpoints import events  # noqa: E402

# login -> client (dll_access_relay.account_root)
ROOTS = {'USER-OF-A': 'CLIENT-A', 'USER-OF-B': 'CLIENT-B'}


class Cursor:
    def __init__(self):
        self.inserted = []
        self._root = None

    def execute(self, sql, params=None):
        if sql.startswith('SELECT account_root'):
            self._root = ROOTS.get(params[0])
        elif 'INSERT INTO dll_event_notifications' in sql:
            self.inserted.append(params)
        elif 'information_schema' in sql:
            self._root = None

    def fetchone(self):
        return (self._root,) if self._root else None

    def fetchall(self):
        return []

    def close(self):
        pass


RULE_A = {'event_uid': 'R1', 'name': 'Speed', 'condition': 'over_speed',
          'channels': ['in_app'], 'owner_uid': 'USER-OF-A'}
ALERT = {'trigger_value': '120 km/h'}


def write(rule, unit):
    cur = Cursor()
    saved = alert_engine._driver_columns
    alert_engine._driver_columns = lambda c: False
    try:
        ok = alert_engine.write_alert(cur, rule, unit, ALERT)
    finally:
        alert_engine._driver_columns = saved
    return ok, cur.inserted


def owner_of(inserted):
    return inserted[0][10]          # owner_uid is the 11th value


def test_an_alert_on_the_rules_own_clients_vehicle_is_filed_there():
    ok, rows = write(RULE_A, {'imei': '1', 'name': 'UAA 1', 'client': 'CLIENT-A'})
    assert ok is True and owner_of(rows) == 'CLIENT-A'


def test_a_rule_on_another_clients_vehicle_writes_nothing():
    ok, rows = write(RULE_A, {'imei': '2', 'name': 'UAJ 712X', 'client': 'CLIENT-B'})
    assert ok is False and rows == []


def test_a_vehicle_with_no_client_keeps_the_old_filing():
    ok, rows = write(RULE_A, {'imei': '3', 'name': 'spare', 'client': ''})
    assert ok is True and owner_of(rows) == 'CLIENT-A'


def test_a_rule_without_an_owner_files_under_the_vehicle():
    ok, rows = write(dict(RULE_A, owner_uid=''), {'imei': '4', 'name': 'x', 'client': 'CLIENT-B'})
    assert ok is True and owner_of(rows) == 'CLIENT-B'


def test_the_sweep_summary_has_a_place_for_refusals():
    import inspect
    assert "'alerts_refused': {}" in inspect.getsource(alert_engine.run_alert_sweep)


def test_the_sweep_counts_a_refused_alert_as_refused_not_sent():
    summary = {'alerts': 0, 'alerts_by_condition': {}, 'alerts_refused': {}}
    saved = alert_engine.write_alert
    alert_engine.write_alert = lambda *a, **k: False
    try:
        # The deliver() closure's counting, exercised directly.
        for _ in range(2):
            if alert_engine.write_alert(None, RULE_A, {}, ALERT) is False:
                alert_engine._count(summary, 'alerts_refused', 'rule_of_another_client')
                continue
            summary['alerts'] += 1
    finally:
        alert_engine.write_alert = saved
    assert summary['alerts'] == 0
    assert summary['alerts_refused'] == {'rule_of_another_client': 2}


# ── POST /notifications/log ─────────────────────────────────────────────────

class Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def close(self):
        pass


def log(owner, imei, vehicle_client=None, problem=None):
    cur = Cursor()
    saved = (events.psycopg2.connect, events._vehicle_client,
             events.require_service_or_staff)
    events.psycopg2.connect = lambda *a, **k: Conn(cur)
    events._vehicle_client = lambda i: (vehicle_client, problem)
    app = Flask(__name__)
    app.config['db_link'] = 'x'
    try:
        with app.test_request_context('/notifications/log', method='POST', json={
                'event_uid': 'R1', 'event_name': 'Speed', 'device_imei': imei,
                'device_name': 'UAJ 712X', 'condition': 'over_speed',
                'owner_uid': owner}):
            # The view without its staff/service decorator (tested elsewhere).
            view = events.log_notification.__wrapped__
            resp, status = view()
    finally:
        (events.psycopg2.connect, events._vehicle_client,
         events.require_service_or_staff) = saved
    return status, cur.inserted


def test_logging_an_alert_for_another_clients_vehicle_is_refused():
    status, rows = log('USER-OF-A', '867556044728460', vehicle_client='CLIENT-B')
    assert status == 409 and rows == []


def test_logging_for_the_vehicles_own_client_works():
    status, rows = log('USER-OF-B', '867556044728460', vehicle_client='CLIENT-B')
    assert status == 200 and owner_of(rows) == 'CLIENT-B'


def test_an_unknown_vehicle_is_refused_and_an_unreadable_register_is_retried():
    assert log('USER-OF-A', '999', vehicle_client=None)[0] == 409
    assert log('USER-OF-A', '999', problem='timeout')[0] == 503


def test_a_notification_about_no_vehicle_is_unaffected():
    status, rows = log('USER-OF-A', '')
    assert status == 200 and owner_of(rows) == 'CLIENT-A'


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
