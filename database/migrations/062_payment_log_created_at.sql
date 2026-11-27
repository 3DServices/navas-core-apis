-- Migration 062: when a token purchase was started
-- Description: dll_payment_logs.payment_date holds only a date, so a purchase
-- still 'pending' could not be told apart from one whose PIN prompt was never
-- approved. created_at records the moment the prompt was sent; purchases still
-- pending PAYMENT_PENDING_TIMEOUT_MINUTES later are marked 'expired' by
-- endpoints/finance.py (a late webhook still flips them to 'successful').
--
-- Existing rows keep created_at NULL: they are judged by payment_date alone.
-- The default is set after the column is added, so existing rows are not
-- stamped with the time this migration ran. Changes no existing value.
-- Safe to run again.

ALTER TABLE dll_payment_logs ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ;
ALTER TABLE dll_payment_logs ALTER COLUMN created_at SET DEFAULT now();
