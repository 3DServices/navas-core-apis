#!/usr/bin/env python3
"""
clean_deleted_geofences.py -- remove geofences that no longer exist from
vehicle attachments and from entry/exit alert rules.

Deleting a geofence never cleaned up after it (geozones.DeleteGeoZoneData
compared a JSON list with one id, so it never matched; fixed alongside this).
The deleted geofence stayed attached to its vehicles -- shown as "0 zones"
and impossible to detach -- and in its alert rules, which then watched
nothing and could never fire.

For every geofence id found in dll_geozone_attachments or in a
geofence_breach rule that is NOT in dll_geozones, this removes it.
Rules left with no geofence at all are listed, not deleted: choosing a
geofence for them (or deleting them) is the owner's call.

Default is a dry run: it prints what it would change and writes nothing.

Run:  python scripts/clean_deleted_geofences.py            (dry run)
      python scripts/clean_deleted_geofences.py --apply
"""

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import psycopg2  # noqa: E402

from config import DB_LINK  # noqa: E402
from endpoints.geozones import _zone_list  # noqa: E402


def plan(cur):
    cur.execute("SELECT geozone_uid FROM dll_geozones")
    existing = {str(r[0]) for r in cur.fetchall()}

    vehicles = []
    cur.execute("SELECT device_imei, attached_geozones FROM dll_geozone_attachments")
    for imei, raw in cur.fetchall():
        zones = _zone_list(raw)
        gone = [z for z in zones if z not in existing]
        if gone:
            vehicles.append((str(imei), zones, [z for z in zones if z in existing], gone))

    rules = []
    cur.execute("SELECT event_local_uid, event_display_name, event_condition_value "
                "FROM dll_device_events WHERE LOWER(event_condition) = 'geofence_breach'")
    for uid, name, raw in cur.fetchall():
        try:
            config = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if not isinstance(config, dict) or not isinstance(config.get('zones'), list):
            continue
        zones = [str(z) for z in config['zones']]
        gone = [z for z in zones if z not in existing]
        if gone:
            rules.append((str(uid), name, config, [z for z in zones if z in existing], gone))
    return vehicles, rules


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='write the changes (default: dry run)')
    args = ap.parse_args()

    conn = psycopg2.connect(DB_LINK, connect_timeout=20)
    try:
        with conn.cursor() as cur:
            vehicles, rules = plan(cur)
            print('Vehicle attachments to deleted geofences:')
            for imei, _, keep, gone in vehicles:
                print('  %-18s remove %d, keep %d' % (imei, len(gone), len(keep)))
            print('  none' if not vehicles else '')
            print('Alert rules naming deleted geofences:')
            for uid, name, _, keep, gone in rules:
                print('  %-30s remove %d, keep %d%s' % (
                    str(name)[:30], len(gone), len(keep),
                    '   <- no geofence left: choose one or delete the rule' if not keep else ''))
            print('  none' if not rules else '')
            links = sum(len(v[3]) for v in vehicles)
            refs = sum(len(r[4]) for r in rules)
            print('\n%d attachment link(s) on %d vehicle(s), %d rule reference(s) on %d rule(s).'
                  % (links, len(vehicles), refs, len(rules)))
            if not args.apply:
                print('Dry run: nothing was written. Run with --apply to clean up.')
                conn.rollback()
                return 0
            for imei, _, keep, _ in vehicles:
                cur.execute("UPDATE dll_geozone_attachments SET attached_geozones=%s "
                            "WHERE device_imei=%s", (json.dumps(keep), imei))
            for uid, _, config, keep, _ in rules:
                config['zones'] = keep
                cur.execute("UPDATE dll_device_events SET event_condition_value=%s "
                            "WHERE event_local_uid=%s", (json.dumps(config), uid))
        conn.commit()
        print('Cleaned %d vehicle(s) and %d rule(s).' % (len(vehicles), len(rules)))
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
