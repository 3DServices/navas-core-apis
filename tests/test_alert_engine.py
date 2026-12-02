"""
test_alert_engine.py — the sweep for one unit, with its reads and writes
replaced by recorders.

alert_conditions decides; this checks that alert_engine.sweep_unit feeds it the
right facts, remembers what it said, and writes nothing on a dry run.

Run:  python -m unittest tests/test_alert_engine.py
"""

import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import endpoints.alert_engine as engine                       # noqa: E402

NOW = datetime(2026, 10, 29, 12, 0)


def fix(minute, speed=0, lat=0.0, io_uid=None):
    at = NOW + timedelta(minutes=minute)
    return {'at': at, 'at_utc': at - timedelta(hours=3), 'speed': speed,
            'lat': lat, 'lon': 32.5, 'io_uid': io_uid, 'data_idx': str(minute)}


def rule(uid, condition, config):
    return {'event_uid': uid, 'name': f'Rule {uid}', 'owner_uid': 'owner',
            'condition': condition, 'config': config, 'channels': ['in_app']}


UNIT = {'imei': '354002396040196', 'name': 'UBK 415T', 'client': 'c', 'events': []}


class SweepUnit(unittest.TestCase):

    def setUp(self):
        self.written, self.states, self.presence, self.cursors = [], [], [], []
        self.fixes, self.cursor = [], None
        self.remembered, self.known_presence = {}, {}
        self.heartbeat, self.source = None, None
        self.saved = {}
        for name in ('new_fixes', 'load_states', 'save_state', 'write_alert',
                     'load_presence', 'save_presence', 'save_cursor',
                     'last_heartbeat', 'ignition_source', 'attach_ignition'):
            self.saved[name] = getattr(engine, name)
        engine.new_fixes = lambda cur, s, imei, now: (self.fixes, self.cursor)
        engine.load_states = lambda cur, imei: self.remembered
        engine.save_state = lambda cur, r, imei, state, alerted: \
            self.states.append((r['event_uid'], state, alerted))
        engine.write_alert = lambda cur, r, unit, alert: \
            self.written.append((r['condition'], alert['trigger_value']))
        engine.load_presence = lambda cur, imei: self.known_presence
        engine.save_presence = lambda cur, imei, z, inside, ref: \
            self.presence.append((z, inside))
        engine.save_cursor = lambda cur, imei, c: self.cursors.append(c)
        engine.last_heartbeat = lambda s, stmt, imei: self.heartbeat
        engine.ignition_source = lambda s, imei: self.source

        def attach(session, fixes, source):
            for f in fixes:
                f['ignition'] = {'a': 'ON', 'b': 'OFF'}.get(f.get('io_uid'))
        engine.attach_ignition = attach

    def tearDown(self):
        for name, fn in self.saved.items():
            setattr(engine, name, fn)

    def summary(self):
        return {'units_no_new_positions': 0, 'units_without_ignition_input': 0,
                'first_seen': 0, 'alerts': 0, 'alerts_by_condition': {}}

    def sweep(self, rules, zones=None, live=True, paused=()):
        s = self.summary()
        engine.sweep_unit(None, None, UNIT, rules, zones or {}, NOW, live, s,
                          None, set(paused))
        return s

    def test_speeding_is_written_remembered_and_the_cursor_moves(self):
        self.fixes = [fix(0, 60), fix(1, 92)]
        self.cursor = self.fixes[-1]['at_utc']
        s = self.sweep([rule('r1', 'speed_threshold', {'limit': 80.0})])
        self.assertEqual(self.written, [('speed_threshold', 'Speeding at 92 km/h (limit 80 km/h)')])
        self.assertEqual(self.states, [('r1', {'over': True}, True)])
        self.assertEqual(self.cursors, [self.cursor])
        self.assertEqual((s['alerts'], s['alerts_by_condition']),
                         (1, {'speed_threshold': 1}))

    def test_dry_run_writes_nothing(self):
        self.fixes = [fix(0, 120)]
        self.cursor = self.fixes[-1]['at_utc']
        s = self.sweep([rule('r1', 'speed_threshold', {'limit': 80.0})], live=False)
        self.assertEqual(s['alerts'], 1)
        self.assertEqual((self.written, self.states, self.cursors), ([], [], []))

    def test_unchanged_state_is_not_rewritten(self):
        self.remembered = {'r1': {'condition': 'speed_threshold', 'state': {'over': True}}}
        self.fixes = [fix(0, 95)]
        self.sweep([rule('r1', 'speed_threshold', {'limit': 80.0})])
        self.assertEqual((self.written, self.states), ([], []))

    def test_state_from_another_condition_is_ignored(self):
        # The rule was edited from ignition to speed: start again.
        self.remembered = {'r1': {'condition': 'ignition_change',
                                  'state': '{"ignition": "ON"}'}}
        self.fixes = [fix(0, 50)]
        self.sweep([rule('r1', 'speed_threshold', {'limit': 80.0})])
        self.assertEqual(self.states, [('r1', {'over': False}, False)])

    def test_no_new_positions_is_counted_and_checks_nothing(self):
        s = self.sweep([rule('r1', 'speed_threshold', {'limit': 80.0})])
        self.assertEqual(s['units_no_new_positions'], 1)
        self.assertEqual((self.written, self.states, self.cursors), ([], [], []))

    def test_ignition_from_the_configured_input(self):
        self.source = 'io-239'
        self.remembered = {'r2': {'condition': 'ignition_change',
                                  'state': {'ignition': 'OFF'}}}
        self.fixes = [fix(0, io_uid='a'), fix(5, io_uid='b')]
        self.sweep([rule('r2', 'ignition_change', {'direction': 'both'})])
        self.assertEqual([w[1] for w in self.written],
                         ['Ignition on at 12:00', 'Ignition off at 12:05'])

    def test_no_ignition_input_is_not_guessed_from_speed(self):
        self.fixes = [fix(0, speed=40), fix(1, speed=0)]
        s = self.sweep([rule('r2', 'ignition_change', {'direction': 'both'})])
        self.assertEqual(s['units_without_ignition_input'], 1)
        self.assertEqual(self.written, [])

    def test_offline_reads_the_heartbeat_even_without_positions(self):
        self.heartbeat = NOW - timedelta(hours=2)
        self.remembered = {'r3': {'condition': 'device_offline', 'state': {'offline': False}}}
        s = self.sweep([rule('r3', 'device_offline', {'minutes': 30})])
        self.assertEqual(self.written, [('device_offline',
                                         'No report for 2 h (last at 29 Oct 10:00)')])
        # Offline needs no positions, so none were asked for.
        self.assertEqual(s['units_no_new_positions'], 0)

    def test_paused_unit_is_not_reported_offline(self):
        self.heartbeat = NOW - timedelta(hours=2)
        self.remembered = {'r3': {'condition': 'device_offline', 'state': {'offline': False}}}
        self.sweep([rule('r3', 'device_offline', {'minutes': 30})], paused=[UNIT['imei']])
        self.assertEqual(self.written, [])
        self.assertEqual(self.states, [('r3', {'offline': True}, False)])

    def test_geofence_entry_across_the_new_fixes(self):
        zones = {'z1': {'name': 'Depot',
                        'ring': [[32.0, 0.1], [33.0, 0.1], [33.0, 1.0], [32.0, 1.0]]}}
        self.known_presence = {'z1': {'is_inside': False}}
        self.fixes = [fix(0, lat=-0.5), fix(1, lat=0.5)]
        self.cursor = self.fixes[-1]['at_utc']
        self.sweep([rule('g1', 'geofence_breach', {'zones': ['z1'], 'breach_type': 'both'})],
                   zones=zones)
        self.assertEqual(self.written, [('geofence_breach', 'enter:Depot')])
        self.assertEqual(self.presence, [('z1', True)])

    def test_geofence_first_sighting_records_only(self):
        zones = {'z1': {'name': 'Depot',
                        'ring': [[32.0, 0.1], [33.0, 0.1], [33.0, 1.0], [32.0, 1.0]]}}
        self.fixes = [fix(0, lat=0.5)]
        s = self.sweep([rule('g1', 'geofence_breach', {'zones': ['z1'], 'breach_type': 'both'})],
                       zones=zones)
        self.assertEqual(self.written, [])
        self.assertEqual(self.presence, [('z1', True)])
        self.assertEqual(s['first_seen'], 1)


class FakeCursor(object):
    """Answers the rule query fuel_issue_alerts makes. client_root's lookup
    finds no login, so an owner resolves to itself ('o' -> client 'o')."""

    def __init__(self, rows):
        self.rows, self.sql = rows, []

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return None


class RootCursor(object):
    """client_root(cur, login) -> ROOTS[login]; unknown logins resolve to
    themselves."""

    ROOTS = {'login-a': 'client-a', 'login-b': 'client-b'}

    def execute(self, sql, params=None):
        self.uid = params[0]

    def fetchone(self):
        root = self.ROOTS.get(self.uid)
        return (root,) if root else None


class AllVehicleRules(unittest.TestCase):
    """A rule attached to no vehicle covers every vehicle of its owner's
    client ("Leave empty to apply to all devices"), and nothing beyond it."""

    def rules(self):
        return {
            'empty-a': dict(rule('empty-a', 'speed_threshold', {}), owner_uid='login-a'),
            'tagged-a': dict(rule('tagged-a', 'speed_threshold', {}), owner_uid='login-a'),
            'empty-b': dict(rule('empty-b', 'offline', {}), owner_uid='login-b'),
            'orphan': dict(rule('orphan', 'speed_threshold', {}), owner_uid='gone-login'),
            'permit': dict(rule('permit', 'driver_permit_expiry', {}), owner_uid='login-a'),
        }

    def units(self):
        return [dict(UNIT, imei='1', client='client-a', events=['tagged-a']),
                dict(UNIT, imei='2', client='client-a', events=[]),
                dict(UNIT, imei='3', client='client-b', events=[]),
                dict(UNIT, imei='4', client='', events=[])]

    def test_empty_rules_cover_their_own_clients_vehicles_only(self):
        rules, units = self.rules(), self.units()
        everyone = engine.all_vehicle_rules(RootCursor(), rules, units)
        self.assertEqual({c: [r['event_uid'] for r in rs] for c, rs in everyone.items()},
                         {'client-a': ['empty-a'], 'client-b': ['empty-b'],
                          'gone-login': ['orphan']})
        got = {u['imei']: [r['event_uid'] for r in engine.rules_for_unit(u, rules, everyone)]
               for u in units}
        self.assertEqual(got, {'1': ['tagged-a', 'empty-a'], '2': ['empty-a'],
                               '3': ['empty-b'], '4': []})

    def test_a_rule_attached_anywhere_is_not_an_all_vehicle_rule(self):
        rules = self.rules()
        units = self.units() + [dict(UNIT, imei='5', client='client-b', events=['empty-a'])]
        everyone = engine.all_vehicle_rules(RootCursor(), rules, units)
        self.assertNotIn('empty-a', [r['event_uid'] for r in everyone.get('client-a', [])])

    def test_driver_rules_are_never_spread_over_vehicles(self):
        everyone = engine.all_vehicle_rules(RootCursor(), self.rules(), self.units())
        self.assertNotIn('permit', [r['event_uid'] for rs in everyone.values() for r in rs])

    def test_a_rule_attached_and_for_everyone_is_checked_once(self):
        rules = self.rules()
        unit = dict(UNIT, client='client-a', events=['empty-a'])
        everyone = {'client-a': [rules['empty-a']]}
        self.assertEqual([r['event_uid'] for r in engine.rules_for_unit(unit, rules, everyone)],
                         ['empty-a'])


class GeofenceVehicles(unittest.TestCase):
    """A geofence rule watches, per zone, the vehicles ticked in it plus the
    vehicles attached to that zone; with none ticked, a zone with nothing
    attached watches every vehicle of the rule owner's client."""

    @staticmethod
    def geo(uid, zones):
        return dict(rule(uid, 'geofence_breach', {'zones': zones, 'breach_type': 'both'}),
                    owner_uid='login-a')

    def watched(self, unit, rules, zone_vehicles, tagged=()):
        clients = {uid: 'client-a' for uid in rules}
        got = engine.geofence_rules_for_unit(unit, rules, zone_vehicles, clients, set(tagged))
        return {r['event_uid']: r['config']['zones'] for r in got}

    def test_a_vehicle_attached_to_a_zone_is_watched_there_only(self):
        rules = {'g': self.geo('g', ['depot', 'site'])}
        unit = dict(UNIT, imei='1', client='client-a', events=[])
        self.assertEqual(self.watched(unit, rules, {'depot': {'1'}, 'site': {'2'}}),
                         {'g': ['depot']})

    def test_a_ticked_vehicle_is_watched_at_every_zone_of_the_rule(self):
        rules = {'g': self.geo('g', ['depot', 'site'])}
        unit = dict(UNIT, imei='1', client='client-a', events=['g'])
        self.assertEqual(self.watched(unit, rules, {'site': {'2'}}, tagged=['g']),
                         {'g': ['depot', 'site']})

    def test_ticked_rule_also_watches_attached_vehicles(self):
        rules = {'g': self.geo('g', ['depot'])}
        attached_only = dict(UNIT, imei='2', client='client-a', events=[])
        self.assertEqual(self.watched(attached_only, rules, {'depot': {'2'}}, tagged=['g']),
                         {'g': ['depot']})

    def test_with_none_ticked_a_zone_without_attachments_watches_everyone(self):
        rules = {'g': self.geo('g', ['depot', 'site'])}
        unit = dict(UNIT, imei='9', client='client-a', events=[])
        # depot has its own vehicles (not 9); site has none -> 9 is watched at site.
        self.assertEqual(self.watched(unit, rules, {'depot': {'1'}}), {'g': ['site']})

    def test_a_ticked_rule_does_not_fall_back_to_everyone(self):
        rules = {'g': self.geo('g', ['site'])}
        unit = dict(UNIT, imei='9', client='client-a', events=[])
        self.assertEqual(self.watched(unit, rules, {}, tagged=['g']), {})

    def test_attachment_and_everyone_never_reach_another_client(self):
        rules = {'g': self.geo('g', ['depot', 'site'])}
        other = dict(UNIT, imei='1', client='client-b', events=[])
        self.assertEqual(self.watched(other, rules, {'depot': {'1'}}), {})
        no_client = dict(UNIT, imei='1', client='', events=[])
        self.assertEqual(self.watched(no_client, rules, {'depot': {'1'}}), {})

    def test_geofence_rules_are_not_all_vehicle_rules(self):
        rules = {'g': self.geo('g', ['site'])}
        self.assertEqual(engine.all_vehicle_rules(RootCursor(), rules, []), {})

    def test_the_sweep_alerts_only_for_the_zones_chosen(self):
        rules = {'g': self.geo('g', ['depot', 'site'])}
        unit = dict(UNIT, imei='1', client='client-a', events=[])
        [only] = engine.geofence_rules_for_unit(unit, rules, {'depot': {'1'}, 'site': {'2'}},
                                                {'g': 'client-a'}, set())
        fix_ = {'at': NOW}
        crossings = [('depot', 'enter', fix_), ('site', 'enter', fix_)]
        names = {'depot': 'Depot', 'site': 'Site'}
        from endpoints import alert_conditions as ac
        self.assertEqual([a['trigger_value'] for a in ac.geofence_alerts(only['config'], crossings, names)],
                         ['enter:Depot'])
        # The original rule is not changed by the per-vehicle copy.
        self.assertEqual(rules['g']['config']['zones'], ['depot', 'site'])


class FuelIssueAlerts(unittest.TestCase):

    ISSUE = {'device_imei': UNIT['imei'], 'issued_at': '2026-10-28T09:00:00',
             'litres': 40.0, 'station_name': '', 'full_tank': True,
             'km_since_full': 320.0, 'litres_since_full': 40.0, 'voided': False,
             'flags': [{'code': 'over_capacity', 'kind': 'discrepancy',
                        'message': 'More litres than the tank holds.'}]}

    def setUp(self):
        import endpoints.devices as devices
        self.devices = devices
        self.saved = {n: getattr(engine, n)
                      for n in ('unit_with_rules', 'write_alert', 'load_units')}
        self.register_reads = 0

        def no_register():
            self.register_reads += 1
            return []
        engine.load_units = lambda session: no_register()
        self.saved_session = devices.get_cassandra_session
        self.written = []

        def write(cur, r, unit, alert, driver=None):
            self.written.append((r['condition'], unit['name'], alert['trigger_value']))
        engine.write_alert = write
        devices.get_cassandra_session = lambda: object()

    def tearDown(self):
        for name, fn in self.saved.items():
            setattr(engine, name, fn)
        self.devices.get_cassandra_session = self.saved_session

    @staticmethod
    def row(uid, condition, value):
        return {'event_local_uid': uid, 'event_display_name': uid,
                'owner_org_uid': 'o', 'event_condition': condition,
                'event_condition_value': value, 'notification_alert_method': ''}

    def test_both_fuel_rules_on_the_vehicle(self):
        engine.unit_with_rules = lambda s, imei: dict(UNIT, events=['f1', 'f2'])
        cur = FakeCursor([self.row('f1', 'fuel_issue_flagged', 'all'),
                          self.row('f2', 'high_fuel_consumption', 'profile')])
        sent = engine.fuel_issue_alerts(
            cur, self.ISSUE, {'baseline_km_per_l': 10, 'tolerance_pct': 20})
        self.assertEqual(sent, 2)
        self.assertEqual([w[0] for w in self.written],
                         ['fuel_issue_flagged', 'high_fuel_consumption'])
        # Only fuel rules are asked for.
        _, params = cur.sql[0]
        self.assertEqual(set(params[0]), {'fuel_issue_flagged', 'high_fuel_consumption'})

    def test_no_fuel_rules_at_all_reads_nothing_more(self):
        engine.unit_with_rules = lambda s, imei: dict(UNIT, events=[])
        cur = FakeCursor([])
        self.assertEqual(engine.fuel_issue_alerts(cur, self.ISSUE, None), 0)
        self.assertEqual(len(cur.sql), 1)
        self.assertEqual(self.register_reads, 0)

    def test_a_clients_fuel_rule_on_no_vehicle_covers_this_vehicle(self):
        # Owner 'o' resolves to client 'o' (FakeCursor finds no login).
        engine.unit_with_rules = lambda s, imei: dict(UNIT, client='o', events=[])
        cur = FakeCursor([self.row('f1', 'fuel_issue_flagged', 'all')])
        self.assertEqual(engine.fuel_issue_alerts(cur, self.ISSUE, None), 1)
        self.assertEqual(self.register_reads, 1)

    def test_a_fuel_rule_attached_to_another_vehicle_does_not_cover_this_one(self):
        engine.unit_with_rules = lambda s, imei: dict(UNIT, client='o', events=[])
        engine.load_units = lambda session: [dict(UNIT, imei='9', client='o', events=['f1'])]
        cur = FakeCursor([self.row('f1', 'fuel_issue_flagged', 'all')])
        self.assertEqual(engine.fuel_issue_alerts(cur, self.ISSUE, None), 0)

    def test_another_clients_fuel_rule_never_covers_this_vehicle(self):
        engine.unit_with_rules = lambda s, imei: dict(UNIT, client='someone-else', events=[])
        cur = FakeCursor([self.row('f1', 'fuel_issue_flagged', 'all')])
        self.assertEqual(engine.fuel_issue_alerts(cur, self.ISSUE, None), 0)
        self.assertEqual(self.register_reads, 0)

    def test_a_rule_saved_with_an_unreadable_value_is_skipped(self):
        engine.unit_with_rules = lambda s, imei: dict(UNIT, events=['f1'])
        cur = FakeCursor([self.row('f1', 'high_fuel_consumption', 'lots')])
        self.assertEqual(engine.fuel_issue_alerts(cur, self.ISSUE, None), 0)


if __name__ == '__main__':
    unittest.main()
