#!/usr/bin/env python3
"""
test_report_params.py -- a logged report keeps the settings it was made with.

"Re-download" in the console used to rebuild a report for all vehicles over
90 days, because only the type and format were kept. The log route now takes
the request as made (clean_report_params), refuses a malformed one, and the
list returns it so the console can repeat exactly that report. Older consoles
that send no params still log (params NULL = settings unknown).

No database: psycopg2.connect is faked and the SQL parameters are read.

Run:  python tests/test_report_params.py      (or with pytest)
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from endpoints import data as d  # noqa: E402

FULL = {'format': 'pdf', 'start_date': '01-11-2026', 'end_date': '07-11-2026',
        'report_devices': ['862846042593213', '867556044728460'], 'speed_limit': 80}


def test_a_full_request_is_kept_as_made():
    params, error = d.clean_report_params(dict(FULL))
    assert error is None and params == FULL


def test_driver_and_summary_settings_are_kept():
    params, error = d.clean_report_params({
        'format': 'summary', 'start_date': '01-11-2026', 'end_date': '30-11-2026',
        'report_devices': ['1'], 'report_drivers': ['DRV-1'],
        'summary_config': {'sections': {'cover': True, 'statistics': False, 'detail': True},
                           'columns': ['distance', 'max_speed'], 'groupName': 'North'}})
    assert error is None
    assert params['report_drivers'] == ['DRV-1']
    assert params['summary_config'] == {
        'sections': {'cover': True, 'statistics': False, 'detail': True},
        'columns': ['distance', 'max_speed'], 'groupName': 'North'}


def test_no_params_is_allowed_and_means_unknown():
    assert d.clean_report_params(None) == (None, None)


def test_malformed_params_are_refused():
    bad = [
        'not an object',
        dict(FULL, format='csv'),
        dict(FULL, start_date='2026-11-01'),
        dict(FULL, report_devices='862846042593213'),
        dict(FULL, report_devices=[123]),
        dict(FULL, speed_limit=0),
        dict(FULL, speed_limit=301),
        dict(FULL, speed_limit='fast'),
        dict(FULL, summary_config={'columns': 'distance'}),
        dict(FULL, report_devices=['x'] * 2001),
    ]
    for raw in bad:
        params, error = d.clean_report_params(raw)
        assert params is None and error, raw


class _Cursor:
    def __init__(self, log, rows=()):
        self.log, self.rows, self.rowcount = log, list(rows), len(rows)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append((' '.join(sql.split()), params))

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, log, rows=()):
        self.log, self.rows = log, rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cursor(self.log, self.rows)


def _call(method, url, body=None, rows=()):
    log, saved = [], d.psycopg2.connect
    d.psycopg2.connect = lambda dsn: _Conn(log, rows)
    app = Flask(__name__)
    app.config['db_link'] = 'fake'
    app.register_blueprint(d.data_stream)
    try:
        client = app.test_client()
        resp = client.post(url, json=body) if method == 'POST' else client.get(url)
    finally:
        d.psycopg2.connect = saved
    return resp, log


def test_the_log_route_stores_the_params():
    resp, log = _call('POST', '/data-stream/reports/log-download', {'data': {
        'report_caller': 'LOGIN-123', 'report_type': 'overspeeding', 'format': 'pdf',
        'params': FULL}})
    assert resp.status_code == 200, resp.get_json()
    sql, params = log[0]
    assert 'report_params' in sql
    assert json.loads(params[-1]) == FULL


def test_an_older_console_without_params_still_logs():
    resp, log = _call('POST', '/data-stream/reports/log-download', {'data': {
        'report_caller': 'LOGIN-123', 'report_type': 'trips', 'format': 'excel'}})
    assert resp.status_code == 200 and log[0][1][-1] is None


def test_malformed_params_are_refused_by_the_route():
    resp, log = _call('POST', '/data-stream/reports/log-download', {'data': {
        'report_caller': 'LOGIN-123', 'report_type': 'trips', 'format': 'pdf',
        'params': dict(FULL, start_date='yesterday')}})
    assert resp.status_code == 400 and log == []


def test_the_list_returns_each_reports_params():
    rows = [('R-1', 'client-download-pdf', 'completed', '01-12-2026_10:00:00AM',
             'OVERSPEEDING', FULL),
            ('R-0', 'client-download-excel', 'completed', '30-11-2026_09:00:00AM',
             'TRIPS', None)]
    resp, _ = _call('GET', '/data-stream/reports/LOGIN-123/trips', rows=rows)
    out = resp.get_json()['data']
    assert out[0]['report_params'] == FULL and out[0]['file_request_uid'] == 'R-1'
    assert out[0]['file_link'] == 'client-download-pdf' and out[0]['report_type'] == 'OVERSPEEDING'
    assert out[1]['report_params'] is None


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
