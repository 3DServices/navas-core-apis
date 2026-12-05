-- 069_waswa_admin_self_approval.sql
--
-- Administrators approve their own Waswa corrections (business decision,
-- 5 Dec 2026). Until now trg_waswa_no_self_approval refused any approval by a
-- correction's author, whoever they were.
--
-- The guard stays in the database. An author's approval is accepted only when
-- the row says so explicitly (self_approved = TRUE), which the API sets only
-- for an administrator. Anything else that writes an author's approval is
-- still refused, and every self-approval stays visible in the table.
--
-- Safe to run more than once.

ALTER TABLE dll_waswa_answer_approvals
    ADD COLUMN IF NOT EXISTS self_approved BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN dll_waswa_answer_approvals.self_approved IS
    'TRUE when the author approved their own correction. Only administrators '
    'may; the API decides who is one.';

CREATE OR REPLACE FUNCTION waswa_no_self_approval() RETURNS trigger AS $$
DECLARE
    author VARCHAR(100);
BEGIN
    SELECT authored_by INTO author FROM dll_waswa_answers
     WHERE answer_uid = NEW.answer_uid;
    IF author IS NOT NULL AND author = NEW.approver_account_uid
       AND NOT NEW.self_approved THEN
        RAISE EXCEPTION 'The author of a correction cannot approve it'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
