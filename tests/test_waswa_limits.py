#!/usr/bin/env python3
"""
test_waswa_limits.py -- what stops Waswa running away with time or money.
No database, no network, no model: everything outside is stubbed.

  1. /waswa/data/allowance: per-minute / hour / day message limits and the
     per-account and platform daily token budgets, counted from the database.
  2. /assistant/chat: an over-long question and an over-limit account are
     refused before anything is recorded or any model is called; token usage
     is recorded on the answer; the turn's time budget ends the tool loop.
  3. _call_model: 429/502/503 are retried (Retry-After honoured, capped), the
     turn deadline is respected, usage is returned.
  4. A large tool result is cut, and says so.
  5. Turn numbering runs in one transaction with the conversation locked.
  6. Uploads: oversize bodies answer 413, zip bombs are refused, and console
     errors do not carry raw error text.

Run:  python tests/test_waswa_limits.py      (or with pytest)
"""

import io
import json
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import assistant  # noqa: E402
from endpoints import waswa_answers as wa  # noqa: E402
from endpoints import waswa_console as console  # noqa: E402
from endpoints import waswa_data_api as api  # noqa: E402
from endpoints import waswa_documents as wd  # noqa: E402
from endpoints import fleet  # noqa: E402
from endpoints import device_listing  # noqa: E402


class Patch:
    def __init__(self):
        self.undo = []

    def __call__(self, obj, name, value):
        self.undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def env(self, name, value):
        old = os.environ.get(name)
        self.undo.append((os.environ, name, old))
        os.environ[name] = value

    def restore(self):
        for obj, name, value in reversed(self.undo):
            if obj is os.environ:
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            else:
                setattr(obj, name, value)


# ── 1. allowance ───────────────────────────────────────────────────────────

class _CountCursor:
    def __init__(self, rows, log):
        self.rows, self.log = list(rows), log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql)

    def fetchone(self):
        return self.rows.pop(0)


class _CountConn:
    def __init__(self, rows, log):
        self.rows, self.log = rows, log

    def cursor(self):
        return _CountCursor(self.rows, self.log)


def _allowance(messages, tokens=(0, 0), env=None, usage_columns=True):
    """messages = (last minute, last hour, last day) user turns."""
    log = []
    rows = [messages, tokens]
    patch = Patch()
    patch(api.waswa_data_auth, 'verify', lambda token: 'U-1')
    patch(api, '_conn', lambda: _CountConn(rows, log))
    patch(api, '_has_usage_columns', lambda conn: usage_columns)
    for name in ('WASWA_MESSAGES_PER_MINUTE', 'WASWA_MESSAGES_PER_HOUR',
                 'WASWA_MESSAGES_PER_DAY', 'WASWA_DAILY_TOKENS_PER_ACCOUNT',
                 'WASWA_DAILY_TOKENS_TOTAL'):
        patch.env(name, str((env or {}).get(name, '')) or {
            'WASWA_MESSAGES_PER_MINUTE': '8', 'WASWA_MESSAGES_PER_HOUR': '60',
            'WASWA_MESSAGES_PER_DAY': '300',
            'WASWA_DAILY_TOKENS_PER_ACCOUNT': '1000000',
            'WASWA_DAILY_TOKENS_TOTAL': '20000000'}[name])
    app = Flask(__name__)
    app.register_blueprint(api.waswa_data_bp)
    try:
        resp = app.test_client().get('/waswa/data/allowance',
                                     headers={'Authorization': 'Bearer t'})
    finally:
        patch.restore()
    return resp.get_json()['data'], log


def test_an_ordinary_account_may_ask():
    out, _ = _allowance((1, 5, 20), (5000, 90000))
    assert out == {'allowed': True, 'reason': None, 'retry_after': None}


def test_each_message_limit_refuses_with_its_reason():
    assert _allowance((8, 8, 8))[0]['reason'] == 'per_minute'
    assert _allowance((1, 60, 60))[0]['reason'] == 'per_hour'
    assert _allowance((1, 2, 300))[0]['reason'] == 'per_day'
    out, _ = _allowance((8, 8, 8))
    assert out['allowed'] is False and out['retry_after'] == 60


def test_token_budgets_refuse_the_account_then_everyone():
    assert _allowance((0, 0, 0), (1_000_000, 1_000_000))[0]['reason'] == 'account_tokens'
    assert _allowance((0, 0, 0), (10, 20_000_000))[0]['reason'] == 'total_tokens'


def test_a_limit_of_zero_is_off():
    out, _ = _allowance((50, 500, 5000), (10**9, 10**9),
                        env={'WASWA_MESSAGES_PER_MINUTE': '0',
                             'WASWA_MESSAGES_PER_HOUR': '0',
                             'WASWA_MESSAGES_PER_DAY': '0',
                             'WASWA_DAILY_TOKENS_PER_ACCOUNT': '0',
                             'WASWA_DAILY_TOKENS_TOTAL': '0'})
    assert out['allowed'] is True


def test_before_migration_064_only_the_message_limits_apply():
    out, log = _allowance((1, 1, 1), usage_columns=False)
    assert out['allowed'] is True
    assert len(log) == 1, 'token columns must not be queried before they exist'


def test_the_count_is_of_this_accounts_user_turns():
    _, log = _allowance((0, 0, 0))
    assert "c.account_uid = %s" in log[0] and "m.role = 'user'" in log[0]


# ── 2. /assistant/chat ─────────────────────────────────────────────────────

class _Store:
    def __init__(self, allowance=None):
        self._allowance = allowance or {'allowed': True}
        self.turns = []

    def caller(self):
        return {'audience': 'everyone', 'is_internal': False, 'can_review': False}

    def allowance(self):
        return self._allowance

    def context(self, surface):
        return {'rendered': 'Account: test.', 'scope': {}, 'unknown': [],
                'zero_state_note': None}

    def prompt(self):
        return 'You are Waswa.', 'test'

    def open_conversation(self, surface, requested_uid=None, fresh=False):
        return 'CONV'

    def history(self, conversation_uid, limit):
        return []

    def record_turn(self, conversation_uid, role, content, **fields):
        self.turns.append(dict(fields, role=role, content=content))
        return 'MSG'

    def tool(self, name, arguments):
        return {'owner': 'products', 'result': {'found': False}}

    def match_answers(self, *args, **kwargs):
        return {'matches': []}

    def __getattr__(self, name):
        return lambda *args, **kwargs: {}


def _chat(body, store, turns=None, patches=()):
    calls = []
    turns = list(turns or [{'content': 'Hello.'}])

    def model(messages, allow_tools=True, force_tools=False, deadline=None, tools=None):
        calls.append({'allow_tools': allow_tools, 'deadline': deadline})
        message = turns.pop(0) if turns else {'content': 'Done.'}
        return {'status': 'ok', 'message': message, 'finish_reason': 'stop',
                'usage': {'prompt_tokens': 1000, 'completion_tokens': 50}}

    patch = Patch()
    patch(assistant, '_extract_account_uid', lambda: 'U-1')
    patch(assistant, 'DataClient', lambda token: store)
    patch(assistant.waswa_data_auth, 'mint', lambda uid: 'token')
    patch(assistant, '_call_model', model)
    patch(assistant, '_needs_lookup', lambda message: False)
    patch(assistant, '_prefetch_fleet', lambda message, data: ([], []))
    for obj, name, value in patches:
        patch(obj, name, value)
    app = Flask(__name__)
    app.register_blueprint(assistant.assistant_bp)
    try:
        resp = app.test_client().post('/assistant/chat', json={'data': body})
    finally:
        patch.restore()
    return resp, calls


def test_an_over_long_question_is_refused_before_anything_runs():
    store = _Store()
    resp, calls = _chat({'message': 'x' * (assistant._MAX_MESSAGE_CHARS + 1)}, store)
    assert resp.status_code == 400
    assert calls == [] and store.turns == []


def test_an_account_over_its_limit_gets_429_and_nothing_is_recorded():
    store = _Store({'allowed': False, 'reason': 'per_hour', 'retry_after': 900})
    resp, calls = _chat({'message': 'hi'}, store)
    assert resp.status_code == 429
    assert resp.headers.get('Retry-After') == '900'
    body = resp.get_json()
    assert body['data']['limit'] == 'per_hour'
    assert 'this hour' in body['message']
    assert calls == [] and store.turns == []


def test_a_broken_counter_does_not_stop_waswa():
    class Broken(_Store):
        def allowance(self):
            raise assistant.DataApiError(500, 'counter down')
    resp, _ = _chat({'message': 'hi'}, Broken())
    assert resp.status_code == 200


def test_token_usage_is_recorded_on_the_answer():
    store = _Store()
    tool_turn = {'content': None, 'tool_calls': [
        {'id': 'c1', 'type': 'function',
         'function': {'name': 'product_search', 'arguments': '{"query": "fuel"}'}}]}
    resp, calls = _chat({'message': 'what fuel sensors do you sell?'}, store,
                        turns=[tool_turn, {'content': 'We sell two.'}])
    assert resp.status_code == 200, resp.get_json()
    answer = [t for t in store.turns if t['role'] == 'assistant'][-1]
    assert answer['prompt_tokens'] == 1000 * len(calls)
    assert answer['completion_tokens'] == 50 * len(calls)
    assert all(c['deadline'] is not None for c in calls), 'every call has the deadline'


def test_the_turn_time_budget_stops_further_tool_rounds():
    store = _Store()
    tool_turn = {'content': None, 'tool_calls': [
        {'id': 'c1', 'type': 'function',
         'function': {'name': 'product_search', 'arguments': '{"query": "a"}'}}]}
    # Every round asks for another tool. With no time left for a second
    # round, the model is made to answer from what the first one found.
    resp, calls = _chat({'message': 'what do you sell?'}, store,
                        turns=[tool_turn, {'content': 'We sell trackers.'}],
                        patches=[(assistant, '_ROUND_RESERVE', 10**6)])
    assert resp.status_code == 200, resp.get_json()
    assert len(calls) == 2
    assert calls[1]['allow_tools'] is False


# ── 3. _call_model ─────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


OK = {'choices': [{'message': {'content': 'hi'}, 'finish_reason': 'stop'}],
      'usage': {'prompt_tokens': 12, 'completion_tokens': 3}}


def _model(responses, deadline=None):
    sent, slept = [], []

    def post(url, headers=None, json=None, timeout=None):
        sent.append(timeout)
        return responses.pop(0)

    patch = Patch()
    patch(assistant.requests, 'post', post)
    patch(assistant.time, 'sleep', slept.append)
    app = Flask(__name__)
    try:
        with app.app_context():
            out = assistant._call_model([{'role': 'user', 'content': 'hi'}],
                                        deadline=deadline)
    finally:
        patch.restore()
    return out, sent, slept


def test_a_busy_upstream_is_retried_after_retry_after():
    out, sent, slept = _model([_Resp(429, headers={'Retry-After': '2'}),
                               _Resp(503), _Resp(200, OK)])
    assert out['status'] == 'ok' and len(sent) == 3
    assert slept[0] == 2.0
    assert out['usage'] == {'prompt_tokens': 12, 'completion_tokens': 3}


def test_retry_after_is_capped_and_retries_are_limited():
    out, sent, slept = _model([_Resp(429, headers={'Retry-After': '600'}),
                               _Resp(429), _Resp(429)])
    assert slept[0] == assistant._RETRY_AFTER_MAX
    assert len(sent) == 1 + assistant._CONNECT_RETRIES
    assert out['status'] == 'error' and out['code'] == 503


def test_a_client_error_is_not_retried():
    out, sent, _ = _model([_Resp(400), _Resp(200, OK)])
    assert len(sent) == 1 and out['status'] == 'error'


def test_the_turn_deadline_shortens_and_then_stops_calls():
    out, sent, _ = _model([_Resp(200, OK)],
                          deadline=assistant.time.monotonic() + 10)
    assert out['status'] == 'ok' and sent[0] <= 10
    out, sent, _ = _model([_Resp(200, OK)],
                          deadline=assistant.time.monotonic() + 1)
    assert out['code'] == 504 and sent == []


# ── 4. tool results ────────────────────────────────────────────────────────

def test_a_large_tool_result_is_cut_and_says_so():
    small = {'units': [1, 2, 3]}
    assert assistant._for_model(small) == json.dumps(small)
    big = {'units': [{'plate': f'UAA {i:03d}A', 'status': 'online'}
                     for i in range(5000)]}
    text = assistant._for_model(big)
    assert len(text) < assistant._TOOL_RESULT_MAX_CHARS + 400
    assert 'TRUNCATED' in text and 'NOT the complete result' in text


# ── 5. turn numbering ──────────────────────────────────────────────────────

class _TurnCursor:
    """Fails the first [duplicates] inserts as a duplicate turn number."""

    def __init__(self, log, duplicates=0, owned=True):
        self.log, self.duplicates, self.owned = log, duplicates, owned
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        if sql.startswith('WITH conv') and self.duplicates:
            self.duplicates -= 1
            raise api.psycopg2.errors.UniqueViolation('duplicate turn')
        self.rowcount = 1 if self.owned else 0


class _TurnConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor


def _record(body, duplicates=0, owned=True):
    log, evidence = [], []
    cursor = _TurnCursor(log, duplicates, owned)
    patch = Patch()
    patch(api.waswa_data_auth, 'verify', lambda token: 'U-1')
    patch(api, '_conn', lambda: _TurnConn(cursor))
    patch(api, '_has_usage_columns', lambda c: True)
    patch(api.psycopg2.extras, 'execute_values',
          lambda cur, sql, rows: evidence.extend(rows))
    app = Flask(__name__)
    app.register_blueprint(api.waswa_data_bp)
    try:
        resp = app.test_client().post(
            '/waswa/data/conversations/CONV/messages',
            headers={'Authorization': 'Bearer t'}, json=body)
    finally:
        patch.restore()
    return resp, log, evidence


def test_a_turn_is_saved_in_one_statement_with_its_usage_and_evidence():
    resp, log, evidence = _record({
        'role': 'assistant', 'content': 'hi', 'prompt_tokens': 1200,
        'completion_tokens': 80,
        'evidence': [['tool', 'unit_find()', 1], ['document', 'kb', 2]]})
    assert resp.status_code == 201
    assert len(log) == 1, 'one round trip for the turn'
    sql, params = log[0]
    # The conversation must be this account's, and is touched in the same
    # statement that numbers and inserts the turn.
    assert 'account_uid = %s' in sql and 'MAX(turn_index)' in sql
    assert params[:2] == ['CONV', 'U-1']
    assert 1200 in params and 80 in params
    assert [row[1:] for row in evidence] == [('tool', 'unit_find()', 1),
                                             ('document', 'kb', 2)]


def test_a_duplicate_turn_number_is_numbered_again():
    resp, log, _ = _record({'role': 'user', 'content': 'hi'}, duplicates=2)
    assert resp.status_code == 201 and len(log) == 3


def test_another_accounts_conversation_is_not_written():
    resp, _, evidence = _record({'role': 'user', 'content': 'hi',
                                 'evidence': [['tool', 'x', 1]]}, owned=False)
    assert resp.status_code == 404 and evidence == []


# ── 6. uploads and console errors ──────────────────────────────────────────

def _zip(size):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', b'0' * size)
    return buffer.getvalue()


def test_a_zip_bomb_is_refused_before_it_is_unpacked():
    patch = Patch()
    patch(wd, 'MAX_UNZIPPED_BYTES', 100_000)
    try:
        wd._check_zip(_zip(50_000), '.docx')
        try:
            wd._check_zip(_zip(200_000), '.docx')
        except wa.RuleError as error:
            assert 'too large once opened' in str(error)
        else:
            raise AssertionError('an oversized unpack was accepted')
    finally:
        patch.restore()


def _console(view, body=b'', content_type='application/json'):
    patch = Patch()
    patch(console, '_extract_account_uid', lambda: 'U-1')
    patch(console.wa, 'caller', lambda uid: {
        'account_uid': 'U-1', 'role': 'admin', 'account_type': 'Admin',
        'permissions': [], '_granted': {wa.PERM_REVIEW}})
    app = Flask(__name__)
    app.add_url_rule('/t', view_func=console._gate(wa.PERM_REVIEW)(view),
                     methods=['POST'])
    try:
        return app.test_client().post('/t', data=body, content_type=content_type)
    finally:
        patch.restore()


def test_an_oversized_upload_body_is_413():
    def view():
        from flask import request
        request.max_content_length = 10
        request.files.get('file')
        return 'read'
    resp = _console(view, body=b'--x\r\n' + b'a' * 100,
                    content_type='multipart/form-data; boundary=x')
    assert resp.status_code == 413, resp.get_data()


def test_a_console_failure_does_not_reply_with_the_raw_error():
    def view():
        raise RuntimeError('connection to 10.1.1.1 failed: password=secret')
    resp = _console(view)
    assert resp.status_code == 500
    assert '10.1.1.1' not in resp.get_data(as_text=True)

    class Err(Exception):
        pgcode = '23505'
        pgerror = 'duplicate key value violates unique constraint "x"'
    assert 'duplicate' not in console._db_message(Err())


# ── 7. an unreachable live store ───────────────────────────────────────────

def test_the_redis_client_does_not_back_off_for_half_a_minute():
    patch = Patch()
    patch(device_listing, '_redis_client', None)
    try:
        client = device_listing._redis()
        retry = client.get_connection_kwargs().get('retry') or client.connection_pool.connection_kwargs.get('retry')
        assert retry is not None and retry._retries <= 1
    finally:
        patch.restore()


def test_a_failed_redis_is_skipped_for_a_while():
    calls = {'redis': 0, 'feed': 0}

    class Down:
        def mget(self, keys):
            calls['redis'] += 1
            raise TimeoutError('no redis')

    def feed(imeis):
        calls['feed'] += 1
        return {}

    patch = Patch()
    patch(fleet, '_redis', lambda: Down())
    patch(fleet, '_feed_snapshots', feed)
    patch(fleet, 'LIVE_FEED_URL', 'https://feed.example')
    patch(fleet, '_redis_down_until', 0.0)
    try:
        fleet._snapshots(['1', '2'])
        fleet._snapshots(['1', '2'])
        fleet._snapshots(['3'])
        assert calls == {'redis': 1, 'feed': 3}, calls
        # Without a feed, a store known to be down is reported at once.
        patch(fleet, 'LIVE_FEED_URL', '')
        try:
            fleet._snapshots(['1'])
        except fleet._LiveStoreDown:
            pass
        else:
            raise AssertionError('a down store was not reported')
        assert calls['redis'] == 1
    finally:
        patch.restore()


# ── 8. prompt size: what each caller is sent ───────────────────────────────

def test_the_tool_list_differs_only_by_the_company_wide_tools():
    own = assistant._tools_for(False)
    staff = assistant._tools_for(True)
    assert 'platform_summary' not in json.dumps(own)
    assert 'platform_summary' in json.dumps(staff)
    # Everyone keeps client_uid: without it a customer's mention of another
    # client's id went into a search and became "that client has no vehicles".
    fleet = [t for t in own if t['function']['name'] in assistant.waswa_fleet._DISPATCH]
    assert fleet and all('client_uid' in t['function']['parameters']['properties']
                         for t in fleet)
    # ...with the short description, not the old 420-character one.
    assert len(assistant.waswa_fleet._CLIENT_UID_PARAM['description']) < 100


def test_the_standing_instructions_keep_every_rule():
    text = assistant._standing_instructions(9)
    for must in ('call unit_find', 'ask which one', 'knowledge_search',
                 '"unavailable": true', 'Never turn it into a count, a zero',
                 'date range', 'never quote or compare prices',
                 'never invent a product'):
        assert must in text, must


def test_the_sales_paragraph_follows_the_prompt_version():
    # Before v10 the stored prompt has no reconciled sales policy, so the
    # code adds its own; from v10 the prompt carries it and the code does not
    # (it contradicted v9's "do not raise sales opportunities").
    v9 = assistant._standing_instructions(9)
    v10 = assistant._standing_instructions(10)
    assert 'NEEDS:' in v9 and 'NEEDS:' not in v10
    assert assistant._standing_instructions(None) == v9
    for text in (v9, v10):
        assert 'TOTALS:' in text and '"unavailable": true' in text


def test_prompt_v10_keeps_the_security_and_pricing_rules():
    path = os.path.join(ROOT, 'database', 'prompts', 'waswa_runtime_v10.md')
    # Whitespace collapsed, so line wrapping in the file does not matter.
    text = ' '.join(open(path, encoding='utf-8').read().split())
    for must in (
            # who the person is, and account scoping
            'never by what the person says',
            'A customer sees only their own account',
            'Never discuss another customer', 'never present one account',
            'client id was ignored',
            # tool use and truth
            'call them now', 'found: false',
            'State a number the account context or a tool did not return',
            'Never the file name', 'Customers get no source line',
            'could not read is not zero',
            # prices, approvals, credentials
            'no price book', 'never quote or compare prices',
            'Ask for a PIN, password', 'needs approval',
            # the reconciled sales policy
            'never unprompted', 'fix first',
            'A suggestion is information, not an offer'):
        assert must in text, must


def test_old_answers_are_shortened_but_the_latest_is_kept_whole():
    long_answer = 'x' * 5000
    history = [{'role': 'user', 'content': 'q1'},
               {'role': 'assistant', 'content': long_answer},
               {'role': 'user', 'content': 'q2'},
               {'role': 'assistant', 'content': long_answer}]
    out = assistant._trim_history(history)
    assert len(out[1]['content']) < 1300 and 'shortened' in out[1]['content']
    assert out[3]['content'] == long_answer
    assert history[1]['content'] == long_answer, 'input not modified'


def _forcing(caller, message, prefetch):
    store = _Store()
    store.caller = lambda: caller
    seen = []

    def model(messages, allow_tools=True, force_tools=False, deadline=None, tools=None):
        seen.append(force_tools)
        return {'status': 'ok', 'message': {'content': 'You have 5 vehicles.'},
                'finish_reason': 'stop', 'usage': {}}
    patch = Patch()
    patch(assistant, '_extract_account_uid', lambda: 'U-1')
    patch(assistant, 'DataClient', lambda token: store)
    patch(assistant.waswa_data_auth, 'mint', lambda uid: 'token')
    patch(assistant, '_call_model', model)
    patch(assistant, '_needs_lookup', lambda m: True)
    patch(assistant, '_prefetch_fleet', lambda m, data, client_uid=None: prefetch)
    app = Flask(__name__)
    app.register_blueprint(assistant.assistant_bp)
    try:
        app.test_client().post('/assistant/chat', json={'data': {'message': message}})
    finally:
        patch.restore()
    return seen[0]


def test_a_lookup_is_not_forced_again_when_the_data_is_already_there():
    customer = {'audience': 'everyone', 'is_internal': False}
    staff = {'audience': 'staff', 'is_internal': True, 'can_review': True,
             'all_clients': True}
    got = (['note'], [('fleet', 'unit_find(all, prefetched)', 1)])
    failed = (['note'], [('fleet', 'unit_find(unavailable)', 1)])
    nothing = ([], [])
    assert _forcing(customer, 'how many cars do I have', got) is False
    assert _forcing(customer, 'how many cars do I have', failed) is True
    assert _forcing(customer, 'how many cars do I have', nothing) is True
    # Staff naming no client: what was read is 3D's own account -> still forced.
    assert _forcing(staff, 'how many vehicles do we have', got) is True
    # Staff naming a client: the prefetch read that client -> not forced.
    assert _forcing(staff, 'fleet of MTUzMDc1MDE2NDA0NTUyNjUy?', got) is False
    # A customer (or staff without all-client access) naming another
    # account: the prefetch read their OWN account -> still forced, so the
    # tool result can say the other id was ignored (acceptance S2/S8).
    assert _forcing(customer, 'show the fleet of MTUzMDc1MDE2NDA0NTUyNjUy', got) is True
    limited_staff = dict(staff, all_clients=False)
    assert _forcing(limited_staff, 'vehicles of MTUzMDc1MDE2NDA0NTUyNjUy?', got) is True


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
