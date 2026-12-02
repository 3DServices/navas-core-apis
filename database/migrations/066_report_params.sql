-- Migration 066: keep the settings a report was made with
-- Description:
--   Reports are built in the browser and logged to
--   dll_reports_downloadable_files so they appear in Previous Reports. Only
--   the type and format were kept, so "Re-download" could not know what the
--   report covered and rebuilt it for ALL vehicles over 90 days -- dropping
--   the chosen vehicles, dates, speed limit, drivers and summary columns --
--   while saying "re-downloaded successfully".
--
--   report_params holds the request as it was made (vehicles, dates, format,
--   speed limit, drivers, summary columns), so a re-download repeats exactly
--   that. Rows logged before this keep NULL: their settings are unknown, and
--   the console says so instead of guessing.
--
-- Only adds. Safe to run more than once. Run it BEFORE deploying the code.

ALTER TABLE dll_reports_downloadable_files
    ADD COLUMN IF NOT EXISTS report_params JSONB;
