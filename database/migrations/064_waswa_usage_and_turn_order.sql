-- Migration 064: Waswa token usage per answer, and one row per turn
-- Description:
--   1. prompt_tokens / completion_tokens on dll_waswa_messages: what the model
--      used to produce an assistant turn (summed over every model call in the
--      turn). /assistant/chat reads them for its daily token budgets
--      (WASWA_DAILY_TOKENS_PER_ACCOUNT, WASWA_DAILY_TOKENS_TOTAL). Existing
--      rows keep NULL and count as zero.
--   2. A unique (conversation_uid, turn_index): two turns written at once used
--      to get the same index (MAX+1 with no lock), leaving history order
--      undefined. The data API now locks the conversation while it numbers a
--      turn; this makes the database refuse a duplicate if anything else
--      writes one. Not created if duplicates already exist (it says so):
--      none did when this was written.
--   3. An index for the per-account rate limit (user turns per account, by
--      time) -- on conversations, which carry the account.
--
-- Only adds. Safe to run more than once. Run it BEFORE deploying the code
-- that writes the token columns.

ALTER TABLE dll_waswa_messages ADD COLUMN IF NOT EXISTS prompt_tokens INTEGER;
ALTER TABLE dll_waswa_messages ADD COLUMN IF NOT EXISTS completion_tokens INTEGER;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM dll_waswa_messages
                GROUP BY conversation_uid, turn_index HAVING COUNT(*) > 1) THEN
        RAISE NOTICE 'dll_waswa_messages has duplicate turn numbers; '
                     'uq_waswa_msg_turn NOT created. Fix them, then run again.';
    ELSE
        CREATE UNIQUE INDEX IF NOT EXISTS uq_waswa_msg_turn
            ON dll_waswa_messages (conversation_uid, turn_index);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_waswa_conv_account
    ON dll_waswa_conversations (account_uid);
