#!/usr/bin/env python3
"""Run database migration 063 - Waswa permissions held through roles.

Adds waswa.fleet_all_clients and grants all four waswa.* permissions to the
platform roles super_admin, admin and Super-Admin. Only adds rows. Safe to run
again, and safe to run before the code that reads it is deployed.

Run it BEFORE deploying the matching code: until it runs, internal admins and
Super-Admins lose the Waswa console and all-client fleet questions (platform
super_admin / system accounts keep them regardless).
"""

import psycopg2
from config import DB_LINK


def run_migration():
    conn = None
    try:
        print("Connecting to database...")
        conn = psycopg2.connect(DB_LINK)
        cur = conn.cursor()
        with open('database/migrations/063_waswa_role_grants.sql', 'r',
                  encoding='utf-8') as handle:
            cur.execute(handle.read())
        conn.commit()
        print("Migration 063 applied.\n")

        cur.execute(
            "SELECT r.role_name, p.permission_name "
            "FROM dll_role_permissions rp "
            "JOIN dll_roles r USING (role_uid) "
            "JOIN dll_permissions p USING (permission_uid) "
            "WHERE p.permission_name LIKE 'waswa.%' ORDER BY 1, 2")
        for role, permission in cur.fetchall():
            print(f"   ok    {role:<14} {permission}")
        cur.close()
    except Exception as error:
        if conn:
            conn.rollback()
        print(f"Migration 063 failed: {error}")
        raise
    finally:
        if conn:
            conn.close()


if __name__ == '__main__':
    run_migration()
