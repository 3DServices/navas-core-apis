#!/usr/bin/env python3
"""Run database migration 065 - Default resources.

Gives every client a Default resource and tags every existing user of a
client to it with 'manage', so nobody loses access when strict resource
tagging goes live.
"""
import psycopg2
from config import DB_LINK


def run_migration():
    conn = None
    try:
        print("Connecting to database...")
        conn = psycopg2.connect(DB_LINK)
        cur = conn.cursor()
        with open('database/migrations/065_default_resources.sql', 'r',
                  encoding='utf-8') as handle:
            cur.execute(handle.read())
        conn.commit()
        print("Migration 065 applied.\n")

        cur.execute("SELECT COUNT(*) FROM dll_client_accounts "
                    "WHERE is_deleted IS NULL OR is_deleted = FALSE")
        clients = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM dll_resources WHERE is_default AND NOT is_deleted")
        defaults = cur.fetchone()[0]
        print(f"   {'ok   ' if defaults >= clients else 'CHECK'} {defaults} Default "
              f"resource(s) for {clients} client(s)")

        cur.execute(
            "SELECT COUNT(*) FROM dll_access_relay u JOIN dll_client_accounts c "
            "ON c.client_uid = u.account_root WHERE NOT EXISTS (SELECT 1 FROM dll_object_access a "
            "JOIN dll_resources r ON r.resource_uid = a.object_uid AND r.is_default AND NOT r.is_deleted "
            "WHERE a.subject_uid = u.account_uid AND a.object_type = 'resource' AND NOT a.is_deleted)")
        untagged = cur.fetchone()[0]
        print(f"   {'ok   ' if untagged == 0 else 'CHECK'} client users not tagged to their "
              f"Default resource: {untagged}")

        print("\nRestart the API so it treats Default resources as the home of every element.")
        cur.close()
    except Exception as error:
        if conn:
            conn.rollback()
        print(f"[FATAL] Migration 065 failed: {error}")
        raise
    finally:
        if conn:
            conn.close()


if __name__ == '__main__':
    run_migration()
