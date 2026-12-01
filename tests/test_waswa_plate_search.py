#!/usr/bin/env python3
"""
test_waswa_plate_search.py -- staff with access to every client can find a
vehicle by plate, name or IMEI without naming its client; nobody else can.

"Is UBF 364U online?" from staff used to search only 3D Services' own account
and find nothing. Now, for staff holding waswa.fleet_all_clients and naming no
client, unit_find searches every client's units (each match with its client),
and a unit's IMEI resolves to whichever client it belongs to. Every such read
is audited. Customers and other staff are untouched. No database, no Cassandra.

Run:  python tests/test_waswa_plate_search.py      (or with pytest)
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import resources  # noqa: E402
from endpoints import waswa_answers as wa  # noqa: E402
from endpoints import waswa_data_api as api  # noqa: E402
from endpoints import waswa_fleet as wf  # noqa: E402

UNITS = [
    {'imei': '862846042593213', 'name': 'UBF 364U(Kitala Gerenge)', 'make': '', 'model': '',
     'vin': '', 'billing_status': 'active', 'client': 'CLIENT-A'},
    {'imei': '867556044728460', 'name': 'UAJ 712X(Kabale)', 'make': '', 'model': '',
     'vin': '', 'billing_status': 'active', 'client': 'CLIENT-B'},
    {'imei': '111111111111111', 'name': 'HQ car', 'make': '', 'model': '',
     'vin': '', 'billing_status': 'active', 'client': 'ENGINE'},
]
NAMES = {'CLIENT-A': 'TEST ACCOUNT', 'CLIENT-B': 'Timothy Mwandha'}


class Patch:
    def __init__(self):
        self.undo = []

    def __call__(self, obj, name, value):
        self.undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, value in reversed(self.undo):
            setattr(obj, name, value)


def _fleet():
    calls = {'all': 0, 'own': []}
    patch = Patch()

    def all_units():
        calls['all'] += 1
        return [dict(u) for u in UNITS]

    def units_of(client):
        calls['own'].append(client)
        return [{k: v for k, v in u.items() if k != 'client'}
                for u in UNITS if u['client'] == client]
    patch(wf, '_all_units', all_units)
    patch(wf, '_units_of', units_of)
    patch(wf, '_client_names', lambda uids: {u: NAMES[u] for u in uids if u in NAMES})
    return patch, calls


STAFF = wf.build_scope('STAFF-1', 'ENGINE', is_staff=True)
CUSTOMER = wf.build_scope('USER-A', 'CLIENT-A', is_staff=False)


def test_staff_find_a_plate_on_any_client_with_its_client():
    patch, calls = _fleet()
    try:
        out = wf.unit_find(query='UBF 364U', scope=STAFF)
    finally:
        patch.restore()
    assert out['found'] and out['searched_all_clients'] and calls['all'] == 1
    unit = out['units'][0]
    assert unit['client_uid'] == 'CLIENT-A' and unit['client_name'] == 'TEST ACCOUNT'


def test_a_customer_never_searches_other_clients():
    patch, calls = _fleet()
    try:
        out = wf.unit_find(query='UAJ 712X', scope=CUSTOMER)
    finally:
        patch.restore()
    assert calls['all'] == 0 and calls['own'] == ['CLIENT-A']
    assert out['found'] is False and 'searched_all_clients' not in out


def test_staff_naming_a_client_or_listing_reads_one_account():
    patch, calls = _fleet()
    try:
        named = wf.unit_find(query='UAJ', client_uid='CLIENT-B', scope=STAFF)
        listing = wf.unit_find(scope=STAFF)
    finally:
        patch.restore()
    assert calls['all'] == 0 and calls['own'] == ['CLIENT-B', 'ENGINE']
    assert named['found'] and 'searched_all_clients' not in named
    assert listing['match'] == 'all' and listing['count'] == 1


def test_an_imei_resolves_to_its_client_for_staff_only():
    patch, calls = _fleet()
    try:
        staff_unit = wf._owned('867556044728460', STAFF)
        customer_unit = wf._owned('867556044728460', CUSTOMER)
        own = wf._owned('862846042593213', CUSTOMER)
    finally:
        patch.restore()
    assert staff_unit['client'] == 'CLIENT-B'
    assert customer_unit is None
    assert own['client'] == 'CLIENT-A'


# ── the data API: audit, notes ─────────────────────────────────────────────

class _Cur:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Conn:
    def cursor(self):
        return _Cur()

    def close(self):
        pass


ALL_STAFF = {'is_internal': True, 'is_admin': True,
             '_granted': {wa.PERM_STAFF, wa.PERM_REVIEW, wa.PERM_APPROVE,
                          wa.PERM_ALL_CLIENTS}}


def _run(who, tool, arguments, result):
    audits = []
    patch = Patch()
    patch(api.waswa_data_auth, 'verify', lambda token: 'U-1')
    patch(wa, 'caller', lambda uid: who)
    patch(api, '_conn', lambda: _Conn())
    patch(api, '_account', lambda cur, uid: ('ENGINE',))
    patch(resources, 'policy_for_account', lambda uid: 'OPEN')
    patch(wf, '_DISPATCH', {tool: lambda scope=None, **a: result})
    patch(api, 'log_audit_event', lambda **kw: audits.append(kw))
    app = Flask(__name__)
    app.register_blueprint(api.waswa_data_bp)
    try:
        out = app.test_client().post(
            '/waswa/data/tools/' + tool, headers={'Authorization': 'Bearer t'},
            json={'arguments': arguments}).get_json()['data']['result']
    finally:
        patch.restore()
    return out, audits


def test_a_search_across_clients_is_audited_and_not_called_3d_own():
    result = {'found': True, 'searched_all_clients': True,
              'units': [{'imei': '1', 'client_uid': 'CLIENT-A'}]}
    out, audits = _run(ALL_STAFF, 'unit_find', {'query': 'UBF 364U'}, result)
    assert [a['action'] for a in audits] == ['WASWA_CLIENT_SEARCH']
    assert audits[0]['meta']['clients'] == ['CLIENT-A']
    assert 'account_note' not in out


def test_a_unit_resolved_in_another_clients_fleet_is_audited():
    out, audits = _run(ALL_STAFF, 'unit_status', {'imei': '1'},
                       {'found': True, 'client_uid': 'CLIENT-B'})
    assert [a['action'] for a in audits] == ['WASWA_CLIENT_READ']
    assert audits[0]['tenant_id'] == 'CLIENT-B'
    assert 'account_note' not in out


def test_staff_reading_3d_own_account_still_gets_the_note_and_no_audit():
    out, audits = _run(ALL_STAFF, 'unit_find', {},
                       {'found': True, 'match': 'all', 'units': []})
    assert audits == [] and 'OWN internal' in out['account_note']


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
