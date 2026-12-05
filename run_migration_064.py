#!/usr/bin/env python3
"""Run database migration 064 - Waswa token usage and turn order.

Adds prompt_tokens / completion_tokens to dll_waswa_messages, a unique
(conversation_uid, turn_index) and an account index on conversations. Only
adds. Safe to run again. Run it BEFORE deploying the matching code.
"""

import psycopg2
from config import DB_LINK


def run_migration():
    conn = None
    try:
        print("Connecting to database...")
        conn = psycopg2.connect(DB_LINK)
        cur = conn.cursor()
        with open('database/migrations/064_waswa_usage_and_turn_order.sql', 'r',
                  encoding='utf-8') as handle:
            cur.execute(handle.read())
        conn.commit()
        print("Migration 064 applied.\n")

        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'dll_waswa_messages' "
            "AND column_name IN ('prompt_tokens', 'completion_tokens')")
        print("   columns:", sorted(r[0] for r in cur.fetchall()))
        cur.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'uq_waswa_msg_turn'")
        print("   unique turn index:", "present" if cur.fetchone() else "NOT created (see notice)")
        for notice in conn.notices:
            print("   " + notice.strip())
        cur.close()
    except Exception as error:
        if conn:
            conn.rollback()
        print(f"Migration 064 failed: {error}")
        raise
    finally:
        if conn:
            conn.close()


if __name__ == '__main__':
    run_migration()
