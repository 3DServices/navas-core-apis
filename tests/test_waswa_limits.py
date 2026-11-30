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
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if not self.conn.autocommit:
            self.conn.in_transaction = True
        self.conn.log.append((sql, params))

    def fetchone(self):
        return (4,)


class _TurnConn:
    """Behaves like db_pool's read-only PooledConnection: `with conn:` does
    nothing, and psycopg2 refuses to change autocommit inside a transaction."""

    def __init__(self, log):
        self.log = log
        self._autocommit = True
        self.in_transaction = False
        self.states = []

    @property
    def autocommit(self):
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value):
        if self.in_transaction:
            raise RuntimeError('set_session cannot be used inside a transaction')
        self._autocommit = value

    def cursor(self):
        self.states.append(self._autocommit)
        return _TurnCursor(self)

    def commit(self):
        self.log.append(('COMMIT', None))
        self.in_transaction = False

    def rollback(self):
        self.log.append(('ROLLBACK', None))
        self.in_transaction = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_a_turn_is_numbered_inside_a_locked_transaction_and_keeps_its_usage():
    log = []
    conn = _TurnConn(log)
    patch = Patch()
    patch(api.waswa_data_auth, 'verify', lambda token: 'U-1')
    patch(api, '_conn', lambda: conn)
    patch(api, '_has_usage_columns', lambda c: True)
    app = Flask(__name__)
    app.register_blueprint(api.waswa_data_bp)
    try:
        resp = app.test_client().post(
            '/waswa/data/conversations/CONV/messages',
            headers={'Authorization': 'Bearer t'},
            json={'role': 'assistant', 'content': 'hi',
                  'prompt_tokens': 1200, 'completion_tokens': 80})
    finally:
        patch.restore()
    assert resp.status_code == 201
    assert conn.states and not any(conn.states), 'must not run in autocommit'
    assert conn.autocommit is True, 'autocommit restored for the pool'
    sql = [s for s, _ in log]
    lock = next(i for i, s in enumerate(sql) if 'FOR UPDATE' in s)
    number = next(i for i, s in enumerate(sql) if 'MAX(turn_index)' in s)
    assert lock < number
    insert = next(p for s, p in log if s.startswith('INSERT INTO dll_waswa_messages'))
    assert insert[2] == 4 and insert[-2:] == [1200, 80]
    assert sql[-1] == 'COMMIT', 'the turn must be committed, not left open'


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
