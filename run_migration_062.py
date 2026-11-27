#!/usr/bin/env python3
"""Run database migration 062 - created_at on dll_payment_logs.

Adds a nullable created_at (default now() for new rows). Existing rows keep
NULL. Changes no existing value. Safe to run again.

Until it runs, purchases are still expired by payment_date: anything pending
from an earlier day shows as not completed.
"""

import psycopg2
from config import DB_LINK


def run_migration():
    conn = None
    try:
        print("Connecting to database...")
        conn = psycopg2.connect(DB_LINK)
        cur = conn.cursor()
        with open('database/migrations/062_payment_log_created_at.sql', 'r',
                  encoding='utf-8') as handle:
            cur.execute(handle.read())
        conn.commit()
        print("Migration 062 applied.\n")

        cur.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = 'dll_payment_logs' AND column_name = 'created_at'")
        row = cur.fetchone()
        print(f"   {'ok   ' if row else 'CHECK'} dll_payment_logs.created_at"
              f" (default {row[0] if row else '-'})")
        cur.close()
    except Exception as error:
        if conn:
            conn.rollback()
        print(f"Migration 062 failed: {error}")
        raise
    finally:
        if conn:
            conn.close()


if __name__ == '__main__':
    run_migration()
