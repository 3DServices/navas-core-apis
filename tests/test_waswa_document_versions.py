#!/usr/bin/env python3
"""
test_waswa_document_versions.py -- K6: a document always keeps a live version.

Approving a new version (B) of a document (A) marks A superseded. Removing or
rejecting B used to leave A superseded by a version that no longer answers:
nothing live, A could not be restored (it was never removed) and nothing could
be uploaded against either. Now taking B back hands the document back to A,
and restoring B makes it take over again -- never two live versions at once.

Runs the real functions against the real tables INSIDE ONE TRANSACTION THAT IS
ALWAYS ROLLED BACK: nothing is committed. Needs the database (like
test_waswa_app_guide.py).

Run:  python tests/test_waswa_document_versions.py
"""

import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402

from config import DB_LINK  # noqa: E402
from endpoints import waswa_answers as wa  # noqa: E402
from endpoints import waswa_documents as wd  # noqa: E402

WHO = {'account_uid': 'TEST-K6-ADMIN', 'role': 'super_admin', 'account_type': 'Inhouse',
       'is_internal': True, 'is_admin': True, 'permissions': [],
       '_granted': {wa.PERM_STAFF, wa.PERM_REVIEW, wa.PERM_APPROVE}}


def _doc(cur, replaces=None, status='approved'):
    uid = 'WK-TESTK6' + uuid.uuid4().hex[:11]
    cur.execute(
        "INSERT INTO dll_waswa_sources (source_uid, title, filename, document_type, "
        " authority_level, language, file_hash, chunk_count, ingested_by, audience, "
        " replaces_source_uid, review_status) "
        "VALUES (%s, %s, %s, 'procedure', 3, 'en', %s, 0, 'TEST-K6-UPLOADER', 'staff', %s, %s)",
        (uid, 'K6 test ' + uid[-6:], 'upload/' + uid + '.md', uuid.uuid4().hex,
         replaces, status))
    return uid


def _state(cur, uid):
    doc = wd.get_source(cur, uid)
    return doc['active'], doc['superseded_by'], doc['review_status']


def _live(cur, *uids):
    """Which of [uids] answer questions now (active, approved, not superseded)."""
    return [u for u in uids
            if (lambda d: d['active'] and d['review_status'] == 'approved'
                and not d['superseded_by'])(wd.get_source(cur, u))]


def _run(test):
    conn = psycopg2.connect(DB_LINK)
    try:
        with conn.cursor() as cur:
            test(cur)
    finally:
        conn.rollback()         # never commit: these rows must not survive
        conn.close()


def t_removing_a_live_new_version_brings_the_previous_one_back(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, b, 'approve')
    assert _live(cur, a, b) == [b]
    out = wd.remove(cur, WHO, b, 'wrong figures in section 3')
    assert out['previous_version_live_again']
    assert _live(cur, a, b) == [a], 'the document must have a live version'


def t_rejecting_an_approved_version_brings_the_previous_one_back(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, b, 'approve')
    wd.review(cur, WHO, b, 'reject', 'superseded by a corrected upload')
    assert _live(cur, a, b) == [a]


def t_the_previous_version_can_then_be_replaced_again(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, b, 'approve')
    wd.remove(cur, WHO, b, 'bad version')
    # Upload's own guard: A is no longer "already replaced".
    assert wd.get_source(cur, a)['superseded_by'] is None
    c = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, c, 'approve')
    assert _live(cur, a, b, c) == [c]


def t_restoring_the_new_version_takes_over_again(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, b, 'approve')
    wd.remove(cur, WHO, b, 'removed by mistake')
    wd.restore(cur, WHO, b)
    assert _live(cur, a, b) == [b], 'exactly one live version'


def t_restore_refused_when_another_version_went_live_since(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, b, 'approve')
    wd.remove(cur, WHO, b, 'bad')
    c = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, c, 'approve')
    try:
        wd.restore(cur, WHO, b)
    except wa.RuleError as error:
        assert error.status == 409 and 'gone live' in str(error)
    else:
        raise AssertionError('two live versions of one document')
    assert _live(cur, a, b, c) == [c]


def t_removing_a_pending_or_older_version_changes_nothing_else(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')      # never approved
    out = wd.remove(cur, WHO, b, 'not needed')
    assert not out['previous_version_live_again']
    assert _live(cur, a, b) == [a]


def t_a_chain_steps_back_exactly_one_version(cur):
    a = _doc(cur)
    b = _doc(cur, replaces=a, status='pending')
    wd.review(cur, WHO, b, 'approve')
    c = _doc(cur, replaces=b, status='pending')
    wd.review(cur, WHO, c, 'approve')
    assert _live(cur, a, b, c) == [c]
    wd.remove(cur, WHO, c, 'bad')
    assert _live(cur, a, b, c) == [b], 'B, not A, is live again'


TESTS = [v for k, v in sorted(globals().items()) if k.startswith('t_')]


def test_document_versions():
    for t in TESTS:
        _run(t)


if __name__ == '__main__':
    passed = failed = 0
    for t in TESTS:
        try:
            _run(t)
            passed += 1
            print('  ok    ' + t.__name__[2:])
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f'  FAIL  {t.__name__[2:]}: {error.__class__.__name__}: {error}')
    print(f'\n  {passed} passed, {failed} failed')
    sys.exit(1 if failed else 0)
