#!/usr/bin/env python3
"""
test_team_role_changes.py -- a customer team member can only make the
changes their team role allows, through the API as in the console.

Team roles (oliwa auth/customerAccess.ts, navas team.py):
  Viewer         looks only
  Operator       also geofences, alert rules, drivers, fuel, booking requests
  Administrator  also marketplace listings and answering booking requests

The console hid the buttons, but the routes only checked sign-in (or, for
VEBA, a permission every customer login holds), so a Viewer or Operator could
make those changes by calling the API directly. require_team_can_change now
refuses them; Administrators, a customer's original login and staff are
unchanged.

Every write route of the six modules is called in the real blueprints, as
each role. The database is made unreachable for the whole test, so a route
that wrongly let someone through could not write anything -- it fails with
its own error instead of the role refusal, and the test says which.

Run:  python tests/test_team_role_changes.py      (or with pytest)
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402
from flask import Flask, g  # noqa: E402

from endpoints import globals as gl  # noqa: E402

REFUSED = 'Ask your account administrator.'

# Write routes that are reads in disguise (POST for a body), or not team
# actions at all: never refused by team role.
NOT_TEAM_ACTIONS = ('/generate-data', '/events/getall', '/devices/events/list')

# The administrator-only routes: everything VEBA except asking for a booking
# and cancelling your own request.
ADMIN_ONLY_PREFIXES = ('/veba/listings', '/veba/assets')
ADMIN_ONLY_ACTIONS = ('/approve', '/reject', '/fulfill', '/archive', '/delete')

# The write routes of each module this check now guards.
PREFIXES = ('/drivers', '/geozones', '/fuel', '/events', '/devices/events', '/devices/X1234567/events', '/veba')


class NoDatabase(Exception):
    pass


def _no_db(*args, **kwargs):
    raise NoDatabase('the database must not be reached in this test')


def _app():
    from endpoints import db_pool
    from endpoints.devices import devices_bp
    from endpoints.driver_registry import driver_registry_bp
    from endpoints.drivers import driversbp
    from endpoints.fuel_registry import fuel_registry_bp
    from endpoints.geozones import geozones_bp
    from endpoints.marketplace import marketplace_bp
    app = Flask(__name__)
    app.config['db_link'] = 'none'
    for bp in (driver_registry_bp, driversbp, geozones_bp, fuel_registry_bp,
               devices_bp, marketplace_bp):
        app.register_blueprint(bp)
    return app, db_pool


def _as(role, account_type='client'):
    """Patch sign-in so every request is this role. Returns an undo."""
    saved = (gl._extract_account_uid, gl._get_user_permissions)
    gl._extract_account_uid = lambda: 'LOGIN-1'
    gl._get_user_permissions = lambda uid: (role, account_type, 'CLIENT-A', [])

    def undo():
        gl._extract_account_uid, gl._get_user_permissions = saved
    return undo


def _write_routes(app):
    out = []
    for rule in app.url_map.iter_rules():
        methods = rule.methods & {'POST', 'PUT', 'DELETE'}
        if not methods:
            continue
        url = rule.rule
        for arg in rule.arguments:
            url = url.replace('<string:%s>' % arg, 'X1234567').replace('<%s>' % arg, 'X1234567')
        if not url.startswith(PREFIXES) or any(x in url for x in NOT_TEAM_ACTIONS):
            continue
        for method in sorted(methods):
            out.append((method, url))
    return out


def _admin_only(url):
    if url.startswith(ADMIN_ONLY_PREFIXES):
        return True
    return url.startswith('/veba/booking-requests/') and url.endswith(ADMIN_ONLY_ACTIONS)


def _call(app, db_pool, method, url):
    saved = (psycopg2.connect, db_pool.connect)
    psycopg2.connect = _no_db
    db_pool.connect = _no_db
    try:
        resp = app.test_client().open(url, method=method, json={'data': {}})
        return resp.status_code, (resp.get_json(silent=True) or {}).get('message', '')
    except NoDatabase:
        return 'reached the database', ''
    finally:
        psycopg2.connect, db_pool.connect = saved


def _refused(result):
    status, message = result
    return status == 403 and REFUSED in message


def _results(role, account_type='client'):
    app, db_pool = _app()
    routes = _write_routes(app)
    undo = _as(role, account_type)
    try:
        return {(m, u): _call(app, db_pool, m, u) for m, u in routes}
    finally:
        undo()


def test_the_routes_checked_are_all_there():
    app, _ = _app()
    routes = _write_routes(app)
    # 21 driver/geofence + 5 fuel + 5 alert rule + 14 VEBA
    assert len(routes) == 45, '\n'.join('%s %s' % r for r in routes)


def test_a_viewer_can_change_nothing():
    results = _results('client_viewer')
    let_through = {k: v for k, v in results.items() if not _refused(v)}
    assert not let_through, 'not refused for a Viewer: %r' % let_through


def test_an_operator_is_refused_only_administrator_changes():
    results = _results('client_operator')
    wrong = {k: v for k, v in results.items() if _refused(v) != _admin_only(k[1])}
    assert not wrong, 'wrong for an Operator: %r' % wrong
    assert sum(1 for k in results if _admin_only(k[1])) == 12


def test_administrators_original_logins_and_staff_are_never_refused():
    for role, account_type in (('client_admin', 'client'), ('customer', 'customer'),
                               ('customer_tracker', 'client'), ('super_admin', 'inhouse')):
        refused = {k: v for k, v in _results(role, account_type).items() if _refused(v)}
        assert not refused, (role, refused)


def test_the_message_says_who_may():
    app, db_pool = _app()
    undo = _as('client_viewer')
    try:
        _, geofence = _call(app, db_pool, 'POST', '/geozones/groups/create')
    finally:
        undo()
    undo = _as('client_operator')
    try:
        _, listing = _call(app, db_pool, 'POST', '/veba/listings/create')
    finally:
        undo()
    assert geofence == ('Only an operator or administrator can change geofences. '
                        'Ask your account administrator.')
    assert listing == ('Only an account administrator can change marketplace listings. '
                       'Ask your account administrator.')


def test_the_user_access_guard_already_found_is_used():
    app = Flask(__name__)
    ran = []

    @gl.require_team_can_change('drivers')
    def view():
        ran.append(True)
        return 'ok'

    saved = gl._get_user_permissions
    gl._get_user_permissions = lambda uid: (_ for _ in ()).throw(AssertionError('looked up twice'))
    try:
        with app.test_request_context('/'):
            g.current_user = {'account_uid': 'LOGIN-1', 'role': 'client_viewer',
                              'account_type': 'client'}
            status = view()[1]
    finally:
        gl._get_user_permissions = saved
    assert status == 403 and ran == []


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
