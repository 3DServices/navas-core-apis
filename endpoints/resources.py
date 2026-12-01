"""
resources — named containers of a client's geofences, geofence groups and
event rules. Users are tagged to resources and see only what is in them.

The elements stay where they are (dll_geozones, dll_geozone_groups,
dll_device_events) and keep their owners. A resource says which of them belong
together and who on the client's team may use them:

  * every client has a Default resource (migration 046). An element that has
    not been put in another resource is in Default, so new elements land there
    without the screens that create them knowing about resources;
  * users are tagged to resources, 'view' (see it, select it) or 'manage'
    (also edit, delete, attach or detach units), and see only the elements of
    the resources they are tagged to. New users are tagged to Default with
    'manage' (tag_new_user);
  * the client's administrators see every resource of their account;
  * whoever created an element keeps it, whichever resource it is in, so a
    user tagged to one resource still sees what they just drew;
  * a tag also brings in elements a teammate owns, so a rule created by one
    user can be shared with another.

Staff build resources and tag users in the CMS (/resources/admin/...). The
apps read /resources/mine to label and filter what they show; the list
endpoints and the access guard apply the same policy through resource_policy().
Tables: migrations 045 and 046.
"""
import uuid

import psycopg2
from . import db_pool
from flask import Blueprint, request, g, current_app

from .globals import (reply, require_auth, require_staff, log_audit_event,
                      is_customer_account, _is_platform_admin)


resources_bp = Blueprint('resources_bp', __name__)

# Element kinds a resource can hold: table, id column, owner column, name column.
KINDS = {
    'geozone': ('dll_geozones', 'geozone_uid', 'geozone_owner', 'geozone_name'),
    'geozone_group': ('dll_geozone_groups', 'group_uid', 'group_owner', 'group_name'),
    'event_rule': ('dll_device_events', 'event_local_uid', 'owner_org_uid', 'event_display_name'),
}
KIND_LABELS = {
    'geozone': 'geofence',
    'geozone_group': 'geofence group',
    'event_rule': 'event rule',
}
ACCESS_LEVELS = ('view', 'manage')
DEFAULT_NAME = 'Default'
DEFAULT_DESCRIPTION = 'Everything of this client that is not in another resource.'

# Customer roles that see every element of their account: explicit admin roles
# only ('admin', 'client_admin', and custom names such as "Customer
# Administrator"). Everyone else on a customer's team — including
# customer_tracker, the role most client logins have — sees only the resources
# they are tagged to.
ADMIN_ROLES = frozenset({'client_admin', 'admin'})


def is_account_admin(role):
    r = str(role or '').strip().lower()
    return r in ADMIN_ROLES or 'admin' in r


def _db():
    return db_pool.connect()


def _ip():
    fwd = request.headers.get('X-Forwarded-For', '')
    return fwd.split(',')[0].strip() if fwd else request.remote_addr


# ── Default resource ─────────────────────────────────────────────────────────

def ensure_default(cur, client_uid):
    """(resource_uid, resource_name) of the client's Default resource, created
    if it is missing. Runs inside the caller's transaction."""
    cur.execute("SELECT resource_uid, resource_name FROM dll_resources WHERE account_root = %s "
                "AND is_default = TRUE AND is_deleted = FALSE", (client_uid,))
    row = cur.fetchone()
    if row:
        return row[0], row[1]
    cur.execute("SELECT 1 FROM dll_resources WHERE account_root = %s AND is_deleted = FALSE "
                "AND LOWER(resource_name) = LOWER(%s)", (client_uid, DEFAULT_NAME))
    name = 'Default (all elements)' if cur.fetchone() else DEFAULT_NAME
    uid = 'res_def_' + uuid.uuid4().hex[:16]
    cur.execute("INSERT INTO dll_resources (resource_uid, account_root, resource_name, "
                "resource_description, created_by, is_default) VALUES (%s, %s, %s, %s, %s, TRUE) "
                "ON CONFLICT DO NOTHING", (uid, client_uid, name, DEFAULT_DESCRIPTION, 'system'))
    if cur.rowcount == 0:      # created by a concurrent request
        return ensure_default(cur, client_uid)
    return uid, name


def _grant(cur, client_uid, account_uid, resource_uid, level, by):
    cur.execute("SELECT access_level FROM dll_object_access WHERE object_type = 'resource' "
                "AND object_uid = %s AND subject_type = 'user' AND subject_uid = %s "
                "AND is_deleted = FALSE", (resource_uid, account_uid))
    row = cur.fetchone()
    if row is None:
        cur.execute("INSERT INTO dll_object_access (access_uid, account_root, subject_type, "
                    "subject_uid, object_type, object_uid, access_level, granted_by) "
                    "VALUES (%s, %s, 'user', %s, 'resource', %s, %s, %s)",
                    ('acc_' + uuid.uuid4().hex[:20], client_uid, account_uid, resource_uid,
                     level, by))
    elif row[0] != level:
        cur.execute("UPDATE dll_object_access SET access_level = %s, granted_by = %s, "
                    "granted_at = NOW() WHERE object_type = 'resource' AND object_uid = %s "
                    "AND subject_type = 'user' AND subject_uid = %s AND is_deleted = FALSE",
                    (level, by, resource_uid, account_uid))


def _revoke(cur, account_uid, resource_uid, by):
    cur.execute("UPDATE dll_object_access SET is_deleted = TRUE, deleted_at = NOW(), "
                "deleted_by = %s WHERE object_type = 'resource' AND object_uid = %s "
                "AND subject_type = 'user' AND subject_uid = %s AND is_deleted = FALSE",
                (by, resource_uid, account_uid))


def _is_client(cur, client_uid):
    cur.execute("SELECT 1 FROM dll_client_accounts WHERE client_uid = %s", (client_uid,))
    return cur.fetchone() is not None


def tag_new_user(cur, client_uid, account_uid, by='system'):
    """A user just created under a client starts on its Default resource with
    'manage'. Does nothing for staff accounts (no client). Never raises: a
    failure here must not undo the user it is attached to."""
    try:
        cur.execute("SAVEPOINT tag_new_user")
        if client_uid and _is_client(cur, client_uid):
            res, _ = ensure_default(cur, client_uid)
            _grant(cur, client_uid, account_uid, res, 'manage', by)
        cur.execute("RELEASE SAVEPOINT tag_new_user")
    except Exception as error:   # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT tag_new_user")
        print(f"[resources] could not tag new user {account_uid} to Default: {error}")


def create_client_default(cur, client_uid):
    """Called when a client is created: its Default resource exists from day one."""
    try:
        cur.execute("SAVEPOINT client_default")
        ensure_default(cur, client_uid)
        cur.execute("RELEASE SAVEPOINT client_default")
    except Exception as error:   # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT client_default")
        print(f"[resources] could not create the Default resource for {client_uid}: {error}")


# ── Policy ───────────────────────────────────────────────────────────────────

class ResourcePolicy:
    """What the signed-in user may do with the client's elements.

    Every element is in a resource: the one it was put in, or the client's
    Default. access(kind, uid) answers:
      'manage' - the user may see and change it
      'view'   - the user may only see and use it
      'hidden' - it is in a resource the user is not tagged to
    """

    def __init__(self, restricted, account_root, default=None, resources=None, placed=None,
                 grants=None, owned=None, elements=None):
        self.restricted = restricted
        self.account_root = account_root
        self.default = default              # (resource_uid, resource_name) or None
        self.resources = resources or {}    # resource_uid -> name
        self.placed = placed or {}          # (kind, uid) -> resource_uid
        self.grants = grants or {}          # resource_uid -> 'view' | 'manage'
        self.owned = owned or set()         # (kind, uid) the user created themselves
        self.elements = elements or {}      # kind -> [uid] of the client's elements

    def home(self, kind, uid):
        """resource_uid an element is in."""
        res = self.placed.get((kind, str(uid)))
        if res is None and self.default:
            res = self.default[0]
        return res

    def access(self, kind, uid):
        if not self.restricted or (kind, str(uid)) in self.owned:
            return 'manage'
        res = self.home(kind, uid)
        if res is None:
            return 'manage'          # no Default resource yet: nothing to hide behind
        return self.grants.get(res, 'hidden')

    def granted_uids(self, kind):
        """The client's elements of this kind the user can reach. List
        endpoints add these to the owner's own list, so a tag shares a
        teammate's elements."""
        return [uid for uid in self.elements.get(kind, []) if self.access(kind, uid) != 'hidden']

    def describe(self, kind, uid):
        """The resource fields added to an element in a list response."""
        res = self.home(kind, uid)
        return {
            'resource_uid': res,
            'resource_name': self.resources.get(res),
            'resource_is_default': bool(self.default and res == self.default[0]),
            'resource_access': 'view' if self.access(kind, uid) == 'view' else 'manage',
        }

    def apply(self, kind, rows, key):
        """Drop hidden elements from a list and label the rest."""
        out = []
        for row in rows:
            uid = row.get(key)
            if self.access(kind, uid) == 'hidden':
                continue
            row.update(self.describe(kind, uid))
            out.append(row)
        return out


_OPEN = ResourcePolicy(False, None)


def _load_policy(user):
    role, account_type = user.get('role'), user.get('account_type')
    root = str(user.get('account_root') or user.get('account_uid') or '')
    me = str(user.get('account_uid') or '')
    customer = is_customer_account(role, account_type) and not _is_platform_admin(role, account_type)
    restricted = customer and not is_account_admin(role)
    if not customer or not root:
        return _OPEN

    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                default = ensure_default(cur, root) if _is_client(cur, root) else None
                cur.execute("SELECT resource_uid, resource_name FROM dll_resources "
                            "WHERE account_root = %s AND is_deleted = FALSE", (root,))
                resources = dict(cur.fetchall())
                cur.execute(
                    "SELECT i.item_type, i.item_uid, i.resource_uid FROM dll_resource_items i "
                    "JOIN dll_resources r USING (resource_uid) "
                    "WHERE r.account_root = %s AND r.is_deleted = FALSE", (root,))
                placed = {(t, str(u)): res for t, u, res in cur.fetchall()}
                cur.execute(
                    "SELECT a.object_uid, a.access_level FROM dll_object_access a "
                    "JOIN dll_resources r ON r.resource_uid = a.object_uid "
                    "WHERE a.object_type = 'resource' AND a.subject_type = 'user' "
                    "AND a.subject_uid = %s AND r.account_root = %s "
                    "AND a.is_deleted = FALSE AND r.is_deleted = FALSE", (me, root))
                grants = dict(cur.fetchall())
                cur.execute("SELECT account_uid FROM dll_access_relay WHERE account_root = %s",
                            (root,))
                owners = list({root, *(str(r[0]) for r in cur.fetchall())})
                elements, owned = {}, set()
                for kind, (table, id_col, owner_col, _) in KINDS.items():
                    cur.execute(f"SELECT {id_col}, {owner_col} FROM {table} "
                                f"WHERE {owner_col} = ANY(%s)", (owners,))
                    rows = cur.fetchall()
                    elements[kind] = [str(u) for u, _ in rows]
                    owned.update((kind, str(u)) for u, o in rows if str(o) == me)
        return ResourcePolicy(restricted, root, default, resources, placed, grants, owned, elements)
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
        # Migrations 045/046 not applied yet: behave as before resources existed.
        return _OPEN
    finally:
        conn.close()


def resource_policy():
    """The policy for this request's user (cached on g). Staff, platform admins
    and requests with no signed-in user get the open policy."""
    cached = getattr(g, '_resource_policy', None)
    if cached is not None:
        return cached
    user = getattr(g, 'current_user', None)
    policy = _load_policy(user) if user else _OPEN
    g._resource_policy = policy
    return policy


class ResourceDenied(Exception):
    def __init__(self, kind, uid, level):
        super().__init__(kind)
        self.kind, self.uid, self.level = kind, uid, level

    def message(self):
        label = KIND_LABELS.get(self.kind, 'record')
        if self.level == 'view':
            return f"You have view-only access to this {label}."
        return "This record doesn't belong to your account."


def check_access(refs, changing):
    """Raise ResourceDenied if the user can't reach one of [(kind, uid)], or
    may only view it while [changing] it."""
    policy = resource_policy()
    if not policy.restricted:
        return
    for kind, uid in refs:
        uid = str(uid or '').strip()
        if not uid:
            continue
        level = policy.access(kind, uid)
        if level == 'hidden' or (changing and level == 'view'):
            raise ResourceDenied(kind, uid, level)


# ── Customer: what I can use ────────────────────────────────────────────────

@resources_bp.route('/resources/mine', methods=['GET'])
@require_auth
def my_resources():
    """The resources the signed-in user can use, with the elements in each.
    restricted=false means the user sees every resource of the account."""
    user = g.current_user
    policy = resource_policy()
    root = policy.account_root
    if root is None:
        return reply('success', 200, 'No resources', {'restricted': False, 'resources': []})

    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT resource_uid, resource_name, resource_description, is_default "
                "FROM dll_resources WHERE account_root = %s AND is_deleted = FALSE "
                "ORDER BY is_default DESC, LOWER(resource_name)", (root,))
            rows = cur.fetchall()
    finally:
        conn.close()

    items = {}
    for kind, uids in policy.elements.items():
        for uid in uids:
            res = policy.home(kind, uid)
            items.setdefault(res, {k: [] for k in KINDS})[kind].append(uid)

    out = []
    for res, name, description, is_default in rows:
        level = 'manage' if not policy.restricted else policy.grants.get(res)
        if level is None:
            continue
        out.append({
            'resource_uid': res,
            'resource_name': name,
            'resource_description': description,
            'is_default': is_default,
            'access': level,
            'items': items.get(res, {k: [] for k in KINDS}),
        })
    return reply('success', 200, f'{len(out)} resource(s)',
                 {'restricted': policy.restricted, 'account_uid': user.get('account_uid'),
                  'resources': out})


# ── Staff: build resources and tag users (CMS) ───────────────────────────────

def _client_exists(cur, client_uid):
    cur.execute("SELECT client_name FROM dll_client_accounts WHERE client_uid = %s "
                "AND (is_deleted IS NULL OR is_deleted = FALSE)", (client_uid,))
    row = cur.fetchone()
    return row[0] if row else None


def _team(cur, client_uid):
    """account_uid -> row of the client's users (the owner uids of its elements)."""
    cur.execute(
        "SELECT account_uid, display_name, log_username, email, account_clearance, "
        "access_status, account_type FROM dll_access_relay WHERE account_root = %s",
        (client_uid,))
    return {str(r[0]): r for r in cur.fetchall()}


def _owners(client_uid, team):
    return list({client_uid, *team.keys()})


def _resource(cur, resource_uid):
    cur.execute(
        "SELECT resource_uid, account_root, resource_name, resource_description, created_by, "
        "created_at, updated_at, is_default FROM dll_resources "
        "WHERE resource_uid = %s AND is_deleted = FALSE", (resource_uid,))
    return cur.fetchone()


def _payload():
    body = request.get_json(silent=True) or {}
    data = body.get('data', body)
    return data if isinstance(data, dict) else {}


def _actor():
    return str(g.current_user.get('account_uid') or 'system')


def _prune(cur, client_uid):
    """Forget items whose element has been deleted."""
    for kind, (table, id_col, _, _) in KINDS.items():
        cur.execute(
            f"DELETE FROM dll_resource_items i USING dll_resources r "
            f"WHERE i.resource_uid = r.resource_uid AND r.account_root = %s "
            f"AND i.item_type = %s AND NOT EXISTS "
            f"(SELECT 1 FROM {table} e WHERE e.{id_col} = i.item_uid)",
            (client_uid, kind))


def _stamp(value):
    return value.isoformat(sep=' ', timespec='seconds') if value else None


def _client_elements(cur, client_uid, team):
    """kind -> [(uid, name, owner)] of every element the client's team owns."""
    owners = _owners(client_uid, team)
    out = {}
    for kind, (table, id_col, owner_col, name_col) in KINDS.items():
        cur.execute(f"SELECT {id_col}, {name_col}, {owner_col} FROM {table} "
                    f"WHERE {owner_col} = ANY(%s) ORDER BY LOWER({name_col})", (owners,))
        out[kind] = [(str(u), n, o) for u, n, o in cur.fetchall()]
    return out


def _placements(cur, client_uid):
    cur.execute(
        "SELECT i.item_type, i.item_uid, i.resource_uid FROM dll_resource_items i "
        "JOIN dll_resources r USING (resource_uid) "
        "WHERE r.account_root = %s AND r.is_deleted = FALSE", (client_uid,))
    return {(t, str(u)): res for t, u, res in cur.fetchall()}


def _sees_everything(role, account_type):
    return is_account_admin(role) or not is_customer_account(role, account_type)


@resources_bp.route('/resources/admin/clients/<string:client_uid>/list', methods=['GET'])
@require_staff('can_view_resource_template')
def list_resources(client_uid):
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                if _client_exists(cur, client_uid) is None:
                    return reply('error', 404, 'Client not found.', '')
                default_uid, _ = ensure_default(cur, client_uid)
                _prune(cur, client_uid)
                team = _team(cur, client_uid)
                elements = _client_elements(cur, client_uid, team)
                placed = _placements(cur, client_uid)
                counts = {}
                for kind, rows in elements.items():
                    for uid, _, _ in rows:
                        res = placed.get((kind, uid), default_uid)
                        counts[res] = counts.get(res, 0) + 1
                cur.execute(
                    "SELECT r.resource_uid, r.resource_name, r.resource_description, r.created_at, "
                    "r.updated_at, r.is_default, "
                    "(SELECT COUNT(*) FROM dll_object_access a WHERE a.object_type = 'resource' "
                    " AND a.object_uid = r.resource_uid AND a.is_deleted = FALSE) "
                    "FROM dll_resources r WHERE r.account_root = %s AND r.is_deleted = FALSE "
                    "ORDER BY r.is_default DESC, LOWER(r.resource_name)", (client_uid,))
                rows = cur.fetchall()
    finally:
        conn.close()
    data = [{
        'resource_uid': r[0], 'resource_name': r[1], 'resource_description': r[2],
        'created_at': _stamp(r[3]), 'updated_at': _stamp(r[4]), 'is_default': r[5],
        'item_count': counts.get(r[0], 0), 'user_count': r[6],
    } for r in rows]
    return reply('success', 200, f'{len(data)} resource(s)', data)


@resources_bp.route('/resources/admin/clients/<string:client_uid>/catalog', methods=['GET'])
@require_staff('can_view_resource_template')
def client_catalog(client_uid):
    """Everything a resource of this client can hold, and who it can be shared
    with. Each element says which resource it is in now."""
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                if _client_exists(cur, client_uid) is None:
                    return reply('error', 404, 'Client not found.', '')
                default_uid, default_name = ensure_default(cur, client_uid)
                _prune(cur, client_uid)
                team = _team(cur, client_uid)
                cur.execute("SELECT resource_uid, resource_name FROM dll_resources "
                            "WHERE account_root = %s AND is_deleted = FALSE", (client_uid,))
                names = dict(cur.fetchall())
                placed = _placements(cur, client_uid)
                elements = {}
                for kind, rows in _client_elements(cur, client_uid, team).items():
                    elements[kind] = []
                    for uid, name, owner in rows:
                        res = placed.get((kind, uid), default_uid)
                        owner_row = team.get(str(owner))
                        elements[kind].append({
                            'uid': uid, 'name': name, 'owner_uid': owner,
                            'owner_name': (owner_row[1] or owner_row[2]) if owner_row else None,
                            'resource_uid': res, 'resource_name': names.get(res),
                            'resource_is_default': res == default_uid,
                        })
    finally:
        conn.close()

    users = []
    for uid, row in team.items():
        _, display, username, email, role, status, account_type = row
        users.append({
            'account_uid': uid, 'display_name': display, 'username': username,
            'email': email, 'role': role, 'status': status,
            'sees_everything': _sees_everything(role, account_type),
        })
    users.sort(key=lambda u: str(u['display_name'] or u['username'] or '').lower())
    return reply('success', 200, 'Catalog loaded',
                 {'elements': elements, 'users': users, 'default_resource_uid': default_uid,
                  'default_resource_name': default_name})


@resources_bp.route('/resources/admin/create', methods=['POST'])
@require_staff('can_create_resource_template')
def create_resource():
    data = _payload()
    client_uid = str(data.get('client_uid') or '').strip()
    name = str(data.get('resource_name') or '').strip()
    description = str(data.get('resource_description') or '').strip()
    if not client_uid:
        return reply('error', 400, 'Choose the client this resource belongs to.', '')
    if len(name) < 2 or len(name) > 120:
        return reply('error', 400, 'The resource name must be 2 to 120 characters.', '')

    resource_uid = 'res_' + uuid.uuid4().hex[:20]
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                client_name = _client_exists(cur, client_uid)
                if client_name is None:
                    return reply('error', 404, 'Client not found.', '')
                ensure_default(cur, client_uid)
                try:
                    cur.execute("SAVEPOINT create_resource")
                    cur.execute(
                        "INSERT INTO dll_resources (resource_uid, account_root, resource_name, "
                        "resource_description, created_by) VALUES (%s, %s, %s, %s, %s)",
                        (resource_uid, client_uid, name, description, _actor()))
                except psycopg2.errors.UniqueViolation:
                    cur.execute("ROLLBACK TO SAVEPOINT create_resource")
                    return reply('error', 409, f'{client_name} already has a resource called "{name}".', '')
    finally:
        conn.close()
    log_audit_event(actor=_actor(), action='CREATE', obj=f'Resource "{name}" ({resource_uid})',
                    domain='CLIENT', tenant_id=client_uid, ip_address=_ip())
    return reply('success', 201, 'Resource created', {'resource_uid': resource_uid})


@resources_bp.route('/resources/admin/<string:resource_uid>/details', methods=['GET'])
@require_staff('can_view_resource_template')
def resource_details(resource_uid):
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                row = _resource(cur, resource_uid)
                if row is None:
                    return reply('error', 404, 'Resource not found.', '')
                client_uid, is_default = row[1], row[7]
                default_uid, _ = ensure_default(cur, client_uid)
                _prune(cur, client_uid)
                team = _team(cur, client_uid)
                placed = _placements(cur, client_uid)
                items = {k: [] for k in KINDS}
                for kind, rows in _client_elements(cur, client_uid, team).items():
                    items[kind] = [{'uid': uid, 'name': name} for uid, name, _ in rows
                                   if placed.get((kind, uid), default_uid) == resource_uid]
                cur.execute(
                    "SELECT subject_uid, access_level, granted_by, granted_at FROM dll_object_access "
                    "WHERE object_type = 'resource' AND object_uid = %s AND subject_type = 'user' "
                    "AND is_deleted = FALSE", (resource_uid,))
                grants = []
                for uid, level, by, at in cur.fetchall():
                    user = team.get(str(uid))
                    grants.append({
                        'account_uid': uid, 'access_level': level,
                        'display_name': user[1] if user else None,
                        'username': user[2] if user else None,
                        'granted_by': by, 'granted_at': _stamp(at),
                    })
    finally:
        conn.close()
    return reply('success', 200, 'Resource found', {
        'resource_uid': row[0], 'client_uid': client_uid, 'resource_name': row[2],
        'resource_description': row[3], 'created_by': row[4],
        'created_at': _stamp(row[5]), 'updated_at': _stamp(row[6]), 'is_default': is_default,
        'items': items, 'access': grants,
    })


@resources_bp.route('/resources/admin/<string:resource_uid>/update', methods=['PUT'])
@require_staff('can_edit_resource_template')
def update_resource(resource_uid):
    data = _payload()
    name = str(data.get('resource_name') or '').strip()
    description = str(data.get('resource_description') or '').strip()
    if len(name) < 2 or len(name) > 120:
        return reply('error', 400, 'The resource name must be 2 to 120 characters.', '')
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                row = _resource(cur, resource_uid)
                if row is None:
                    return reply('error', 404, 'Resource not found.', '')
                try:
                    cur.execute("SAVEPOINT rename_resource")
                    cur.execute(
                        "UPDATE dll_resources SET resource_name = %s, resource_description = %s, "
                        "updated_by = %s, updated_at = NOW() WHERE resource_uid = %s",
                        (name, description, _actor(), resource_uid))
                except psycopg2.errors.UniqueViolation:
                    cur.execute("ROLLBACK TO SAVEPOINT rename_resource")
                    return reply('error', 409, f'This client already has a resource called "{name}".', '')
    finally:
        conn.close()
    log_audit_event(actor=_actor(), action='UPDATE', obj=f'Resource "{name}" ({resource_uid})',
                    domain='CLIENT', tenant_id=row[1], ip_address=_ip())
    return reply('success', 200, 'Resource updated', '')


@resources_bp.route('/resources/admin/<string:resource_uid>/delete', methods=['DELETE'])
@require_staff('can_edit_resource_template')
def delete_resource(resource_uid):
    """Delete the resource. Its elements are not touched: they go back to the
    client's Default resource, and its user tags are removed."""
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                row = _resource(cur, resource_uid)
                if row is None:
                    return reply('error', 404, 'Resource not found.', '')
                if row[7]:
                    return reply('error', 409, "The Default resource can't be deleted: it is where "
                                 "everything of the client lives unless it is put in another resource.", '')
                cur.execute("DELETE FROM dll_resource_items WHERE resource_uid = %s", (resource_uid,))
                released = cur.rowcount
                cur.execute(
                    "UPDATE dll_object_access SET is_deleted = TRUE, deleted_at = NOW(), deleted_by = %s "
                    "WHERE object_type = 'resource' AND object_uid = %s AND is_deleted = FALSE",
                    (_actor(), resource_uid))
                cur.execute(
                    "UPDATE dll_resources SET is_deleted = TRUE, deleted_at = NOW(), deleted_by = %s "
                    "WHERE resource_uid = %s", (_actor(), resource_uid))
    finally:
        conn.close()
    log_audit_event(actor=_actor(), action='DELETE', obj=f'Resource "{row[2]}" ({resource_uid})',
                    domain='CLIENT', severity='Warn', tenant_id=row[1], ip_address=_ip())
    return reply('success', 200, 'Resource deleted', {'released_items': released})


@resources_bp.route('/resources/admin/<string:resource_uid>/items', methods=['PUT'])
@require_staff('can_edit_resource_template')
def set_resource_items(resource_uid):
    """Make the resource hold exactly these elements: {items: [{item_type,
    item_uid}]}. An element in another resource moves here. Elements left out
    of an ordinary resource go back to Default; elements can only leave
    Default by being put in another resource."""
    data = _payload()
    wanted = data.get('items')
    if not isinstance(wanted, list):
        return reply('error', 400, 'items must be a list of {item_type, item_uid}.', '')
    pairs = []
    for item in wanted:
        if not isinstance(item, dict):
            return reply('error', 400, 'items must be a list of {item_type, item_uid}.', '')
        kind = str(item.get('item_type') or '').strip()
        uid = str(item.get('item_uid') or '').strip()
        if kind not in KINDS or not uid:
            return reply('error', 400, f'Unknown element type "{kind}". Use one of: '
                         + ', '.join(KINDS) + '.', '')
        if (kind, uid) not in pairs:
            pairs.append((kind, uid))

    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                row = _resource(cur, resource_uid)
                if row is None:
                    return reply('error', 404, 'Resource not found.', '')
                client_uid, is_default = row[1], row[7]
                default_uid, default_name = ensure_default(cur, client_uid)
                team = _team(cur, client_uid)
                elements = _client_elements(cur, client_uid, team)
                known = {(kind, uid) for kind, rows in elements.items() for uid, _, _ in rows}
                for kind in KINDS:
                    missing = [u for k, u in pairs if k == kind and (k, u) not in known]
                    if missing:
                        return reply('error', 400, f'These {KIND_LABELS[kind]}s are not this '
                                     f"client's: {', '.join(missing[:5])}", '')

                placed = _placements(cur, client_uid)
                cur.execute("SELECT resource_uid, resource_name FROM dll_resources "
                            "WHERE account_root = %s AND is_deleted = FALSE", (client_uid,))
                names = dict(cur.fetchall())
                before = {p for p in known if placed.get(p, default_uid) == resource_uid}
                moved = [{'item_type': k, 'item_uid': u,
                          'from_resource': names.get(placed.get((k, u), default_uid))}
                         for k, u in pairs if placed.get((k, u), default_uid) != resource_uid]
                released = [p for p in before if p not in pairs]

                if is_default:
                    if released:
                        return reply('error', 400, f'Elements leave {default_name} by being put in '
                                     'another resource. Open that resource and tick them there.', '')
                    for kind, uid in pairs:      # moving back to Default = no placement row
                        cur.execute("DELETE FROM dll_resource_items WHERE item_type = %s "
                                    "AND item_uid = %s", (kind, uid))
                else:
                    for kind, uid in released:
                        cur.execute("DELETE FROM dll_resource_items WHERE item_type = %s "
                                    "AND item_uid = %s AND resource_uid = %s",
                                    (kind, uid, resource_uid))
                    for kind, uid in pairs:
                        cur.execute(
                            "INSERT INTO dll_resource_items (item_type, item_uid, resource_uid, added_by) "
                            "VALUES (%s, %s, %s, %s) ON CONFLICT (item_type, item_uid) DO UPDATE SET "
                            "resource_uid = EXCLUDED.resource_uid, added_by = EXCLUDED.added_by, "
                            "added_at = NOW() WHERE dll_resource_items.resource_uid <> EXCLUDED.resource_uid",
                            (kind, uid, resource_uid, _actor()))
                cur.execute("UPDATE dll_resources SET updated_by = %s, updated_at = NOW() "
                            "WHERE resource_uid = %s", (_actor(), resource_uid))
    finally:
        conn.close()
    log_audit_event(actor=_actor(), action='UPDATE',
                    obj=f'Resource "{row[2]}" elements: {len(pairs)} held, {len(released)} released, '
                        f'{len(moved)} moved in', domain='CLIENT', tenant_id=client_uid, ip_address=_ip())
    return reply('success', 200, 'Resource elements saved',
                 {'held': len(pairs), 'released': len(released), 'moved': moved})


@resources_bp.route('/resources/admin/<string:resource_uid>/access', methods=['PUT'])
@require_staff('can_share_resource_template', 'can_edit_resource_template')
def set_resource_access(resource_uid):
    """Tag exactly these users to the resource: {access: [{account_uid,
    access_level: view|manage}]}. Users left out are untagged."""
    data = _payload()
    wanted = data.get('access')
    if not isinstance(wanted, list):
        return reply('error', 400, 'access must be a list of {account_uid, access_level}.', '')
    grants = {}
    for item in wanted:
        if not isinstance(item, dict):
            return reply('error', 400, 'access must be a list of {account_uid, access_level}.', '')
        uid = str(item.get('account_uid') or '').strip()
        level = str(item.get('access_level') or 'view').strip().lower()
        if not uid:
            return reply('error', 400, 'Each grant needs an account_uid.', '')
        if level not in ACCESS_LEVELS:
            return reply('error', 400, 'access_level must be "view" or "manage".', '')
        grants[uid] = level

    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                row = _resource(cur, resource_uid)
                if row is None:
                    return reply('error', 404, 'Resource not found.', '')
                client_uid = row[1]
                team = _team(cur, client_uid)
                strangers = [u for u in grants if u not in team]
                if strangers:
                    return reply('error', 400, "Resources can only be shared with the client's own "
                                 f"users. Not on this client: {', '.join(strangers[:5])}", '')
                cur.execute(
                    "SELECT subject_uid FROM dll_object_access WHERE object_type = 'resource' "
                    "AND object_uid = %s AND subject_type = 'user' AND is_deleted = FALSE",
                    (resource_uid,))
                for (uid,) in cur.fetchall():
                    if str(uid) not in grants:
                        _revoke(cur, str(uid), resource_uid, _actor())
                for uid, level in grants.items():
                    _grant(cur, client_uid, uid, resource_uid, level, _actor())
                cur.execute("UPDATE dll_resources SET updated_by = %s, updated_at = NOW() "
                            "WHERE resource_uid = %s", (_actor(), resource_uid))
    finally:
        conn.close()
    log_audit_event(actor=_actor(), action='UPDATE',
                    obj=f'Resource "{row[2]}" shared with {len(grants)} user(s)',
                    domain='RBAC', tenant_id=client_uid, ip_address=_ip())
    return reply('success', 200, 'Access saved', {'granted': len(grants)})


# ── Staff: one user's resources (user create / edit screens) ─────────────────

def _user_row(cur, account_uid):
    cur.execute("SELECT account_root, account_clearance, account_type, display_name, log_username "
                "FROM dll_access_relay WHERE account_uid = %s", (account_uid,))
    return cur.fetchone()


@resources_bp.route('/resources/admin/users/<string:account_uid>/access', methods=['GET'])
@require_staff('can_view_resource_template', 'rbac.view')
def user_resources(account_uid):
    """The resources of the user's client and the user's tag on each."""
    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                user = _user_row(cur, account_uid)
                if user is None:
                    return reply('error', 404, 'User not found.', '')
                client_uid, role, account_type = user[0], user[1], user[2]
                client_name = _client_exists(cur, client_uid)
                if client_name is None:
                    return reply('success', 200, 'Not a client user', {
                        'client_uid': None, 'client_name': None, 'sees_everything': True,
                        'resources': []})
                ensure_default(cur, client_uid)
                cur.execute(
                    "SELECT r.resource_uid, r.resource_name, r.is_default, a.access_level "
                    "FROM dll_resources r LEFT JOIN dll_object_access a ON a.object_uid = r.resource_uid "
                    "AND a.object_type = 'resource' AND a.subject_type = 'user' "
                    "AND a.subject_uid = %s AND a.is_deleted = FALSE "
                    "WHERE r.account_root = %s AND r.is_deleted = FALSE "
                    "ORDER BY r.is_default DESC, LOWER(r.resource_name)", (account_uid, client_uid))
                rows = cur.fetchall()
    finally:
        conn.close()
    return reply('success', 200, f'{len(rows)} resource(s)', {
        'client_uid': client_uid, 'client_name': client_name,
        'sees_everything': _sees_everything(role, account_type),
        'resources': [{'resource_uid': r[0], 'resource_name': r[1], 'is_default': r[2],
                       'access_level': r[3]} for r in rows],
    })


@resources_bp.route('/resources/admin/users/<string:account_uid>/access', methods=['PUT'])
@require_staff('can_share_resource_template', 'can_edit_resource_template', 'rbac.assign')
def set_user_resources(account_uid):
    """Tag the user to exactly these resources of their client:
    {access: [{resource_uid, access_level: view|manage}]}. Resources left out
    are untagged."""
    data = _payload()
    wanted = data.get('access')
    if not isinstance(wanted, list):
        return reply('error', 400, 'access must be a list of {resource_uid, access_level}.', '')
    levels = {}
    for item in wanted:
        if not isinstance(item, dict) or not str(item.get('resource_uid') or '').strip():
            return reply('error', 400, 'access must be a list of {resource_uid, access_level}.', '')
        level = str(item.get('access_level') or 'view').strip().lower()
        if level not in ACCESS_LEVELS:
            return reply('error', 400, 'access_level must be "view" or "manage".', '')
        levels[str(item['resource_uid']).strip()] = level

    conn = _db()
    try:
        with conn:
            with conn.cursor() as cur:
                user = _user_row(cur, account_uid)
                if user is None:
                    return reply('error', 404, 'User not found.', '')
                client_uid = user[0]
                if _client_exists(cur, client_uid) is None:
                    return reply('error', 400, 'Only users of a client can be tagged to resources.', '')
                ensure_default(cur, client_uid)
                cur.execute("SELECT resource_uid FROM dll_resources WHERE account_root = %s "
                            "AND is_deleted = FALSE", (client_uid,))
                own = {r[0] for r in cur.fetchall()}
                foreign = [r for r in levels if r not in own]
                if foreign:
                    return reply('error', 400, "A user can only be tagged to their own client's "
                                 f"resources. Not this client's: {', '.join(foreign[:5])}", '')
                for res in own:
                    if res in levels:
                        _grant(cur, client_uid, account_uid, res, levels[res], _actor())
                    else:
                        _revoke(cur, account_uid, res, _actor())
    finally:
        conn.close()
    log_audit_event(actor=_actor(), action='UPDATE',
                    obj=f'User {user[4]} tagged to {len(levels)} resource(s)',
                    domain='RBAC', tenant_id=client_uid, ip_address=_ip())
    return reply('success', 200, 'Resources saved', {'tagged': len(levels)})
