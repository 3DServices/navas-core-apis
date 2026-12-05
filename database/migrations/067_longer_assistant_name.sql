-- Migration 067: let the assistant's name be up to 35 characters
-- Description:
--   Clients name their assistant on the console's Branding page. The limit
--   was 24 characters; it is now 35, spaces included (branding_rules.NAME_MAX
--   and the check in assistant.py). The column was VARCHAR(24), so a longer
--   name would fail to save.
--
--   Widening a VARCHAR is a catalogue change only: no rows are rewritten and
--   existing names are kept as they are.
--
-- Safe to run more than once. Run it BEFORE deploying the code.

ALTER TABLE dll_client_branding
    ALTER COLUMN assistant_name TYPE VARCHAR(35);
