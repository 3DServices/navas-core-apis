#!/usr/bin/env python3
"""
restore_stranded_rule_tags.py -- put back alert-rule vehicle tags that never
reached the vehicle register.

The attach/remove routes used to write only the Postgres copy of
dll_device_basic_data (see the note above _RULES_OF in endpoints/devices.py),
which the alert engine does not read: the engine reads the Cassandra register.
Tags made then are still in the copy, counted in the rule's device_count, and
shown nowhere the engine looks -- so those rules never fired for those
vehicles. Since "no vehicles" now means "all the client's vehicles"
(alert_engine.all_vehicle_rules), leaving them stranded would also make those
rules cover every vehicle instead of the ones chosen.

A tag is restored only when ALL of these hold:
  - the rule still exists;
  - the vehicle is in the register;
  - the vehicle's client in the REGISTER is the rule owner's client
    (client_root), so no rule is attached across clients;
  - the register does not already have it.

Default is a dry run: it prints what it would restore and writes nothing.
--apply writes the register (the copy is left as it is: it already has
them), then sets each rule's device_count -- shown on the rule's card, "All
devices" at 0 -- to the number of register vehicles carrying it, where the
two differ (tags skipped above are counted in the old figure).

Run:  python scripts/restore_stranded_rule_tags.py            (dry run)
      python scripts/restore_stranded_rule_tags.py --apply
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402
from flask import Flask  # noqa: E402

from config import DB_LINK  # noqa: E402
from endpoints.owner_root import client_root  # noqa: E402


def _ids(raw):
    if isinstance(raw, (list, tuple)):
        return [str(e) for e in raw]
    try:
        value = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    return [str(e) for e in value] if isinstance(value, list) else []


def plan(cur, session):
    """[(imei, vehicle name, rule uid, rule name, action, why)]."""
    cur.execute("SELECT event_local_uid, event_display_name, owner_org_uid "
                "FROM dll_device_events")
    rules = {str(uid): (name, owner) for uid, name, owner in cur.fetchall()}
    cur.execute("SELECT device_imei, events_attached FROM dll_device_basic_data "
                "WHERE events_attached IS NOT NULL AND events_attached NOT IN ('', '[]')")
    copy = [(str(imei), _ids(raw)) for imei, raw in cur.fetchall()]

    read = session.prepare("SELECT device_name, device_client, events_attached "
                           "FROM dll_device_basic_data WHERE device_imei = ?")
    out = []
    for imei, tags in copy:
        row = session.execute(read, (imei,)).one()
        for uid in tags:
            rule = rules.get(uid)
            name = row.device_name if row is not None else imei
            if rule is None:
                out.append((imei, name, uid, '-', 'skip', 'rule no longer exists'))
                continue
            if row is None:
                out.append((imei, name, uid, rule[0], 'skip', 'vehicle not in the register'))
                continue
            vehicle_client = str(row.device_client or '').strip()
            rule_client = client_root(cur, rule[1]) if rule[1] else ''
            if not vehicle_client or vehicle_client != rule_client:
                out.append((imei, name, uid, rule[0], 'skip',
                            'vehicle belongs to another client than the rule'))
                continue
            if uid in _ids(row.events_attached):
                out.append((imei, name, uid, rule[0], 'skip', 'already in the register'))
                continue
            out.append((imei, name, uid, rule[0], 'restore', ''))
    return out


def count_fixes(cur, session, steps):
    """[(rule uid, rule name, stored device_count, vehicles in the register
    after the restore)] for rules whose stored count would be wrong. The
    console shows device_count on the rule's card ("All devices" at 0), so it
    must match what the alert engine reads."""
    rows = session.execute("SELECT device_imei, events_attached FROM dll_device_basic_data")
    count = {}
    for row in rows:
        for uid in set(_ids(row.events_attached)):
            count[uid] = count.get(uid, 0) + 1
    for imei, _, uid, _, action, _ in steps:
        if action == 'restore':
            count[uid] = count.get(uid, 0) + 1
    cur.execute("SELECT event_local_uid, event_display_name, device_count FROM dll_device_events")
    out = []
    for uid, name, stored in cur.fetchall():
        try:
            stored_n = int(stored or 0)
        except (TypeError, ValueError):
            stored_n = -1
        if stored_n != count.get(str(uid), 0):
            out.append((str(uid), name, stored, count.get(str(uid), 0)))
    return out


def apply(session, steps):
    read = session.prepare("SELECT events_attached FROM dll_device_basic_data "
                           "WHERE device_imei = ?")
    write = session.prepare("UPDATE dll_device_basic_data SET events_attached = ? "
                            "WHERE device_imei = ?")
    done = 0
    for imei, _, uid, _, action, _ in steps:
        if action != 'restore':
            continue
        row = session.execute(read, (imei,)).one()
        current = _ids(row.events_attached) if row is not None else None
        if current is None or uid in current:
            continue    # changed since the plan was made: leave it
        session.execute(write, (json.dumps(current + [uid]), imei))
        done += 1
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='write the register (default: dry run)')
    args = ap.parse_args()

    app = Flask(__name__)
    app.config['db_link'] = DB_LINK
    with app.app_context():
        from endpoints.devices import get_cassandra_session
        session = get_cassandra_session()
        if session is None:
            print('vehicle register unavailable')
            return 1
        conn = psycopg2.connect(DB_LINK, connect_timeout=20)
        conn.set_session(readonly=True)
        try:
            with conn.cursor() as cur:
                steps = plan(cur, session)
                counts = count_fixes(cur, session, steps)
        finally:
            conn.rollback()
            conn.close()

        for imei, name, uid, rule_name, action, why in steps:
            print('%-8s %-22s %-17s rule %-30s %s' % (
                action, str(name)[:22], imei, str(rule_name)[:30], why))
        todo = sum(1 for s in steps if s[4] == 'restore')
        print('\n%d tag(s) to restore, %d skipped.' % (todo, len(steps) - todo))
        print('\nRule device counts to correct (shown on the rule card):')
        for uid, name, stored, actual in counts:
            print('  %-30s %s -> %d' % (str(name)[:30], stored, actual))
        if not counts:
            print('  none')
        if not args.apply:
            print('\nDry run: nothing was written. Run with --apply to restore.')
            return 0
        print('Restored %d tag(s) in the vehicle register.' % apply(session, steps))
        conn = psycopg2.connect(DB_LINK, connect_timeout=20)
        try:
            with conn.cursor() as cur:
                for uid, _, _, actual in counts:
                    cur.execute("UPDATE dll_device_events SET device_count = %s "
                                "WHERE event_local_uid = %s", (str(actual), uid))
            conn.commit()
        finally:
            conn.close()
        print('Corrected %d rule device count(s).' % len(counts))
    return 0


if __name__ == '__main__':
    sys.exit(main())
