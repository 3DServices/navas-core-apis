-- 065_default_resources.sql
--
-- Applied to production as 046_default_resources.sql on 2026-10-02 and only
-- committed later, by which time 046-064 were taken on main and in the open
-- waswa-ai branch; hence the new number.
-- The rows it writes are still marked 'migration_046' so they match the ones
-- already in production. Re-running it there changes nothing.
--
-- Every client has a Default resource, and users only see what is in the
-- resources they are tagged to.
--
-- The Default resource is where everything of the client lives unless staff
-- put it in another resource: an element with no row in dll_resource_items is
-- in the client's Default resource. New geofences, groups and rules land there
-- with no change to the screens that create them.
--
-- Users are tagged to resources through dll_object_access (045). This
-- migration tags every existing user of every client to that client's Default
-- resource with 'manage', so nobody loses anything on the day it ships; staff
-- then narrow access in the CMS. New users are tagged the same way when they
-- are created (endpoints/resources.py tag_new_user).
--
-- The client's administrators still see every resource of their account.
--
-- Safe to run more than once.

ALTER TABLE dll_resources ADD COLUMN IF NOT EXISTS is_default BOOLEAN NOT NULL DEFAULT FALSE;

CREATE UNIQUE INDEX IF NOT EXISTS uq_resources_one_default
    ON dll_resources (account_root) WHERE is_default = TRUE AND is_deleted = FALSE;

-- A Default resource for every client that doesn't have one. Named "Default",
-- or "Default (all elements)" if the client already uses the name "Default".
INSERT INTO dll_resources (resource_uid, account_root, resource_name, resource_description,
                           created_by, is_default)
SELECT 'res_def_' || substr(md5(c.client_uid || clock_timestamp()::text), 1, 16),
       c.client_uid,
       CASE WHEN EXISTS (SELECT 1 FROM dll_resources x WHERE x.account_root = c.client_uid
                         AND x.is_deleted = FALSE AND LOWER(x.resource_name) = 'default')
            THEN 'Default (all elements)' ELSE 'Default' END,
       'Everything of this client that is not in another resource.',
       'migration_046', TRUE
FROM dll_client_accounts c
WHERE (c.is_deleted IS NULL OR c.is_deleted = FALSE)
  AND NOT EXISTS (SELECT 1 FROM dll_resources r WHERE r.account_root = c.client_uid
                  AND r.is_default = TRUE AND r.is_deleted = FALSE);

-- Tag every user of every client to its Default resource with 'manage'.
INSERT INTO dll_object_access (access_uid, account_root, subject_type, subject_uid,
                               object_type, object_uid, access_level, granted_by)
SELECT 'acc_' || substr(md5(u.account_uid || r.resource_uid || clock_timestamp()::text), 1, 20),
       r.account_root, 'user', u.account_uid, 'resource', r.resource_uid, 'manage',
       'migration_046'
FROM dll_resources r
JOIN dll_access_relay u ON u.account_root = r.account_root
WHERE r.is_default = TRUE AND r.is_deleted = FALSE
  AND NOT EXISTS (SELECT 1 FROM dll_object_access a WHERE a.object_type = 'resource'
                  AND a.object_uid = r.resource_uid AND a.subject_type = 'user'
                  AND a.subject_uid = u.account_uid AND a.is_deleted = FALSE);

COMMENT ON COLUMN dll_resources.is_default IS
    'The client''s Default resource: holds every element not placed in another '
    'resource. One per client; it cannot be deleted.';
