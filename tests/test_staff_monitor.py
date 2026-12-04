#!/usr/bin/env python3
"""
test_staff_monitor.py -- 3D Services staff watch every client's drivers and
fuel refills from the CMS (staff_monitor.py).

    * the overview counts each client's drivers, permits and refills;
    * the alert feed has refills (flagged or not), confirmed fuel losses,
      voided refills and permits reaching each reminder stage;
    * staff see all of a driver's details;
    * a staff view is audited with no tenant, so the client never sees it;
    * customer logins, and staff without the permission, are refused;
    * staff with one of the two permissions get only that kind of alert.

The routes run in the real blueprint against an in-memory stand-in for the
tables they read, so nothing reaches a database.

Run:  python tests/test_staff_monitor.py      (or with pytest)
"""

import os
import sys
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import globals as gl  # noqa: E402
from endpoints import staff_monitor as sm  # noqa: E402

TODAY = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 12, 0)


# ── The pure rules ──────────────────────────────────────────────────────────

def _driver(uid, client, status='active', expiry=date(2028, 1, 1), assigned=True, **kw):
    return dict({'driver_uid': uid, 'client_uid': client, 'full_name': 'Driver ' + uid,
                 'status': status, 'permit_expiry': expiry, 'assigned': assigned,
                 'current_imei': 'IMEI-' + uid if assigned else None}, **kw)


def _refill(uid, client, flags='', review='none', created=NOW, **kw):
    return dict({'issue_uid': uid, 'client_uid': client, 'device_imei': 'IMEI-1',
                 'driver_uid': 'D1', 'driver_name': 'Driver D1', 'litres': 40,
                 'total_cost': 200000, 'flags': flags, 'review_state': review,
                 'review_note': None, 'reviewed_at': None, 'voided_at': None,
                 'void_reason': None, 'issued_at': created, 'created_at': created}, **kw)


CLIENTS = [{'client_uid': 'C1', 'client_name': 'Mukwano'},
           {'client_uid': 'C2', 'client_name': 'Quiet Co'}]


def test_the_overview_counts_each_clients_drivers_and_refills():
    drivers = [
        _driver('D1', 'C1'),
        _driver('D2', 'C1', assigned=False),
        _driver('D3', 'C1', expiry=TODAY + timedelta(days=10)),
        _driver('D4', 'C1', expiry=TODAY - timedelta(days=1)),
        _driver('D5', 'C1', status='blacklisted', expiry=TODAY - timedelta(days=100)),
        _driver('D6', 'NOT-A-CLIENT'),
    ]
    fuel = [
        _refill('F1', 'C1'),
        _refill('F2', 'C1', flags='more_than_used', review='open'),
        _refill('F3', 'C1', flags='not_stopped', review='confirmed_loss',
                issued_at=NOW + timedelta(hours=1)),
    ]
    rows = sm.overview_rows(CLIENTS, drivers, fuel, TODAY)
    assert [r['client_uid'] for r in rows] == ['C1', 'C2']     # needs attention first
    c1 = rows[0]
    assert c1['drivers'] == {'total': 5, 'active': 4, 'suspended': 0, 'blacklisted': 1,
                             'inactive': 0, 'active_without_vehicle': 1,
                             'permits_expiring': 1, 'permits_expired': 1}
    assert c1['fuel']['refills'] == 3
    assert c1['fuel']['litres'] == 120.0 and c1['fuel']['cost'] == 600000
    assert c1['fuel']['flagged'] == 2
    assert c1['fuel']['open_reviews'] == 1 and c1['fuel']['confirmed_losses'] == 1
    assert c1['fuel']['last_refill_at'] == (NOW + timedelta(hours=1)).isoformat()
    assert c1['attention'] == 4
    assert rows[1]['drivers']['total'] == 0 and rows[1]['fuel']['refills'] == 0
    assert rows[1]['attention'] == 0


def test_a_refill_is_an_alert_and_a_flagged_one_says_why():
    since = NOW - timedelta(days=1)
    plain, flagged = sm.fuel_alerts(
        [_refill('F1', 'C1', flags='first_full_tank'),
         _refill('F2', 'C1', flags='over_capacity,no_profile', review='open')], since)
    assert plain['kind'] == sm.REFILL and plain['detail'] is None
    assert flagged['kind'] == sm.REFILL_FLAGGED
    assert flagged['detail'] == 'More litres than the tank holds.'


def test_a_confirmed_loss_and_a_void_are_alerts_of_their_own():
    since = NOW - timedelta(days=1)
    old = NOW - timedelta(days=5)
    alerts = sm.fuel_alerts(
        [_refill('F1', 'C1', created=old, review='confirmed_loss',
                 reviewed_at=NOW, review_note='Siphoned at the depot'),
         _refill('F2', 'C1', created=old, voided_at=NOW, void_reason='Typed twice')],
        since)
    assert [(a['kind'], a['detail']) for a in alerts] == [
        (sm.FUEL_LOSS, 'Siphoned at the depot'),
        (sm.REFILL_VOIDED, 'Typed twice')]


def test_older_events_are_not_alerts():
    since = NOW - timedelta(days=1)
    old = NOW - timedelta(days=5)
    assert sm.fuel_alerts([_refill('F1', 'C1', created=old, review='explained',
                                   reviewed_at=NOW)], since) == []


def test_a_permit_is_an_alert_at_each_reminder_stage():
    since = datetime.combine(TODAY - timedelta(days=60), datetime.min.time())
    drivers = [
        _driver('D1', 'C1', expiry=TODAY + timedelta(days=20)),   # 30-day stage
        _driver('D2', 'C1', expiry=TODAY + timedelta(days=5)),    # 7-day stage
        _driver('D3', 'C1', expiry=TODAY - timedelta(days=3)),    # expired
        _driver('D4', 'C1', expiry=TODAY + timedelta(days=45)),   # not yet
        _driver('D5', 'C1', status='inactive', expiry=TODAY),     # not driving
    ]
    alerts = {a['driver_uid']: a for a in sm.permit_alerts(drivers, TODAY, since)}
    assert set(alerts) == {'D1', 'D2', 'D3'}
    assert alerts['D1']['kind'] == sm.PERMIT_EXPIRING
    assert alerts['D1']['at'].date() == TODAY + timedelta(days=20) - timedelta(days=30)
    assert alerts['D2']['at'].date() == TODAY + timedelta(days=5) - timedelta(days=7)
    assert alerts['D3']['kind'] == sm.PERMIT_EXPIRED
    assert alerts['D3']['at'].date() == TODAY - timedelta(days=2)
    assert alerts['D3']['days_left'] == -3
    # A new stage is a new alert: the id carries it.
    ids = {sm.alert_id(a) for a in alerts.values()}
    assert len(ids) == 3 and all(':' in i for i in ids)


def test_alerts_come_newest_first_with_names_and_severity():
    alerts = [
        {'kind': sm.REFILL, 'issue_uid': 'F1', 'client_uid': 'C1',
         'device_imei': 'IMEI-1', 'at': NOW - timedelta(hours=2)},
        {'kind': sm.FUEL_LOSS, 'issue_uid': 'F2', 'client_uid': 'C9',
         'device_imei': None, 'at': NOW},
    ]
    out = sm.finish_alerts(alerts, {'C1': 'Mukwano'}, {'IMEI-1': 'UBA 123X'}, 10)
    assert [a['id'] for a in out] == ['fuel_loss:F2', 'fuel_refill:F1']
    assert out[0]['severity'] == 'alarm' and out[1]['severity'] == 'info'
    assert out[0]['client_name'] == 'C9' and out[0]['vehicle_name'] is None
    assert out[1]['client_name'] == 'Mukwano' and out[1]['vehicle_name'] == 'UBA 123X'
    assert out[0]['at'] == NOW.isoformat()
    assert len(sm.finish_alerts(alerts, {}, {}, 1)) == 1


# ── Running the real routes ─────────────────────────────────────────────────

FULL_DRIVER = {
    'driver_uid': 'D1', 'full_name': 'Okello James', 'phone': '+256700000001',
    'permit_number': 'UG123456', 'permit_expiry': date(2028, 1, 1),
    'permit_classes': 'B,C', 'ibutton_id': 'ABCDEF01', 'national_id': 'CM90012345ABCD',
    'employee_number': 'E-7', 'photo_file': 'D1_x.jpg', 'emergency_name': 'Akello',
    'emergency_phone': '+256700000002', 'home_branch': 'Kampala', 'notes': 'Night shift',
    'status': 'active', 'status_reason': None, 'created_at': datetime(2026, 1, 1),
    'current_imei': 'IMEI-1', 'assigned_at': datetime(2026, 2, 1),
}


class Cursor:
    def __init__(self):
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        s = ' '.join(sql.split())
        if s.startswith('SELECT client_name FROM dll_client_accounts'):
            self.rows = [{'client_name': 'Mukwano'}] if params[0] == 'C1' else []
        elif s.startswith('SELECT client_uid, client_name FROM dll_client_accounts'):
            self.rows = list(CLIENTS)
        elif s.startswith('SELECT d.client_uid, d.status, d.permit_expiry'):
            self.rows = [_driver('D1', 'C1')]
        elif s.startswith('SELECT client_uid, litres, total_cost'):
            self.rows = [_refill('F1', 'C1')]
        elif s.startswith('SELECT f.issue_uid, f.client_uid'):
            self.rows = [_refill('F1', 'C1', created=datetime.now() - timedelta(minutes=5))]
        elif s.startswith('SELECT d.driver_uid, d.client_uid, d.full_name'):
            self.rows = [_driver('D1', 'C1', expiry=date.today() + timedelta(days=3))]
        elif s.startswith('SELECT d.driver_uid, d.full_name, d.phone'):
            assert params[0] == 'C1'
            self.rows = [dict(FULL_DRIVER)]
        else:
            raise AssertionError('unexpected SQL: ' + s)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Conn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self, **kw):
        return Cursor()

    def close(self):
        pass


class Harness:
    def __init__(self, role='admin', account_type='inhouse', perms=('drivers.monitor', 'fuel.monitor')):
        self.audit = []
        self.saved = [(gl, '_extract_account_uid', gl._extract_account_uid),
                      (gl, '_get_user_permissions', gl._get_user_permissions),
                      (sm, 'log_audit_event', sm.log_audit_event),
                      (sm.db_pool, 'connect', sm.db_pool.connect),
                      (sm, '_vehicle_names', sm._vehicle_names)]
        gl._extract_account_uid = lambda: 'STAFF-1'
        gl._get_user_permissions = lambda uid: (role, account_type, 'ROOT-3D', list(perms))
        sm.log_audit_event = lambda **kw: self.audit.append(kw)
        sm.db_pool.connect = lambda *a, **k: Conn()
        sm._vehicle_names = lambda imeis: {i: 'Vehicle ' + i for i in imeis if i}
        app = Flask(__name__)
        app.register_blueprint(sm.staff_monitor_bp)
        self.client = app.test_client()

    def close(self):
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)

    def get(self, url):
        r = self.client.get(url)
        return r.status_code, r.get_json() or {}


def _with(fn, **kw):
    h = Harness(**kw)
    try:
        return fn(h)
    finally:
        h.close()


def test_staff_see_the_overview():
    status, body = _with(lambda h: h.get('/staff/monitor/overview'))
    assert status == 200, body
    rows = {r['client_uid']: r for r in body['data']['clients']}
    assert rows['C1']['drivers']['total'] == 1 and rows['C1']['fuel']['refills'] == 1
    assert body['data']['days'] == 30


def test_staff_see_all_of_a_drivers_details_and_the_view_is_hidden_from_the_client():
    def run(h):
        return h.get('/staff/monitor/clients/C1/drivers'), h.audit
    (status, body), audit = _with(run)
    assert status == 200, body
    d = body['data']['drivers'][0]
    for key in ('phone', 'permit_number', 'national_id', 'emergency_phone',
                'ibutton_id', 'employee_number', 'notes'):
        assert d[key] == FULL_DRIVER[key], key
    assert d['has_photo'] is True and d['vehicle_name'] == 'Vehicle IMEI-1'
    assert body['data']['client_name'] == 'Mukwano'
    assert len(audit) == 1
    assert audit[0]['tenant_id'] is None and audit[0]['action'] == 'STAFF_VIEW_DRIVERS'
    assert audit[0]['meta']['client_uid'] == 'C1'


def test_an_unknown_client_is_not_found():
    status, _ = _with(lambda h: h.get('/staff/monitor/clients/NOPE/drivers'))
    assert status == 404


def test_the_alert_feed_has_fuel_and_driver_alerts():
    status, body = _with(lambda h: h.get('/staff/monitor/alerts'))
    assert status == 200, body
    kinds = {a['kind'] for a in body['data']['alerts']}
    assert kinds == {sm.REFILL, sm.PERMIT_EXPIRING}
    assert all(a['client_name'] == 'Mukwano' for a in body['data']['alerts'])


def test_staff_with_one_permission_get_only_that_kind_of_alert():
    _, body = _with(lambda h: h.get('/staff/monitor/alerts'), perms=('fuel.monitor',))
    assert {a['kind'] for a in body['data']['alerts']} == {sm.REFILL}
    _, body = _with(lambda h: h.get('/staff/monitor/alerts'), perms=('drivers.monitor',))
    assert {a['kind'] for a in body['data']['alerts']} == {sm.PERMIT_EXPIRING}


def test_a_platform_admin_gets_every_alert():
    _, body = _with(lambda h: h.get('/staff/monitor/alerts'), role='super_admin', perms=())
    assert {a['kind'] for a in body['data']['alerts']} == {sm.REFILL, sm.PERMIT_EXPIRING}


def test_a_bad_since_is_refused():
    status, _ = _with(lambda h: h.get('/staff/monitor/alerts?since=yesterday'))
    assert status == 400


def test_staff_without_the_permission_are_refused():
    for url in ('/staff/monitor/overview', '/staff/monitor/alerts',
                '/staff/monitor/clients/C1/drivers', '/staff/monitor/clients/C1/fuel/issues'):
        status, _ = _with(lambda h: h.get(url), perms=('users.view',))
        assert status == 403, url
    # fuel.monitor alone does not open the drivers.
    status, _ = _with(lambda h: h.get('/staff/monitor/clients/C1/drivers'),
                      perms=('fuel.monitor',))
    assert status == 403


def test_customers_cannot_use_the_staff_routes():
    for url in ('/staff/monitor/overview', '/staff/monitor/alerts',
                '/staff/monitor/clients/C1/drivers', '/staff/monitor/clients/C1/fuel/issues',
                '/staff/monitor/clients/C1/fuel/summary',
                '/staff/monitor/clients/C1/scorecards'):
        status, _ = _with(lambda h: h.get(url), role='client_admin', account_type='client')
        assert status == 403, url


def test_the_access_guard_keeps_staff_routes_from_customers():
    from endpoints import access_guard
    assert '/staff/monitor/overview'.startswith(access_guard.STAFF_ONLY_PREFIXES)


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
