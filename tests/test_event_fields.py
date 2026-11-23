#!/usr/bin/env python3
"""
test_event_fields.py -- the event rule create and update bodies.

A body missing a field used to answer 500 with only the key name as the
message ("'event_condition_value'"), and both routes ran for anonymous callers
whenever AUTH_GATE_MODE was not "enforce".

What these tests hold the routes to:

  * every missing or too-short field is named in one 400
  * a trigger value sent as "value" is pointed at event_condition_value
  * the alert fields are optional; channels may be a list or comma text
  * create falls back to the signed-in account for event_owner_uid
  * an anonymous caller gets 401 and nothing is written

Run:
    python tests/test_event_fields.py
"""

import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
if 'endpoints' not in sys.modules:
    pkg = types.ModuleType('endpoints')
    pkg.__path__ = [os.path.join(ROOT, 'endpoints')]
    sys.modules['endpoints'] = pkg

PASS, FAIL = [], []


def check(name, got, want):
    (PASS if got == want else FAIL).append(
        name if got == want else '%s\n      got  %r\n      want %r'
        % (name, got, want))


PERMIT = {
    'event_name': 'Driver Permit Expiry',
    'event_description': "Notify administrators when a driver's permit is approaching expiry.",
    'event_condition': 'driver_permit_expiry',
    'event_condition_value': 30,
}


def test_fields(devices):
    f, problem = devices.event_fields({'data': dict(PERMIT)}, owner='ACC-1')
    check('1a a full body reads', problem, None)
    check('1b the number is text', f['event_condition_value'], '30')
    check('1c owner from the signed-in account', f['event_owner_uid'], 'ACC-1')
    check('1d alert fields default empty',
          (f['alert_email'], f['alert_phone_numbers'], f['alert_channels']), ('', '', '[]'))

    f, _ = devices.event_fields({'data': dict(PERMIT, event_owner_uid='CLIENT-9')}, owner='ACC-1')
    check('2a an owner in the body wins', f['event_owner_uid'], 'CLIENT-9')

    body = dict(PERMIT)
    del body['event_condition_value']
    body['value'] = 30
    _, problem = devices.event_fields({'data': body}, owner='ACC-1')
    check('3a value instead of event_condition_value is named',
          problem, 'Missing or too short: event_condition_value '
                   '(the trigger value goes in event_condition_value, not value).')

    _, problem = devices.event_fields({'data': {'event_name': 'ab', 'event_condition_value': None}}, owner='')
    check('3b every missing field in one message', problem,
          'Missing or too short: event_name, event_description, event_condition, '
          'event_condition_value, event_owner_uid.')

    _, problem = devices.event_fields({'data': dict(PERMIT)})
    check('3c update needs no owner', problem, None)

    check('4a no data', devices.event_fields({'name': 'x'})[1], 'Send the rule as {"data": {...}}.')
    check('4b no body', devices.event_fields(None)[1], 'Send the rule as {"data": {...}}.')

    f, _ = devices.event_fields({'data': dict(PERMIT, alert_channels='push, email')}, owner='ACC-1')
    check('5a channels as comma text', json.loads(f['alert_channels']), ['push', 'email'])
    f, _ = devices.event_fields({'data': dict(PERMIT, alert_channels=['sms'])}, owner='ACC-1')
    check('5b channels as a list', json.loads(f['alert_channels']), ['sms'])
    _, problem = devices.event_fields({'data': dict(PERMIT, alert_channels=5)}, owner='ACC-1')
    check('5c channels of another type refused', problem,
          'alert_channels must be a list, e.g. ["push", "email"].')


class Cursor(object):
    def __init__(self, log):
        self.log, self.rowcount = log, 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.log.append((sql.split()[0], params))


class Conn(object):
    def __init__(self):
        self.log = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return Cursor(self.log)


def call(devices, route, args, body, signed_in):
    from flask import Flask, g
    import endpoints.db_pool as db_pool
    import endpoints.globals as globals_
    conn = Conn()
    db_pool.connect = lambda *a, **k: conn
    # require_signed_in falls back to require_auth when access_guard set
    # nothing; no token means no account.
    globals_._extract_account_uid = lambda: None
    app = Flask('test_event_fields')
    with app.test_request_context(method='POST', json=body):
        if signed_in:
            g.current_user = {'account_uid': signed_in}
        response = getattr(devices, route)(*args)
    if isinstance(response, tuple):
        response = response[0]
    return json.loads(response.get_data(as_text=True)), conn.log


def test_routes(devices):
    body, log = call(devices, 'create_new_device_event', (), {'data': dict(PERMIT)}, 'ACC-1')
    check('6a create succeeds', body['status'], 'success')
    check('6b one insert', [op for op, _ in log], ['INSERT'])
    check('6c owner written', log[0][1][6], 'ACC-1')

    body, log = call(devices, 'create_new_device_event', (), {'data': dict(PERMIT)}, None)
    check('7a anonymous create refused', (body['status'], log), ('error', []))
    check('7b with the sign-in message', body['message'],
          'Authentication required. Provide Authorization header.')

    body, log = call(devices, 'update_event', ('EVT-1',), {'data': {'event_name': 'x'}}, 'ACC-1')
    check('8a update names what is missing', body['message'],
          'Missing or too short: event_name, event_description, event_condition, '
          'event_condition_value.')
    check('8b and writes nothing', log, [])

    body, log = call(devices, 'update_event', ('EVT-1',), {'data': dict(PERMIT)}, 'ACC-1')
    check('9a update succeeds', (body['status'], [op for op, _ in log]), ('success', ['UPDATE']))

    body, _ = call(devices, 'update_event', ('EVT-1',), {'data': dict(PERMIT)}, None)
    check('9b anonymous update refused', body['status'], 'error')


def main():
    import endpoints.devices as devices
    test_fields(devices)
    test_routes(devices)
    for name in PASS:
        print('  ok   ' + name)
    for name in FAIL:
        print('  FAIL ' + name)
    print('\n%d passed, %d failed' % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
