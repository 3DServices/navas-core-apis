#!/usr/bin/env python3
"""
test_waswa_drivers_fuel.py -- what Waswa tells staff about clients' drivers
and fuel refills (waswa_drivers_fuel.py).

    * which clients have drivers, and the vehicle each driver is on now;
    * the details given to the model, and those kept out of it;
    * refills with their problems and review, and totals per client;
    * an unknown client id is said to be unknown, not "no drivers";
    * the overview leaves out the half a staff member may not see.

Run:  python tests/test_waswa_drivers_fuel.py      (or with pytest)
"""

import os
import sys
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from endpoints import waswa_drivers_fuel as wdf  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0)
BOTH = {wdf.DRIVERS, wdf.FUEL}

CLIENTS = [{'client_uid': 'C1', 'client_name': 'Mukwano'},
           {'client_uid': 'C2', 'client_name': 'Quiet Co'}]

DRIVERS = [
    {'driver_uid': 'D1', 'client_uid': 'C1', 'full_name': 'Okello James', 'phone': '+256700000001',
     'employee_number': 'E-7', 'permit_number': 'UG123', 'permit_classes': 'B,C',
     'permit_expiry': date(2028, 1, 1), 'status': 'active',
     'current_imei': '861234', 'assigned_at': datetime(2026, 2, 1, 9, 0),
     # never handed to the model
     'national_id': 'CM90012345ABCD', 'emergency_phone': '+256700000002'},
    {'driver_uid': 'D2', 'client_uid': 'C1', 'full_name': 'Akello Grace', 'phone': '+256700000003',
     'employee_number': None, 'permit_number': 'UG456', 'permit_classes': 'B',
     'permit_expiry': date(2026, 12, 20), 'status': 'active',
     'current_imei': None, 'assigned_at': None},
]

REFILLS = [
    {'issue_uid': 'F1', 'client_uid': 'C1', 'device_imei': '861234', 'driver_uid': 'D1',
     'driver_name': 'Okello James', 'issued_at': datetime(2026, 12, 2, 10, 0), 'litres': 40,
     'total_cost': 200000, 'full_tank': True, 'station_name': 'Shell Ntinda',
     'payment_method': 'cash', 'km_per_l': 8.5, 'flags': 'over_capacity,no_profile',
     'review_state': 'open', 'review_note': None},
    {'issue_uid': 'F2', 'client_uid': 'C1', 'device_imei': '861234', 'driver_uid': 'D1',
     'driver_name': 'Okello James', 'issued_at': datetime(2026, 12, 1, 10, 0), 'litres': 20,
     'total_cost': 100000, 'full_tank': False, 'station_name': 'Total Kira',
     'payment_method': 'fuel_card', 'km_per_l': None, 'flags': '',
     'review_state': 'confirmed_loss', 'review_note': 'Siphoned'},
]


class Cursor:
    def __init__(self, log):
        self.log = log
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        s = ' '.join(sql.split())
        self.log.append((s, list(params or ())))
        if s.startswith('SELECT client_uid, client_name FROM dll_client_accounts'):
            self.rows = [c for c in CLIENTS
                         if 'client_uid = %s' not in s or c['client_uid'] == params[-1]]
        elif 'AS created_at' in s:                       # the alerts' refill read
            self.rows = []
        elif s.startswith('SELECT d.driver_uid, d.client_uid, d.full_name, d.status'):
            self.rows = []                               # the alerts' permit read
        elif s.startswith('SELECT d.driver_uid, d.client_uid, d.full_name, d.phone'):
            rows = list(DRIVERS)
            if 'd.client_uid = %s' in s:
                rows = [r for r in rows if r['client_uid'] == params[0]]
            if 'a.device_imei IS NOT NULL' in s:
                rows = [r for r in rows if r['current_imei']]
            if 'a.device_imei IS NULL' in s:
                rows = [r for r in rows if not r['current_imei']]
            self.rows = rows
        elif 'FROM dll_fuel_issues f' in s and 'f.issued_at >= %s' in s:
            rows = list(REFILLS)
            if 'f.client_uid = %s' in s:
                rows = [r for r in rows if r['client_uid'] == params[2]]
            if 'f.review_state = %s' in s:
                rows = [r for r in rows if r['review_state'] == params[-1]]
            self.rows = rows
        elif s.startswith('SELECT d.client_uid, d.status, d.permit_expiry'):
            self.rows = [dict(r, assigned=bool(r['current_imei'])) for r in DRIVERS]
        elif s.startswith('SELECT client_uid, litres, total_cost'):
            self.rows = list(REFILLS)
        else:
            raise AssertionError('unexpected SQL: ' + s)

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class Conn:
    def __init__(self):
        self.log = []

    def cursor(self, **kw):
        return Cursor(self.log)


def _patched(fn):
    saved = (wdf._now, wdf._vehicle_names)
    wdf._now = lambda: NOW
    wdf._vehicle_names = lambda imeis: {i: 'UBA 123X' for i in imeis if i}
    try:
        return fn()
    finally:
        wdf._now, wdf._vehicle_names = saved


def test_which_clients_have_drivers_and_on_which_vehicle():
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH))
    assert out['found'] and out['total_drivers'] == 2
    assert out['clients'] == [{'client_uid': 'C1', 'client_name': 'Mukwano',
                               'drivers': 2, 'on_a_vehicle': 1}]
    okello = next(d for d in out['drivers'] if d['driver_name'] == 'Okello James')
    assert okello['vehicle_name'] == 'UBA 123X' and okello['vehicle_imei'] == '861234'
    assert okello['assigned_since'] == '2026-02-01T09:00:00'
    assert okello['phone'] == '+256700000001' and okello['permit_number'] == 'UG123'
    assert okello['permit_classes'] == ['B', 'C']
    grace = next(d for d in out['drivers'] if d['driver_name'] == 'Akello Grace')
    assert grace['vehicle_name'] is None
    assert grace['permit_state'] == 'expiring'


def test_details_the_answer_does_not_need_stay_out_of_the_model():
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH))
    for d in out['drivers']:
        for key in ('national_id', 'emergency_phone', 'emergency_name', 'ibutton_id', 'notes'):
            assert key not in d, key


def test_only_drivers_on_a_vehicle_or_without_one():
    on = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, assigned='yes'))
    assert [d['driver_name'] for d in on['drivers']] == ['Okello James']
    off = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, assigned='no'))
    assert [d['driver_name'] for d in off['drivers']] == ['Akello Grace']


def test_who_drives_a_vehicle_by_its_name():
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, query='uba 123'))
    assert [d['driver_name'] for d in out['drivers']] == ['Okello James']


def test_a_question_word_as_the_search_does_not_hide_every_driver():
    # Asked "which vehicle is assigned a driver", the model searched "driver".
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, query='driver'))
    assert out['found'] and out['total_drivers'] == 2
    assert 'Nothing matched "driver"' in out['search_ignored']
    refills = _patched(lambda: wdf.fuel_refills(Conn(), BOTH, query='fuel'))
    assert refills['total_refills'] == 2 and 'search_ignored' in refills
    # A search that does match still narrows, with no note.
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, query='akello'))
    assert [d['driver_name'] for d in out['drivers']] == ['Akello Grace']
    assert 'search_ignored' not in out


def test_a_customer_with_no_drivers_is_told_none_are_registered():
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, client_uid='C2'))
    assert out['reason'] == 'No drivers are registered for this account yet.'


def test_an_unknown_client_is_not_reported_as_having_no_drivers():
    out = _patched(lambda: wdf.driver_assignments(Conn(), BOTH, client_uid='NOPE'))
    assert out['found'] is False and 'No client with id NOPE' in out['reason']


def test_refills_with_their_problems_review_and_totals():
    out = _patched(lambda: wdf.fuel_refills(Conn(), BOTH))
    assert out['period'] == {'from': '2026-11-04', 'to': '2026-12-03'}
    assert out['total_refills'] == 2
    first = out['refills'][0]
    assert first['vehicle_name'] == 'UBA 123X' and first['driver_name'] == 'Okello James'
    assert first['problems_found'] == ['More litres than the tank holds.']   # notices left out
    assert out['per_client'] == [{'client_uid': 'C1', 'client_name': 'Mukwano', 'refills': 2,
                                  'litres': 60.0, 'cost_ugx': 300000, 'flagged': 1,
                                  'waiting_for_review': 1, 'confirmed_losses': 1}]


def test_only_flagged_refills_or_one_review_state():
    flagged = _patched(lambda: wdf.fuel_refills(Conn(), BOTH, review='flagged'))
    assert [r['station'] for r in flagged['refills']] == ['Shell Ntinda']
    losses = _patched(lambda: wdf.fuel_refills(Conn(), BOTH, review='confirmed_loss'))
    assert [r['review_note'] for r in losses['refills']] == ['Siphoned']


def test_a_period_by_dates():
    conn = Conn()
    out = _patched(lambda: wdf.fuel_refills(conn, BOTH, **{'from': '2026-12-01', 'to': '2026-12-02'}))
    assert out['period'] == {'from': '2026-12-01', 'to': '2026-12-02'}
    sql, params = next(l for l in conn.log if 'FROM dll_fuel_issues f' in l[0])
    assert params[:2] == [datetime(2026, 12, 1), datetime(2026, 12, 3)]


def test_the_overview_lists_clients_using_drivers_or_fuel():
    out = _patched(lambda: wdf.driver_fuel_overview(Conn(), BOTH))
    assert out['clients_registered'] == 2 and out['clients_with_drivers_or_refills'] == 1
    c1 = out['clients'][0]
    assert c1['drivers']['active'] == 2 and c1['drivers']['active_without_vehicle'] == 1
    assert c1['fuel']['refills'] == 2 and c1['fuel']['confirmed_losses'] == 1


def test_the_overview_leaves_out_what_the_staff_member_may_not_see():
    conn = Conn()
    out = _patched(lambda: wdf.driver_fuel_overview(conn, {wdf.FUEL}))
    assert 'drivers' not in out['clients'][0] and 'fuel' in out['clients'][0]
    assert 'drivers.monitor' in out['not_shown']
    assert not any('FROM dll_drivers' in s for s, _ in conn.log)     # not even read


def test_dispatch_passes_only_the_tools_own_arguments():
    seen = {}
    saved = wdf._DISPATCH['driver_assignments']
    wdf._DISPATCH['driver_assignments'] = (lambda conn, allowed, **kw: seen.update(kw) or {}, saved[1])
    try:
        wdf.dispatch('driver_assignments', {'client_uid': 'C1', 'scope': 'x', 'limit': 9}, Conn(), BOTH)
    finally:
        wdf._DISPATCH['driver_assignments'] = saved
    assert seen == {'client_uid': 'C1'}


def test_a_customers_call_reads_only_their_company_whatever_the_model_asked():
    seen = {}
    saved = wdf._DISPATCH['driver_assignments']
    wdf._DISPATCH['driver_assignments'] = (lambda conn, allowed, **kw: seen.update(kw) or {}, saved[1])
    try:
        wdf.dispatch('driver_assignments', {'client_uid': 'C2', 'query': 'x'}, Conn(), BOTH,
                     only_client='C1')
    finally:
        wdf._DISPATCH['driver_assignments'] = saved
    assert seen == {'client_uid': 'C1', 'query': 'x'}


def test_a_customers_overview_is_their_own_with_no_platform_figures():
    conn = Conn()
    out = _patched(lambda: wdf.dispatch('driver_fuel_overview', {}, conn, BOTH, only_client='C1'))
    assert out['found'] is True
    assert out['drivers']['total'] == 2 and out['fuel']['refills'] == 2
    for key in ('clients', 'clients_registered', 'clients_with_drivers_or_refills'):
        assert key not in out, key
    # Every query was limited to the client in SQL.
    for sql, params in conn.log:
        assert 'C1' in params, sql


def test_a_customers_alerts_are_read_for_their_company_only():
    conn = Conn()
    _patched(lambda: wdf.dispatch('driver_fuel_alerts', {}, conn, BOTH, only_client='C1'))
    reads = [(s, p) for s, p in conn.log if 'dll_fuel_issues' in s or 'dll_drivers d' in s]
    assert reads and all(p[-1] == 'C1' and 'client_uid = %s' in s for s, p in reads)


def test_a_customer_with_nothing_recorded_is_told_so():
    out = _patched(lambda: wdf._own_overview(
        [{'drivers': {'total': 0}, 'fuel': {'refills': 0}, 'attention': 0}], 30, NOW, NOW))
    assert out['found'] is True and 'No drivers are registered' in out['reason']


def test_every_tool_has_a_spec_and_a_permission():
    names = {s['function']['name'] for s in wdf.TOOL_SPECS}
    assert names == set(wdf._DISPATCH) == wdf.TOOLS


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
