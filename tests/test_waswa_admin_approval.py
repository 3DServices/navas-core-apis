#!/usr/bin/env python3
"""
test_waswa_admin_approval.py -- administrators approve Waswa corrections and
documents themselves (business decision, 5 Dec 2026), and the AI Console's
conversation list names the client and audits each conversation opened.

No database: a small in-memory cursor answers the statements these functions
send.

Run:  .venv/Scripts/python.exe tests/test_waswa_admin_approval.py
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402

from endpoints import waswa_answers as wa  # noqa: E402
from endpoints import waswa_console as wc  # noqa: E402

AUTHOR, OTHER = 'U-AUTHOR', 'U-OTHER'


def who(uid, admin):
    return {'account_uid': uid, 'account_root': 'engine', 'is_admin': admin,
            'is_internal': True, 'role': 'admin' if admin else 'reviewer',
            'permissions': [], '_granted': {wa.PERM_REVIEW, wa.PERM_APPROVE}}


class Store:
    """One correction, its approvals and the transparency log."""

    def __init__(self, sensitivity='routine', required=1, author=AUTHOR,
                 trigger=True, has_column=True):
        self.answer = {k: None for k in wa._ANSWER_KEYS}
        self.answer.update(answer_uid='A-1', question='How do I add a driver?',
                           answer='Open Drivers and press Add.',
                           audience='everyone', sensitivity=sensitivity,
                           approvals_required=required, status='pending',
                           version=1, authored_by=author, needs_recheck=False,
                           match_count=0)
        self.approvals = {}          # approver -> (decision, self_approved)
        self.log = []
        self.trigger = trigger       # the database's self-approval guard
        self.has_column = has_column  # migration 069 applied

    def cursor(self):
        return Cursor(self)


class Cursor:
    def __init__(self, store):
        self.s = store
        self.rows = []
        self.rowcount = 0

    def _set(self, rows):
        self.rows = list(rows)
        self.rowcount = len(self.rows)

    def execute(self, sql, params=None):
        s = self.s
        if sql.startswith('SELECT') and 'FROM dll_waswa_answers WHERE answer_uid' in sql:
            self._set([tuple(s.answer[k] for k in wa._ANSWER_KEYS)])
        elif 'FROM dll_waswa_answer_approvals WHERE answer_uid = %s ORDER BY' in sql:
            from datetime import datetime
            self._set([(by, d, None, datetime(2026, 12, 5))
                       for by, (d, _own) in s.approvals.items()])
        elif sql.startswith('INSERT INTO dll_waswa_answer_approvals'):
            own_flag = 'self_approved' in sql
            if own_flag and not s.has_column:
                raise psycopg2.errors.UndefinedColumn('no self_approved')
            approver, decision = params[1], params[2]
            if (s.trigger and approver == s.answer['authored_by']
                    and not (own_flag and params[-1] is True)):
                raise psycopg2.errors.CheckViolation('author cannot approve')
            s.approvals[approver] = (decision, own_flag)
            self._set([])
        elif sql.startswith('INSERT INTO dll_waswa_transparency_log'):
            s.log.append({'action': params[6], 'rationale': params[7],
                          'detail': getattr(params[10], 'adapted', params[10])})
            self._set([])
        elif sql.startswith('SELECT COUNT(*) FROM dll_waswa_answer_approvals'):
            self._set([(sum(1 for d, _ in s.approvals.values() if d == 'approve'),)])
        elif sql.startswith("UPDATE dll_waswa_answers SET status='approved'"):
            s.answer['status'] = 'approved'
            self._set([])
        elif sql.startswith("UPDATE dll_waswa_answers SET status='rejected'"):
            s.answer['status'] = 'rejected'
            self._set([])
        elif sql.startswith('UPDATE dll_waswa_answers SET needs_recheck=FALSE'):
            self._set([])
        else:
            raise AssertionError(f'unexpected SQL: {sql[:80]}')

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


def refused(fn, status):
    try:
        fn()
    except wa.RuleError as error:
        assert error.status == status, (error.status, str(error))
        return str(error)
    raise AssertionError('expected a refusal')


# ── Corrections ────────────────────────────────────────────────────────────

def test_an_administrator_approves_their_own_correction():
    store = Store()
    result = wa.decide_answer(store.cursor(), who(AUTHOR, True), 'A-1', 'approve')
    assert result['status'] == 'approved'
    assert store.approvals[AUTHOR] == ('approve', True)
    entry = next(e for e in store.log if e['action'] == 'correction_approve')
    assert 'self-approved' in entry['rationale']
    assert entry['detail']['self_approved'] is True


def test_one_administrator_puts_a_policy_correction_live():
    store = Store(sensitivity='policy', required=2)
    result = wa.decide_answer(store.cursor(), who(AUTHOR, True), 'A-1', 'approve')
    assert result['status'] == 'approved'


def test_an_administrator_approving_someone_elses_policy_correction_is_enough():
    store = Store(sensitivity='policy', required=2)
    result = wa.decide_answer(store.cursor(), who(OTHER, True), 'A-1', 'approve')
    assert result['status'] == 'approved'
    assert store.approvals[OTHER] == ('approve', False)   # not a self-approval


def test_anyone_else_still_cannot_approve_their_own():
    store = Store()
    refused(lambda: wa.decide_answer(store.cursor(), who(AUTHOR, False),
                                     'A-1', 'approve'), 403)
    assert store.approvals == {} and store.answer['status'] == 'pending'


def test_a_non_administrator_policy_approval_still_needs_a_second_approver():
    store = Store(sensitivity='policy', required=2)
    result = wa.decide_answer(store.cursor(), who(OTHER, False), 'A-1', 'approve')
    assert result['status'] == 'pending'


def test_before_migration_069_self_approval_says_what_is_missing():
    store = Store(has_column=False)
    message = refused(lambda: wa.decide_answer(store.cursor(), who(AUTHOR, True),
                                               'A-1', 'approve'), 503)
    assert '069' in message
    # Approving someone else's still works without the migration.
    store = Store(has_column=False)
    assert wa.decide_answer(store.cursor(), who(OTHER, True),
                            'A-1', 'approve')['status'] == 'approved'


def test_the_database_guard_still_refuses_an_unmarked_self_approval():
    # The trigger stand-in refuses an author's row without self_approved, so
    # a code path that forgot the flag cannot slip one through.
    store = Store()
    cur = store.cursor()
    try:
        cur.execute("INSERT INTO dll_waswa_answer_approvals "
                    "(answer_uid, approver_account_uid, decision, note) "
                    "VALUES (%s, %s, %s, %s)", ['A-1', AUTHOR, 'approve', None])
    except psycopg2.errors.CheckViolation:
        return
    raise AssertionError('expected the guard to refuse')


def test_an_administrator_confirms_their_own_policy_correction():
    store = Store(sensitivity='policy')
    store.answer['status'] = 'approved'
    wa.confirm_answer(store.cursor(), who(AUTHOR, True), 'A-1')
    store = Store(sensitivity='policy')
    store.answer['status'] = 'approved'
    refused(lambda: wa.confirm_answer(store.cursor(), who(AUTHOR, False), 'A-1'), 403)


def test_the_migration_keeps_the_guard_and_adds_the_flag():
    path = os.path.join(ROOT, 'database', 'migrations',
                        '069_waswa_admin_self_approval.sql')
    sql = open(path, encoding='utf-8').read()
    assert 'ADD COLUMN IF NOT EXISTS self_approved' in sql
    assert "RAISE EXCEPTION 'The author of a correction cannot approve it'" in sql
    assert 'AND NOT NEW.self_approved' in sql


# ── Documents: making one visible to customers ─────────────────────────────

class DocCursor:
    def __init__(self, uploaded_by):
        self.uploaded_by = uploaded_by
        self.rows, self.rowcount, self.updated = [], 0, False

    def execute(self, sql, params=None):
        if sql.startswith('SELECT ingested_by, audience'):
            self.rows, self.rowcount = [(self.uploaded_by, 'staff')], 1
        elif sql.startswith('UPDATE dll_waswa_sources SET audience'):
            self.updated = True
            self.rows, self.rowcount = [('Driver manual',)], 1
        elif sql.startswith('INSERT INTO dll_waswa_transparency_log'):
            self.rows, self.rowcount = [], 0
        else:
            raise AssertionError(sql[:80])

    def fetchone(self):
        return self.rows[0] if self.rows else None


def test_an_administrator_opens_their_own_upload_to_customers():
    cur = DocCursor(AUTHOR)
    assert wa.set_source_audience(cur, who(AUTHOR, True), 'WK-1',
                                  'everyone')['audience'] == 'everyone'
    assert cur.updated


def test_anyone_else_still_needs_a_second_person_for_customers():
    cur = DocCursor(AUTHOR)
    refused(lambda: wa.set_source_audience(cur, who(AUTHOR, False), 'WK-1',
                                           'everyone'), 403)
    assert not cur.updated


# ── Conversations: client name and audited reads ───────────────────────────

class OwnerCursor:
    def __init__(self, rows):
        self.rows, self.rowcount, self.sql = rows, len(rows), None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params

    def fetchall(self):
        return self.rows


def test_each_conversation_names_its_client_and_login():
    cur = OwnerCursor([
        ('C-LOGIN', 'Jane', 'jane', 'client_operator', 'customer', 'Acme Ltd'),
        ('S-LOGIN', None, 'peter', 'super_admin', 'inhouse', None),
    ])
    owners = wc._owners(cur, ['C-LOGIN', 'S-LOGIN', 'C-LOGIN', None])
    assert sorted(cur.params[0]) == ['C-LOGIN', 'S-LOGIN']   # each once
    assert 'own.client_uid' in cur.sql and 'parent.client_uid' in cur.sql
    assert owners['C-LOGIN'] == {'client_name': 'Acme Ltd', 'user_name': 'Jane',
                                 'is_staff': False}
    assert owners['S-LOGIN'] == {'client_name': None, 'user_name': 'peter',
                                 'is_staff': True}
    row = wc._with_owner({'account_uid': 'GONE'}, owners)
    assert row['client_name'] is None and row['is_staff'] is False


def test_opening_a_conversation_is_audited_for_the_cms_only():
    calls = []
    original = wc.log_audit_event
    wc.log_audit_event = lambda *a, **k: calls.append((a, k))
    try:
        from flask import Flask
        with Flask(__name__).test_request_context('/', environ_base={
                'REMOTE_ADDR': '10.0.0.1'}):
            wc._audit_read(who(OTHER, True), 'CONV-1',
                           {'account_uid': 'C-LOGIN', 'client_name': 'Acme Ltd'})
    finally:
        wc.log_audit_event = original
    (args, kwargs), = calls
    assert args[0] == OTHER and args[1] == 'VIEW' and args[3] == 'AI'
    assert kwargs['tenant_id'] is None          # never in the client's audit
    assert kwargs['meta']['client_name'] == 'Acme Ltd'
    assert kwargs['meta']['owner_account_uid'] == 'C-LOGIN'


def test_a_failed_audit_does_not_stop_the_read():
    original = wc.log_audit_event

    def broken(*a, **k):
        raise RuntimeError('audit down')
    wc.log_audit_event = broken
    try:
        from flask import Flask
        with Flask(__name__).test_request_context('/'):
            wc._audit_read(who(OTHER, True), 'CONV-1', {})
    finally:
        wc.log_audit_event = original


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    failed = 0
    for test in tests:
        try:
            test()
            print(f'PASS {test.__name__}')
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f'FAIL {test.__name__}: {type(error).__name__}: {error}')
    print(f'\n{len(tests) - failed}/{len(tests)} passed')
    sys.exit(1 if failed else 0)
