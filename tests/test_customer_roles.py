#!/usr/bin/env python3
"""
test_customer_roles.py -- staff can give a customer's logins the OLIWA team
roles from the CMS, under the same rules as the console's Team page.

    * a customer login only gets Original login, Administrator, Operator or
      Viewer; a staff login never gets one of those;
    * a team role is only given in a client that exists;
    * no change leaves a company without an active administrator;
    * a staff role change shows in the customer's own Team audit;
    * staff see a client's team at GET /rbac/clients/<uid>/team.

The routes run in the real blueprints against an in-memory stand-in for the
three tables they touch, so nothing reaches a database.

Run:  python tests/test_customer_roles.py      (or with pytest)
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import customer_roles as cr  # noqa: E402
from endpoints import globals as gl  # noqa: E402


# ── An in-memory dll_access_relay / dll_client_accounts / dll_roles ─────────

class World:
    def __init__(self):
        self.clients = {'CLIENT-1': 'Mukwano Co Ltd', 'CLIENT-2': 'Empty Co'}
        self.roles = {'admin', 'super_admin', 'customer_tracker', 'Final Tester'}
        self.logins = {}
        self.inserted = []

    def add(self, uid, root, account_type, role, status='active'):
        self.logins[uid] = {'root': root, 'type': account_type, 'role': role,
                            'status': status, 'name': 'Name ' + uid, 'username': uid.lower()}


class Cursor:
    def __init__(self, world):
        self.w = world
        self.rows = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _set(self, rows):
        self.rows = list(rows)
        self.rowcount = len(self.rows)

    def execute(self, sql, params=()):
        w, s = self.w, ' '.join(sql.split())
        if s.startswith('SELECT client_name FROM dll_client_accounts'):
            name = w.clients.get(params[0])
            self._set([(name,)] if name else [])
        elif s.startswith('SELECT account_clearance FROM dll_access_relay WHERE account_root'):
            root, uid = params
            self._set([(l['role'],) for u, l in w.logins.items()
                       if l['root'] == root and u != uid and l['status'] == 'active'])
        elif s.startswith('SELECT role_name FROM dll_roles WHERE role_name'):
            self._set([(params[0],)] if params[0] in w.roles else [])
        elif s.startswith('SELECT role_name FROM dll_roles WHERE role_uid'):
            self._set([])
        elif s.startswith('SELECT account_type, account_root, account_clearance, access_status'):
            l = w.logins.get(params[0])
            self._set([(l['type'], l['root'], l['role'], l['status'], l['name'], l['username'])]
                      if l else [])
        elif s.startswith('UPDATE dll_access_relay SET account_clearance'):
            w.logins[params[1]]['role'] = params[0]
            self._set([])
        elif s.startswith('SELECT account_root FROM dll_access_relay WHERE log_username'):
            self._set([])
        elif s.startswith('INSERT INTO dll_access_relay'):
            w.inserted.append(params)
            self._set([])
        elif s.startswith('SELECT client_uid, client_name FROM dll_client_accounts'):
            self._set(sorted(w.clients.items(), key=lambda c: c[1]))
        elif s.startswith('SELECT account_root, account_clearance, access_status'):
            self._set([(l['root'], l['role'], l['status']) for l in w.logins.values()
                       if l['root'] in params[0] and l['status'] != 'deactivated'])
        elif s.startswith('SELECT account_uid, display_name, log_username, email'):
            self._set([(u, l['name'], l['username'], '', l['type'], l['role'], l['status'],
                        '2026-12-01', None)
                       for u, l in w.logins.items()
                       if l['root'] == params[0] and l['status'] != 'deactivated'])
        else:
            raise AssertionError('unexpected SQL: ' + s)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, world):
        self.w = world

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return Cursor(self.w)

    def close(self):
        pass


# ── Running the real routes ─────────────────────────────────────────────────

class Harness:
    def __init__(self, world, role='super_admin', account_type='inhouse'):
        from endpoints import rbac, users
        self.w, self.mods = world, (users, rbac)
        self.audit = []
        self.saved = [(gl, '_extract_account_uid', gl._extract_account_uid),
                      (gl, '_get_user_permissions', gl._get_user_permissions),
                      (users, 'log_audit_event', users.log_audit_event)]
        for m in self.mods:
            self.saved.append((m.psycopg2, 'connect', m.psycopg2.connect))
        gl._extract_account_uid = lambda: 'STAFF-1'
        gl._get_user_permissions = lambda uid: (role, account_type, 'ROOT-3D', ['users.view'])
        users.log_audit_event = lambda **kw: self.audit.append(kw)
        users.psycopg2.connect = lambda *a, **k: Conn(world)
        app = Flask(__name__)
        app.config['db_link'] = 'none'
        app.register_blueprint(users.users_bp)
        app.register_blueprint(rbac.rbac_bp)
        self.client = app.test_client()

    def close(self):
        for obj, name, value in reversed(self.saved):
            setattr(obj, name, value)

    def assign(self, uid, role):
        r = self.client.put(f'/users/{uid}/assign-role', json={'data': {'role_name': role}})
        return r.status_code, (r.get_json() or {}).get('message', '')

    def create(self, account_type, role, root):
        r = self.client.post('/users/create', json={'data': {
            'account_name': 'New Person', 'username': 'newperson', 'account_type': account_type,
            'assigned_role': role, 'email': 'new@example.test', 'password': 'secret-123',
            'root_account': root, 'author': 'STAFF-1'}})
        return r.status_code, (r.get_json() or {}).get('message', '')


def _with(world, fn, **kw):
    h = Harness(world, **kw)
    try:
        return fn(h)
    finally:
        h.close()


def _company():
    w = World()
    w.add('ADMIN-1', 'CLIENT-1', 'client', 'customer_tracker')
    w.add('OP-1', 'CLIENT-1', 'client', 'client_operator')
    w.add('STAFF-2', 'ROOT-3D', 'inhouse', 'admin')
    return w


# ── The rules ───────────────────────────────────────────────────────────────

def test_the_roles_offered_for_a_customer_login():
    assert cr.ASSIGNABLE_CUSTOMER_ROLES == (
        'customer_tracker', 'client_admin', 'client_operator', 'client_viewer')
    assert [r['label'] for r in cr.CUSTOMER_ROLE_CATALOGUE] == [
        'Original login', 'Administrator', 'Operator', 'Viewer']
    assert cr.role_label('client_operator') == 'Operator'
    assert cr.role_label('Final Tester') == 'Final Tester'


def test_a_team_role_login_is_always_a_customer():
    for role in ('client_admin', 'client_operator', 'client_viewer'):
        assert gl.is_customer_account(role, 'inhouse'), role


def test_staff_can_give_a_customer_login_a_team_role():
    w = _company()
    status, _ = _with(w, lambda h: h.assign('OP-1', 'client_viewer'))
    assert status == 200 and w.logins['OP-1']['role'] == 'client_viewer'


def test_a_customer_login_cannot_get_a_staff_role():
    w = _company()
    for role in ('super_admin', 'admin', 'Final Tester'):
        status, message = _with(w, lambda h: h.assign('OP-1', role))
        assert status == 400 and 'customer role' in message, (role, status, message)
    assert w.logins['OP-1']['role'] == 'client_operator'


def test_a_staff_login_cannot_get_a_customer_role():
    w = _company()
    for role in cr.ASSIGNABLE_CUSTOMER_ROLES:
        status, message = _with(w, lambda h: h.assign('STAFF-2', role))
        assert status == 400 and 'only for customer logins' in message, (role, status)
    assert w.logins['STAFF-2']['role'] == 'admin'


def test_a_staff_login_still_gets_staff_roles():
    w = _company()
    status, _ = _with(w, lambda h: h.assign('STAFF-2', 'super_admin'))
    assert status == 200 and w.logins['STAFF-2']['role'] == 'super_admin'


def test_a_login_of_a_client_that_does_not_exist_gets_no_team_role():
    w = _company()
    w.add('LOST-1', 'GONE-CLIENT', 'client', 'customer_tracker')
    status, _ = _with(w, lambda h: h.assign('LOST-1', 'client_viewer'))
    assert status == 404 and w.logins['LOST-1']['role'] == 'customer_tracker'


def test_the_last_administrator_cannot_be_demoted():
    w = _company()
    status, message = _with(w, lambda h: h.assign('ADMIN-1', 'client_operator'))
    assert status == 409 and 'last active administrator' in message
    assert w.logins['ADMIN-1']['role'] == 'customer_tracker'


def test_an_administrator_can_be_demoted_when_another_remains():
    w = _company()
    w.add('ADMIN-2', 'CLIENT-1', 'client', 'client_admin')
    status, _ = _with(w, lambda h: h.assign('ADMIN-1', 'client_operator'))
    assert status == 200 and w.logins['ADMIN-1']['role'] == 'client_operator'


def test_a_blocked_administrator_does_not_count():
    w = _company()
    w.add('ADMIN-2', 'CLIENT-1', 'client', 'client_admin', status='blocked')
    status, _ = _with(w, lambda h: h.assign('ADMIN-1', 'client_viewer'))
    assert status == 409


def test_a_company_already_without_an_administrator_is_not_blocked():
    w = World()
    w.add('V-1', 'CLIENT-2', 'client', 'Final Tester')
    status, _ = _with(w, lambda h: h.assign('V-1', 'client_admin'))
    assert status == 200 and w.logins['V-1']['role'] == 'client_admin'


def test_the_guard_covers_blocking_and_removing():
    w = _company()
    cur = Cursor(w)
    for change in ({'new_status': 'blocked'}, {'new_status': 'deactivated'},
                   {'new_role': 'client_viewer'}):
        try:
            cr.ensure_an_admin_remains(cur, 'CLIENT-1', 'ADMIN-1', 'customer_tracker', 'active', **change)
        except cr.RoleRefused as refused:
            assert refused.status == 409
        else:
            raise AssertionError('not refused: %r' % change)
    # Renaming or re-saving an administrator as an administrator is fine.
    cr.ensure_an_admin_remains(cur, 'CLIENT-1', 'ADMIN-1', 'customer_tracker', 'active',
                               new_role='client_admin')


def test_a_staff_role_change_shows_in_the_customers_team_audit():
    w = _company()
    h = Harness(w)
    try:
        h.assign('OP-1', 'client_viewer')
        event = h.audit[-1]
    finally:
        h.close()
    assert event['tenant_id'] == 'CLIENT-1'
    assert event['action'] == 'ASSIGN_ROLE'
    assert event['obj'] == ('3D Services staff changed Name OP-1 (op-1): '
                            'role from Operator to Viewer')
    assert event['meta']['previous_role'] == 'client_operator'
    from endpoints import team
    assert 'ASSIGN_ROLE' in team._KINDS['team']


def test_staff_create_a_customer_login_with_a_team_role():
    w = _company()
    status, _ = _with(w, lambda h: h.create('client', 'client_viewer', 'CLIENT-1'))
    assert status == 200 and w.inserted[-1][3] == 'client_viewer'


def test_a_new_customer_login_is_refused_a_staff_role_or_a_missing_client():
    w = _company()
    assert _with(w, lambda h: h.create('client', 'admin', 'CLIENT-1'))[0] == 400
    assert _with(w, lambda h: h.create('client', 'client_viewer', 'GONE-CLIENT'))[0] == 404
    assert _with(w, lambda h: h.create('inhouse', 'client_admin', 'ROOT-3D'))[0] == 400
    assert w.inserted == []


def test_staff_see_a_clients_team():
    w = _company()
    w.add('OLD-1', 'CLIENT-1', 'client', 'customer_tracker', status='deactivated')
    r = _with(w, lambda h: h.client.get('/rbac/clients/CLIENT-1/team'))
    data = r.get_json()['data']
    assert r.status_code == 200
    assert data['client_name'] == 'Mukwano Co Ltd' and data['active_admins'] == 1
    assert [(m['account_uid'], m['role_label'], m['manages_team']) for m in data['members']] == [
        ('ADMIN-1', 'Original login', True), ('OP-1', 'Operator', False)]
    assert [r['role'] for r in data['roles']] == list(cr.ASSIGNABLE_CUSTOMER_ROLES)
    assert _with(w, lambda h: h.client.get('/rbac/clients/NOPE/team')).status_code == 404


def test_staff_see_every_clients_team_at_a_glance():
    w = _company()
    w.add('OLD-1', 'CLIENT-1', 'client', 'customer_tracker', status='deactivated')
    w.add('T-1', 'CLIENT-2', 'client', 'Final Tester')
    w.add('A-2', 'CLIENT-2', 'client', 'client_admin', status='blocked')
    r = _with(w, lambda h: h.client.get('/rbac/clients/team-summary'))
    assert r.status_code == 200
    rows = {c['client_uid']: c for c in r.get_json()['data']}
    assert set(rows) == {'CLIENT-1', 'CLIENT-2'}
    assert rows['CLIENT-1'] == {'client_uid': 'CLIENT-1', 'client_name': 'Mukwano Co Ltd',
                                'logins': 2, 'active_admins': 1, 'older_roles': 0}
    assert rows['CLIENT-2'] == {'client_uid': 'CLIENT-2', 'client_name': 'Empty Co',
                                'logins': 2, 'active_admins': 0, 'older_roles': 1}


def test_customers_cannot_use_the_staff_routes():
    w = _company()
    for url in ('/rbac/clients/CLIENT-1/team', '/rbac/customer-roles',
                '/rbac/clients/team-summary'):
        r = _with(w, lambda h: h.client.get(url), role='client_admin', account_type='client')
        assert r.status_code == 403, url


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
