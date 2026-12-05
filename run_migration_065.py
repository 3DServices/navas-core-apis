#!/usr/bin/env python3
"""Run database migration 065 - invoice requests.

Creates dll_invoice_requests and its indexes. Only adds. Safe to run again.
Run it BEFORE deploying endpoints/invoice_requests.py.
"""

import psycopg2
from config import DB_LINK


def run_migration():
    conn = None
    try:
        print("Connecting to database...")
        conn = psycopg2.connect(DB_LINK)
        cur = conn.cursor()
        with open('database/migrations/065_invoice_requests.sql', 'r',
                  encoding='utf-8') as handle:
            cur.execute(handle.read())
        conn.commit()
        print("Migration 065 applied.\n")
        cur.execute("SELECT to_regclass('dll_invoice_requests')")
        print("   table:", cur.fetchone()[0] or "NOT created")
        cur.close()
    except Exception as error:
        if conn:
            conn.rollback()
        print(f"Migration 065 failed: {error}")
        raise
    finally:
        if conn:
            conn.close()


if __name__ == '__main__':
    run_migration()
