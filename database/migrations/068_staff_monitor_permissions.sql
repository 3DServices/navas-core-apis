-- Migration 068: permissions for staff monitoring of clients' drivers and fuel
-- Description:
--   The CMS's Driver & Fuel Monitor (staff_monitor.py) lets 3D Services staff
--   see every client's drivers and fuel refills, and an alert feed of refills,
--   confirmed fuel losses, voided refills and expiring permits. It is
--   read-only and never shown to customer logins.
--
--     drivers.monitor  every client's drivers: all their details, photo,
--                      vehicle and scorecard
--     fuel.monitor     every client's fuel refills: receipts, review state,
--                      losses and totals
--
--   Either one opens the overview and the alerts (each shows only its own
--   kind of alert). Platform admins need neither. Give them to staff roles
--   in the CMS (RBAC > Permission Sets).
--
-- Adds two catalogue rows only. Safe to run more than once.

BEGIN;

INSERT INTO dll_permissions (permission_uid, permission_name, permission_description, permission_module, account_root, created_by)
VALUES
    ('perm_drivers_monitor', 'drivers.monitor',
     'See every client''s drivers (all details and photos), vehicles and scorecards, and driver alerts',
     'drivers', 'engine', 'system'),
    ('perm_fuel_monitor', 'fuel.monitor',
     'See every client''s fuel refills, receipts, reviews and losses, and fuel alerts',
     'Fuel Triple-Audit Hub', 'engine', 'system')
ON CONFLICT (permission_uid) DO NOTHING;

COMMIT;
