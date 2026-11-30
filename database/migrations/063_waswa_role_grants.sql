-- Migration 063: Waswa permissions held through roles, not role names
-- Description: Until now Waswa granted its three permissions to any account
-- whose role was NAMED super_admin/system/admin/sysadmin (on a non-customer
-- account), whatever the role's grants said, and let anyone with staff
-- knowledge read every client's fleet. From this release (endpoints/
-- waswa_answers.caller) only platform admins hold them implicitly; everyone
-- else holds what their role grants, and only on a 3D Services account.
--
-- This migration:
--   1. adds waswa.fleet_all_clients (read any client's fleet through Waswa);
--   2. makes sure the three existing waswa.* permissions exist (migration 041
--      / seed_waswa_permissions.py), in case that seed never ran here;
--   3. grants all four to the platform roles super_admin, admin and
--      Super-Admin (account_root 'engine'), the roles 3D Services chose for
--      company-wide access.
--
-- Granting to 'admin' is safe although customer organisations' admins share
-- that role: caller() drops every waswa.* permission from a customer account.
--
-- Only adds rows. Safe to run more than once. Run it BEFORE deploying the
-- code: the old code strips waswa.* from customer accounts too, and already
-- gives super_admin and internal admins this access (Super-Admin gains it).

INSERT INTO dll_permissions (permission_uid, permission_name,
                             permission_description, permission_module,
                             account_root, created_by)
SELECT v.uid, v.name, v.description, 'waswa', 'engine', 'migration_063'
  FROM (VALUES
    ('perm_waswa_staff_knowledge', 'waswa.staff_knowledge',
     'Waswa may answer this person from staff-only documents and corrections'),
    ('perm_waswa_review', 'waswa.review',
     'Open the Waswa AI Console: conversations, review queue, write corrections, upload documents'),
    ('perm_waswa_approve', 'waswa.approve',
     'Approve or reject Waswa corrections and documents; remove, restore and edit documents'),
    ('perm_waswa_fleet_all_clients', 'waswa.fleet_all_clients',
     'Ask Waswa about any client''s fleet, not only your own account''s (internal staff only)')
  ) AS v(uid, name, description)
 WHERE NOT EXISTS (
       SELECT 1 FROM dll_permissions p
        WHERE p.permission_name = v.name
          AND (p.is_deleted = FALSE OR p.is_deleted IS NULL));

INSERT INTO dll_role_permissions (role_uid, permission_uid, assigned_by)
SELECT r.role_uid, p.permission_uid, 'migration_063'
  FROM dll_roles r
  JOIN dll_permissions p
    ON p.permission_name IN ('waswa.staff_knowledge', 'waswa.review',
                             'waswa.approve', 'waswa.fleet_all_clients')
   AND (p.is_deleted = FALSE OR p.is_deleted IS NULL)
 WHERE r.role_name IN ('super_admin', 'admin', 'Super-Admin')
   AND r.account_root = 'engine'
   AND (r.is_deleted = FALSE OR r.is_deleted IS NULL)
ON CONFLICT (role_uid, permission_uid) DO NOTHING;
