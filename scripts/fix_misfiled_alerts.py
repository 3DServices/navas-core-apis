#!/usr/bin/env python3
"""
fix_misfiled_alerts.py -- remove alerts filed under a client that does not
own the vehicle they are about.

An alert names a vehicle (device_imei). It belongs to the client that vehicle
was registered to when it fired. Rows filed under another client show that
client someone else's vehicle -- its name, a geofence it entered, its speed --
on their Alerts screen and in Waswa's answers. The writers no longer allow it
(alert_engine.write_alert, POST /notifications/log); this removes the rows
written before that.

A row is selected only when ALL of these hold:
  * it names a vehicle that is in the register (dll_device_basic_data);
  * the vehicle's client is not the row's owner;
  * the alert fired on or after the day the vehicle was activated for its
    current client -- an alert from before that may be the previous owner's
    real history, and is reported, never removed.

Every selected row is written to a backup file before anything is changed.
Without --apply nothing is changed.

    python scripts/fix_misfiled_alerts.py                      # report only
    python scripts/fix_misfiled_alerts.py --apply --backup F   # remove
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402
from flask import Flask  # noqa: E402

from config import DB_LINK  # noqa: E402


def register():
    from endpoints import waswa_fleet
    app = Flask(__name__)
    app.config['db_link'] = DB_LINK
    with app.app_context():
        session = waswa_fleet._cassandra()
        if session is None:
            raise SystemExit('the vehicle register (Cassandra) could not be reached')
        return {r.device_imei: (str(r.device_client or '').strip(), r.date_activated)
                for r in session.execute(
                    "SELECT device_imei, device_client, date_activated "
                    "FROM dll_device_basic_data")}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--backup', default=None,
                    help='where to write the selected rows (required with --apply)')
    args = ap.parse_args()
    if args.apply and not args.backup:
        raise SystemExit('--apply needs --backup <file>')

    units = register()
    conn = psycopg2.connect(DB_LINK)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT client_uid, client_name FROM dll_client_accounts")
            names = {r['client_uid']: r['client_name'] for r in cur.fetchall()}
            cur.execute("SELECT * FROM dll_event_notifications "
                        "WHERE COALESCE(device_imei, '') <> '' ORDER BY date_triggered")
            rows = cur.fetchall()
            selected, history = [], []
            for row in rows:
                unit = units.get(row['device_imei'])
                if not unit:
                    continue
                client, activated = unit
                if not client or client == row['owner_uid']:
                    continue
                after = activated is None or str(row['date_triggered'])[:10] >= str(activated)[:10]
                (selected if after else history).append((row, client))

            print('%d alert(s) name a vehicle; %d filed under another client after '
                  'the vehicle was registered to its own; %d older (left alone)'
                  % (len(rows), len(selected), len(history)))
            for row, client in selected:
                print('  %s  %-16s shown to %-18s vehicle belongs to %-18s %s' % (
                    row['notification_uid'][:8], row['device_name'][:16],
                    (names.get(row['owner_uid']) or row['owner_uid'])[:18],
                    (names.get(client) or client)[:18], str(row['date_triggered'])[:16]))
            for row, client in history:
                print('  (history, kept) %s %s' % (row['notification_uid'][:8], row['device_name']))

            if not args.apply or not selected:
                print('\nreport only; nothing changed.' if not args.apply else '\nnothing to remove.')
                conn.rollback()
                return 0

            with open(args.backup, 'w', encoding='utf-8') as handle:
                json.dump([dict(row, vehicle_client=client) for row, client in selected],
                          handle, indent=1, default=str)
            print('\nbacked up %d row(s) to %s' % (len(selected), args.backup))
            cur.execute("DELETE FROM dll_event_notifications WHERE notification_uid = ANY(%s)",
                        ([row['notification_uid'] for row, _ in selected],))
            print('removed %d row(s)' % cur.rowcount)
        conn.commit()
    finally:
        conn.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
