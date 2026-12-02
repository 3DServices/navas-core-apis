#!/usr/bin/env python3
"""
test_waswa_access.py -- who Waswa treats as 3D Services staff, and what each
side may reach. No database, no network, no model: the lookups are stubbed.

  1. caller(): staff vs customer comes from the platform's own rule
     (globals.is_internal_account), never from a role NAME alone; an account
     type nobody listed is not staff; customers never hold waswa.*.
  2. The data API: only waswa.fleet_all_clients reads another client's fleet,
     every such read is audited, an inactive account reads nothing, and a
     model-sent client_uid / non-object arguments are not trusted.
  3. geofences_list applies the team-member resource policy, as the app does.
  4. "New chat" really opens a new conversation.
  5. /assistant/chat: only an internal reviewer may pick the agent version,
     the screen label comes from the account not the surface, and a tool call
     with malformed arguments does not crash the turn.

Run:  python tests/test_waswa_access.py      (or with pytest)
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import assistant, resources  # noqa: E402
from endpoints import waswa_answers as wa  # noqa: E402
from endpoints import waswa_data_api as api  # noqa: E402
from endpoints import waswa_fleet as wf  # noqa: E402
from endpoints import waswa_platform as wp  # noqa: E402

ALL = {wa.PERM_STAFF, wa.PERM_REVIEW, wa.PERM_APPROVE, wa.PERM_ALL_CLIENTS}


class Patch:
    """setattr that undoes itself."""

    def __init__(self):
        self.undo = []

    def __call__(self, obj, name, value):
        self.undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self):
        for obj, name, value in reversed(self.undo):
            setattr(obj, name, value)


def _caller(role, account_type, permissions=()):
    patch = Patch()
    patch(wa, '_get_user_permissions',
          lambda uid: (role, account_type, 'ROOT', list(permissions)))
    try:
        return wa.caller('U-1')
    finally:
        patch.restore()


# ── 1. caller() ────────────────────────────────────────────────────────────

def test_a_customer_org_admin_never_holds_waswa_permissions():
    for account_type in ('client', 'Customer', 'customer_tracker'):
        who = _caller('admin', account_type, ALL)
        assert who['is_internal'] is False, account_type
        assert who['is_admin'] is False, account_type
        assert who['permissions'] == [], account_type
        assert wa.audience_for(who) == 'everyone'


def test_a_customer_role_on_a_staff_type_is_still_a_customer():
    who = _caller('customer_tracker', 'Inhouse', ALL)
    assert who['is_internal'] is False
    assert who['permissions'] == []


def test_an_unlisted_account_type_is_not_staff():
    # The old rule made any 'admin' staff unless the type was on a deny-list.
    for account_type in ('reseller', 'corporate', '', None):
        who = _caller('admin', account_type, ALL)
        assert who['is_internal'] is False, account_type
        assert who['is_admin'] is False, account_type
        assert who['permissions'] == [], account_type


def test_internal_staff_hold_what_their_role_grants():
    who = _caller('Super-Admin', 'Inhouse', ALL)
    assert who['is_internal'] and who['is_admin']
    assert set(who['permissions']) == ALL

    # Without migration 063's grants an internal admin holds nothing: the
    # role NAME no longer grants Waswa permissions by itself.
    who = _caller('admin', 'Admin', [])
    assert who['is_internal'] and who['is_admin']
    assert who['permissions'] == []
    assert wa.audience_for(who) == 'everyone'

    who = _caller('Transport analyst', 'inhouse', [wa.PERM_STAFF])
    assert who['is_internal'] and not who['is_admin']
    assert who['permissions'] == [wa.PERM_STAFF]
    assert not wa.can(who, wa.PERM_ALL_CLIENTS)


def test_platform_admins_hold_everything():
    for role, account_type in (('super_admin', 'Inhouse'),
                               ('super_admin', 'system_account'),
                               ('anything', 'system_account')):
        who = _caller(role, account_type, [])
        assert who['is_internal'] and who['is_admin'], (role, account_type)
        assert set(who['permissions']) == ALL, (role, account_type)


def test_an_inactive_account_is_nobody():
    patch = Patch()
    patch(wa, '_get_user_permissions', lambda uid: (None, None, None, []))
    try:
        assert wa.caller('U-1') is None
        assert wa.audience_for(None) == 'everyone'
    finally:
        patch.restore()


# ── 2. the data API ────────────────────────────────────────────────────────

class _Cursor:
    rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql = sql

    def fetchone(self):
        return None


class _Conn:
    def cursor(self):
        return _Cursor()

    def close(self):
        pass


def _data_api(who, policy='OPEN'):
    """A Flask app with only the data blueprint, every lookup stubbed.
    Returns (client, patch, calls) -- calls records tool runs and audits."""
    calls = {'tool': [], 'audit': [], 'sql': []}
    patch = Patch()
    patch(api.waswa_data_auth, 'verify', lambda token: 'U-1' if token else None)
    patch(wa, 'caller', lambda uid: who)
    patch(api, '_conn', lambda: _Conn())
    patch(api, '_account', lambda cur, uid: ('OWN-CLIENT',))
    patch(resources, 'policy_for_account',
          lambda uid: None if policy is None else policy)

    def tool(scope=None, **arguments):
        calls['tool'].append({'arguments': arguments, 'scope': scope})
        return {'found': True}
    patch(wf, '_DISPATCH', {'unit_status': tool})
    patch(api, 'log_audit_event', lambda **kw: calls['audit'].append(kw))

    app = Flask(__name__)
    app.register_blueprint(api.waswa_data_bp)
    return app.test_client(), patch, calls


def _run(client, arguments):
    return client.post('/waswa/data/tools/unit_status',
                       headers={'Authorization': 'Bearer t'},
                       json={'arguments': arguments})


def test_staff_knowledge_alone_does_not_open_other_clients():
    who = {'is_internal': True, 'is_admin': False,
           '_granted': {wa.PERM_STAFF, wa.PERM_REVIEW, wa.PERM_APPROVE}}
    client, patch, calls = _data_api(who)
    try:
        assert _run(client, {'client_uid': 'OTHER'}).status_code == 200
        run = calls['tool'][0]
        assert run['scope']['is_staff'] is False
        assert 'client_uid' not in run['arguments']
        assert calls['audit'] == []
    finally:
        patch.restore()


def test_fleet_all_clients_reads_another_client_and_is_audited():
    who = {'is_internal': True, 'is_admin': True, '_granted': set(ALL)}
    client, patch, calls = _data_api(who)
    try:
        _run(client, {'client_uid': 'OTHER'})
        run = calls['tool'][0]
        assert run['scope']['is_staff'] is True
        assert run['arguments']['client_uid'] == 'OTHER'
        assert len(calls['audit']) == 1
        assert calls['audit'][0]['tenant_id'] == 'OTHER'
        assert calls['audit'][0]['action'] == 'WASWA_CLIENT_READ'

        # Their own account's fleet is not a cross-client read.
        _run(client, {'client_uid': 'OWN-CLIENT'})
        _run(client, {})
        assert len(calls['audit']) == 1
    finally:
        patch.restore()


def test_a_customer_cannot_name_another_client():
    who = {'is_internal': False, 'is_admin': False, '_granted': set()}
    client, patch, calls = _data_api(who)
    try:
        _run(client, {'client_uid': 'OTHER', 'scope': {'is_staff': True}})
        run = calls['tool'][0]
        assert run['scope']['is_staff'] is False
        assert run['scope']['client_uid'] == 'OWN-CLIENT'
        assert run['arguments'] == {}
    finally:
        patch.restore()


def test_each_fleet_result_says_whose_account_it_is():
    # A customer naming another client: told it was ignored.
    customer = {'is_internal': False, 'is_admin': False, '_granted': set()}
    client, patch, calls = _data_api(customer)
    try:
        out = _run(client, {'client_uid': 'OTHER'}).get_json()['data']['result']
        assert 'IGNORED' in out['account_note'] and 'OTHER' in out['account_note']
        out = _run(client, {}).get_json()['data']['result']
        assert 'account_note' not in out, 'their own account needs no note'
    finally:
        patch.restore()
    # Staff naming no client: told it is 3D Services' own account.
    staff = {'is_internal': True, 'is_admin': True, '_granted': set(ALL)}
    client, patch, calls = _data_api(staff)
    try:
        out = _run(client, {}).get_json()['data']['result']
        assert "OWN internal" in out['account_note']
        out = _run(client, {'client_uid': 'OTHER'}).get_json()['data']['result']
        assert 'account_note' not in out
    finally:
        patch.restore()


def test_an_account_id_put_in_a_search_gets_the_same_note():
    customer = {'is_internal': False, 'is_admin': False, '_granted': set()}
    client, patch, calls = _data_api(customer)
    try:
        out = _run(client, {'query': 'MTUzMDc1MDE2NDA0NTUyNjUy'}).get_json()['data']['result']
        assert 'IGNORED' in out['account_note']
        out = _run(client, {'query': 'UBF 364U'}).get_json()['data']['result']
        assert 'account_note' not in out, 'a plate is not an account id'
    finally:
        patch.restore()


def test_an_inactive_account_reads_no_fleet():
    client, patch, calls = _data_api(None, policy=None)
    try:
        assert _run(client, {}).status_code == 403
        assert calls['tool'] == []
    finally:
        patch.restore()


def test_non_object_arguments_are_not_run_as_given():
    who = {'is_internal': False, 'is_admin': False, '_granted': set()}
    client, patch, calls = _data_api(who)
    try:
        assert _run(client, ['client_uid', 'OTHER']).status_code == 200
        assert calls['tool'][0]['arguments'] == {}
    finally:
        patch.restore()


def test_the_team_policy_reaches_the_tools():
    marker = resources.ResourcePolicy(True, 'OWN-CLIENT')
    who = {'is_internal': False, 'is_admin': False, '_granted': set()}
    client, patch, calls = _data_api(who, policy=marker)
    try:
        _run(client, {})
        assert calls['tool'][0]['scope']['resources'] is marker
    finally:
        patch.restore()


# ── 3. geofences_list and the team-member policy ───────────────────────────

class _ZoneCursor(_Cursor):
    description = [('geozone_uid',), ('geozone_name',), ('geozone_owner',)]

    def fetchall(self):
        return [('Z-OPEN', 'Depot', 'OWN-CLIENT'),
                ('Z-HIDDEN', 'Bank vault', 'OWN-CLIENT'),
                ('Z-VIEW', 'Yard', 'OWN-CLIENT')]


class _ZoneConn(_Conn):
    autocommit = False

    def cursor(self):
        return _ZoneCursor()


def _zone_names(scope):
    patch = Patch()
    patch(wf, '_pg', lambda: _ZoneConn())
    patch(wf, '_units_of', lambda client: [])
    try:
        out = wf.geofences_list(scope=scope)
    finally:
        patch.restore()
    return sorted(z['name'] for z in out['geofences'])


def test_a_team_member_sees_only_the_geofences_the_app_shows():
    placed = {('geozone', 'Z-HIDDEN'): ('R-1', 'Secure sites'),
              ('geozone', 'Z-VIEW'): ('R-2', 'Yards')}
    member = resources.ResourcePolicy(True, 'OWN-CLIENT', placed,
                                      grants={'R-2': 'view'})
    scope = wf.build_scope('U-1', 'OWN-CLIENT', resources=member)
    assert _zone_names(scope) == ['Depot', 'Yard']

    admin = resources.ResourcePolicy(False, 'OWN-CLIENT', placed)
    scope = wf.build_scope('U-1', 'OWN-CLIENT', resources=admin)
    assert _zone_names(scope) == ['Bank vault', 'Depot', 'Yard']

    # No policy (an older caller): unchanged behaviour.
    assert len(_zone_names(wf.build_scope('U-1', 'OWN-CLIENT'))) == 3


def test_a_failed_tool_does_not_hand_its_error_text_to_the_model():
    def broken(**kwargs):
        raise RuntimeError('could not connect to host 10.0.0.5 password=x')
    patch = Patch()
    patch(wf, '_DISPATCH', {'unit_find': broken})
    try:
        out = wf.dispatch('unit_find', {}, scope=wf.build_scope('U', 'C'))
    finally:
        patch.restore()
    assert 'error' in out and not out.get('unavailable')
    assert '10.0.0.5' not in json.dumps(out)


# ── 4. "New chat" ──────────────────────────────────────────────────────────

class _ResumeCursor(_Cursor):
    """Has a recent open conversation to resume; records what was run."""

    def __init__(self, log):
        self.log = log
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.log.append(sql)
        self.rowcount = 1 if 'SELECT conversation_uid' in sql else 0

    def fetchone(self):
        return ('RECENT',)


def _open(body):
    log = []
    patch = Patch()
    patch(api.waswa_data_auth, 'verify', lambda token: 'U-1')
    patch(api, '_conn', lambda: type('C', (_Conn,), {
        'cursor': lambda self: _ResumeCursor(log)})())
    patch(api, '_account', lambda cur, uid: ('OWN-CLIENT',))
    app = Flask(__name__)
    app.register_blueprint(api.waswa_data_bp)
    try:
        resp = app.test_client().post('/waswa/data/conversations',
                                      headers={'Authorization': 'Bearer t'},
                                      json=body)
    finally:
        patch.restore()
    return resp.get_json()['data'], log


def test_new_chat_opens_a_new_conversation():
    data, _ = _open({'surface': 'cms'})
    assert data == {'conversation_uid': 'RECENT', 'resumed': True}

    data, log = _open({'surface': 'cms', 'new_conversation': True})
    assert data['resumed'] is False and data['conversation_uid'] != 'RECENT'
    assert not any('SELECT conversation_uid' in sql for sql in log)


# ── 5. /assistant/chat ─────────────────────────────────────────────────────

class _Store:
    def __init__(self, caller):
        self._caller = caller
        self.opened = []
        self.tools = []

    def caller(self):
        return self._caller

    def context(self, surface):
        return {'rendered': 'Account: test.', 'scope': {}, 'unknown': [],
                'zero_state_note': None}

    def prompt(self):
        return 'You are Waswa.', 'test'

    def open_conversation(self, surface, requested_uid=None, fresh=False):
        self.opened.append(fresh)
        return 'CONV'

    def history(self, conversation_uid, limit):
        return []

    def record_turn(self, *args, **kwargs):
        return 'MSG'

    def tool(self, name, arguments):
        self.tools.append((name, arguments))
        return {'owner': 'products', 'result': {'found': False}}

    def match_answers(self, *args, **kwargs):
        return {'matches': []}

    def __getattr__(self, name):
        return lambda *args, **kwargs: {}


def _chat(caller, body, model_turns=None):
    store = _Store(caller)
    seen = []
    turns = list(model_turns or [{'content': 'Hello.'}])

    def model(messages, allow_tools=True, force_tools=False, deadline=None, tools=None):
        seen.append([m.get('content') for m in messages if m.get('role') == 'system'])
        message = turns.pop(0) if turns else {'content': 'Done.'}
        return {'status': 'ok', 'message': message, 'finish_reason': 'stop'}

    patch = Patch()
    patch(assistant, '_extract_account_uid', lambda: 'U-1')
    patch(assistant, 'DataClient', lambda token: store)
    patch(assistant.waswa_data_auth, 'mint', lambda uid: 'token')
    patch(assistant, '_call_model', model)
    patch(assistant, '_needs_lookup', lambda message: False)
    patch(assistant, '_prefetch_fleet', lambda message, data: ([], []))
    app = Flask(__name__)
    app.register_blueprint(assistant.assistant_bp)
    old = os.environ.pop('WASWA_AGENT_VERSION', None)
    try:
        resp = app.test_client().post('/assistant/chat', json={'data': body})
    finally:
        patch.restore()
        if old is not None:
            os.environ['WASWA_AGENT_VERSION'] = old
    return resp, store, seen


CUSTOMER = {'audience': 'everyone', 'is_internal': False, 'can_review': False}
REVIEWER = {'audience': 'staff', 'is_internal': True, 'can_review': True}


def test_only_an_internal_reviewer_picks_the_agent_version():
    resp, _, _ = _chat(CUSTOMER, {'message': 'hi', 'agent_version': 'v2'})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['data']['agent_version'] == 'v1'

    resp, _, _ = _chat(REVIEWER, {'message': 'hi', 'agent_version': 'v2',
                                  'surface': 'cms'})
    assert resp.get_json()['data']['agent_version'] == 'v2'

    resp, _, _ = _chat(REVIEWER, {'message': 'hi', 'agent_version': 'v9'})
    assert resp.get_json()['data']['agent_version'] == 'v1'


def test_the_screen_label_comes_from_the_account_not_the_surface():
    _, _, seen = _chat(CUSTOMER, {'message': 'hi', 'surface': 'cms',
                                  'module': 'Billing'})
    system = ' '.join(c for c in seen[0] if c)
    assert 'The customer is asking from the CMS' in system
    assert 'staff member' not in system


def test_the_web_console_is_not_given_app_steps_as_its_own():
    _, _, seen = _chat(CUSTOMER, {'message': 'How do I create a geofence here?',
                                  'surface': 'oliwa_console'})
    system = ' '.join(c for c in seen[0] if c)
    assert 'OLIWA web console' in system and 'web console guide' in system
    for surface in ('mobile', 'cms'):
        _, _, seen = _chat(CUSTOMER, {'message': 'hi', 'surface': surface})
        assert 'OLIWA web console' not in ' '.join(c for c in seen[0] if c)


def _guide_call(app=None):
    arguments = {'query': 'create a geofence'}
    if app:
        arguments['app'] = app
    return {'content': None, 'tool_calls': [
        {'id': 'g1', 'type': 'function',
         'function': {'name': 'app_guide_search', 'arguments': json.dumps(arguments)}}]}


def test_the_guide_searched_is_the_one_for_the_app_asked_from():
    for surface, want in (('oliwa_console', 'oliwa-web'), ('mobile', 'oliwa-mobile'),
                          ('cms', 'oliwa-mobile'), (None, 'oliwa-mobile')):
        body = {'message': 'How do I create a geofence?'}
        if surface:
            body['surface'] = surface
        _, store, _ = _chat(CUSTOMER, body, model_turns=[_guide_call(), {'content': 'Steps.'}])
        assert store.tools == [('app_guide_search', {'query': 'create a geofence',
                                                     'app': want})], (surface, store.tools)


def test_the_guide_search_reads_only_the_named_apps_articles():
    from endpoints import waswa_knowledge as wk

    class _NoCur:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _C:
        autocommit = False

        def cursor(self):
            return _NoCur()

        def close(self):
            pass
    asked = []
    patch = Patch()
    patch(wk, '_connect', lambda: _C())
    patch(wk, '_article_search', lambda cur, q, app, limit, audience: asked.append(app) or [])
    try:
        web = wk.app_guide_search('create a geofence', app='oliwa-web')
        odd = wk.app_guide_search('create a geofence', app='../cms')
        default = wk.app_guide_search('create a geofence')
    finally:
        patch.restore()
    assert asked == ['oliwa-web', 'oliwa-mobile', 'oliwa-mobile']
    assert 'OLIWA web console guide does not cover' in web['reason']
    assert odd['guide'] == default['guide'] == 'OLIWA mobile app'


def test_the_model_cannot_pick_another_apps_guide():
    _, store, _ = _chat(CUSTOMER, {'message': 'How do I create a geofence?',
                                   'surface': 'oliwa_console'},
                        model_turns=[_guide_call('oliwa-mobile'), {'content': 'Steps.'}])
    assert store.tools[0][1]['app'] == 'oliwa-web'


def test_customers_are_told_waswa_cannot_see_their_screen():
    _, _, seen = _chat(CUSTOMER, {'message': 'Your panel says mint 5,000 tokens',
                                  'surface': 'oliwa_console'})
    assert any(c and "cannot see the person's screen" in c for c in seen[0])
    _, _, seen = _chat(REVIEWER, {'message': 'hi', 'surface': 'cms'})
    assert not any(c and "cannot see the person's screen" in c for c in seen[0])


def test_new_conversation_reaches_the_data_api():
    _, store, _ = _chat(CUSTOMER, {'message': 'hi', 'new_conversation': True})
    assert store.opened == [True]
    _, store, _ = _chat(CUSTOMER, {'message': 'hi'})
    assert store.opened == [False]


def test_malformed_tool_arguments_do_not_crash_the_turn():
    bad = {'content': None, 'tool_calls': [
        {'id': 'c1', 'type': 'function',
         'function': {'name': 'product_search', 'arguments': '["oops"]'}},
        {'id': 'c2', 'type': 'function',
         'function': {'name': 'product_search', 'arguments': '{"query": "fu'}},
    ]}
    resp, store, _ = _chat(CUSTOMER, {'message': 'what trackers do you sell?'},
                           model_turns=[bad, {'content': 'We sell trackers.'}])
    assert resp.status_code == 200, resp.get_json()
    assert store.tools == [], 'a malformed call must not be run'


def test_a_client_id_in_a_staff_question_is_recognised():
    named = assistant._named_client
    assert named('fleet size for MTUzMDc1MDE2NDA0NTUyNjUy?') == 'MTUzMDc1MDE2NDA0NTUyNjUy'
    assert named('client 1a1db65e-1234-4abc-9def-0123456789ab please') == \
        '1a1db65e-1234-4abc-9def-0123456789ab'
    # Plates, IMEIs and words are not client ids; two ids are ambiguous.
    assert named('Where is UBF 364U, IMEI 862846042593213?') is None
    assert named('compare MTUzMDc1MDE2NDA0NTUyNjUy and NzQwNTk0NzI2NzA5NTM5NjQz') is None
    assert named('how many vehicles do we have') is None


ALL_CLIENTS_STAFF = {'audience': 'staff', 'is_internal': True,
                     'can_review': True, 'all_clients': True}


def test_staff_fleet_calls_get_the_client_named_in_the_question():
    call = {'content': None, 'tool_calls': [
        {'id': 'c1', 'type': 'function',
         'function': {'name': 'geofences_list', 'arguments': '{}'}}]}
    question = 'What geofences does client MTUzMDc1MDE2NDA0NTUyNjUy have?'
    _, store, _ = _chat(ALL_CLIENTS_STAFF, {'message': question, 'surface': 'cms'},
                        model_turns=[call, {'content': 'Nine.'}])
    assert store.tools == [('geofences_list', {'client_uid': 'MTUzMDc1MDE2NDA0NTUyNjUy'})]

    # Not for staff without all-client access, and never for customers.
    for who in (dict(ALL_CLIENTS_STAFF, all_clients=False), CUSTOMER):
        _, store, _ = _chat(who, {'message': question}, model_turns=[call, {'content': 'x'}])
        assert store.tools == [('geofences_list', {})], who


# ── company-wide figures (waswa_platform) ──────────────────────────────────

class _SummaryCursor:
    """Answers platform_summary's four queries in order."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.current = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.current = self.answers.pop(0)

    def fetchall(self):
        return self.current

    def fetchone(self):
        return self.current


class _SummaryConn:
    def __init__(self, answers):
        self.answers = answers

    def cursor(self):
        return _SummaryCursor(self.answers)


class _Unit:
    def __init__(self, imei, client):
        self.device_imei, self.device_client = imei, client


class _Session:
    def __init__(self, units):
        self.units = units

    def execute(self, query):
        return self.units


def _summary(units):
    registered = [('C1',), ('C2',), ('C3',), ('C4',)]
    active = [('C1',), ('C2',), ('GONE',)]      # GONE: a deleted client
    expired = [('C3',), ('C1',)]
    patch = Patch()
    patch(wp, '_cache', {'at': 0.0, 'value': None})
    patch(wf, '_cassandra', (lambda: _Session(units)) if units is not None
          else (lambda: (_ for _ in ()).throw(RuntimeError('down'))))
    try:
        return wp.platform_summary(_SummaryConn([registered, active, expired, (2,)]))
    finally:
        patch.restore()


def test_platform_summary_counts_each_kind_of_client():
    out = _summary([_Unit('1', 'C1'), _Unit('2', 'C1'), _Unit('3', 'C3'),
                    _Unit('4', ''), _Unit('5', 'GONE')])
    assert out['registered_clients']['count'] == 4
    assert out['clients_with_active_subscription']['count'] == 2      # C1, C2
    assert out['clients_with_only_expired_subscriptions']['count'] == 1  # C3
    assert out['clients_logged_in_last_24h']['count'] == 2
    assert out['clients_with_configured_units']['count'] == 2         # C1, C3
    assert out['active_configured_clients']['count'] == 1             # C1
    assert out['configured_units']['count'] == 5
    assert out['configured_units_without_a_client']['count'] == 1
    assert all('definition' in v for v in out.values() if isinstance(v, dict))


def test_platform_summary_says_when_the_register_is_down():
    out = _summary(None)
    assert out['registered_clients']['count'] == 4
    assert 'active_configured_clients' not in out
    assert 'could not be read' in out['configured_note']


def test_only_all_client_staff_may_use_platform_tools():
    ran = []
    for who, allowed in (
            ({'is_internal': True, 'is_admin': True, '_granted': set(ALL)}, True),
            ({'is_internal': True, 'is_admin': False, '_granted': {wa.PERM_STAFF}}, False),
            ({'is_internal': False, 'is_admin': False, '_granted': set(ALL)}, False),
            (None, False)):
        client, patch, calls = _data_api(who, policy=None if who is None else 'OPEN')
        patch(wp, 'dispatch', lambda name, arguments, conn: ran.append(name) or {'found': True})
        try:
            resp = client.post('/waswa/data/tools/platform_summary',
                               headers={'Authorization': 'Bearer t'}, json={'arguments': {}})
        finally:
            patch.restore()
        result = resp.get_json()['data']['result']
        assert (result == {'found': True}) is allowed, who
    assert ran == ['platform_summary']


def test_platform_tools_are_offered_only_to_all_client_staff():
    seen = {}

    def run(caller):
        store = _Store(caller)
        offered = []

        def model(messages, allow_tools=True, force_tools=False, deadline=None, tools=None):
            offered.append({t['function']['name'] for t in (tools or [])})
            return {'status': 'ok', 'message': {'content': 'ok'}, 'finish_reason': 'stop'}
        patch = Patch()
        patch(assistant, '_extract_account_uid', lambda: 'U-1')
        patch(assistant, 'DataClient', lambda token: store)
        patch(assistant.waswa_data_auth, 'mint', lambda uid: 'token')
        patch(assistant, '_call_model', model)
        patch(assistant, '_needs_lookup', lambda message: False)
        patch(assistant, '_prefetch_fleet', lambda message, data: ([], []))
        app = Flask(__name__)
        app.register_blueprint(assistant.assistant_bp)
        try:
            app.test_client().post('/assistant/chat', json={'data': {'message': 'hi'}})
        finally:
            patch.restore()
        return offered[0]

    assert 'platform_summary' in run(ALL_CLIENTS_STAFF)
    assert 'platform_summary' not in run(dict(ALL_CLIENTS_STAFF, all_clients=False))
    assert 'platform_summary' not in run(CUSTOMER)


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
