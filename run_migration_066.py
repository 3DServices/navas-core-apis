#!/usr/bin/env python3
"""Run database migration 066 - report settings for re-download.

Adds report_params (JSONB) to dll_reports_downloadable_files. Only adds.
Safe to run again. Run it BEFORE deploying the matching code.
"""

import psycopg2
from config import DB_LINK


def run_migration():
    conn = None
    try:
        print("Connecting to database...")
        conn = psycopg2.connect(DB_LINK)
        cur = conn.cursor()
        with open('database/migrations/066_report_params.sql', 'r', encoding='utf-8') as handle:
            cur.execute(handle.read())
        conn.commit()
        print("Migration 066 applied.\n")
        cur.execute("SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = 'dll_reports_downloadable_files' "
                    "AND column_name = 'report_params'")
        print("   report_params:", "present" if cur.fetchone() else "NOT created")
        cur.close()
    except Exception as error:
        if conn:
            conn.rollback()
        print(f"Migration 066 failed: {error}")
        raise
    finally:
        if conn:
            conn.close()


if __name__ == '__main__':
    run_migration()
