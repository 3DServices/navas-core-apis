"""
customer_roles.py -- the roles a customer's login can hold, and the rules for
giving them, shared by the console's Team page (team.py) and the CMS
(users.py, rbac.py).

A customer's team roles live in code, not in dll_roles: a customer login's
permissions never come from its role's permission set (require_permission
gives every customer login the fixed customer allow-list), so a dll_roles row
for them would invite staff to edit permissions that do nothing. What a team
role may change is decided by require_team_can_change (globals.py).

    customer_tracker  the company's original login     -- manages the team
    client_admin      Administrator                     -- manages the team
    client_operator   Operator
    client_viewer     Viewer

The rules, wherever a role is given:
  * a customer login only gets one of the roles above;
  * a staff login never gets one of them;
  * a team role is only given to a login of a client that exists;
  * no change may leave a company without an active administrator.
"""

TEAM_ROLES = {
    'client_admin': 'Administrator',
    'client_operator': 'Operator',
    'client_viewer': 'Viewer',
}
ORIGINAL_LOGIN_ROLE = 'customer_tracker'

# Who manages a customer's team: the team's Administrators, the account's
# original login, and a customer org's own "admin". Compared lower-cased.
TEAM_ADMIN_ROLES = frozenset({'client_admin', 'customer', 'customer_tracker', 'admin'})

# Customer logins, by account type (as globals.CUSTOMER_ACCOUNT_TYPES).
CUSTOMER_ACCOUNT_TYPES = frozenset({'client', 'customer', 'customer_tracker'})

# The roles staff may give a customer login, in the order the CMS shows them.
CUSTOMER_ROLE_CATALOGUE = (
    {'role': ORIGINAL_LOGIN_ROLE, 'label': 'Original login',
     'description': "The company's main login. Same rights as an Administrator.",
     'manages_team': True},
    {'role': 'client_admin', 'label': 'Administrator',
     'description': ('Everything an Operator can do, plus marketplace listings, '
                     'answering booking requests, managing the team and reading '
                     'the audit trail.'),
     'manages_team': True},
    {'role': 'client_operator', 'label': 'Operator',
     'description': ('Monitor the fleet and change geofences, alert rules, drivers, '
                     'fuel records and booking requests.'),
     'manages_team': False},
    {'role': 'client_viewer', 'label': 'Viewer',
     'description': "Look only. Can't change anything.",
     'manages_team': False},
)
ASSIGNABLE_CUSTOMER_ROLES = tuple(r['role'] for r in CUSTOMER_ROLE_CATALOGUE)
_LABELS = {r['role']: r['label'] for r in CUSTOMER_ROLE_CATALOGUE}


class RoleRefused(Exception):
    """A role change the rules above do not allow. [status] is the HTTP status."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _norm(value):
    return str(value or '').strip().lower()


def is_customer_login(account_type):
    return _norm(account_type) in CUSTOMER_ACCOUNT_TYPES


def is_customer_role(role):
    return _norm(role) in ASSIGNABLE_CUSTOMER_ROLES


def manages_team(role):
    return _norm(role) in TEAM_ADMIN_ROLES


def role_label(role):
    """'Operator' for client_operator; any other role as stored."""
    return _LABELS.get(_norm(role)) or (str(role) if role else '—')


def check_role_for_login(account_type, role):
    """Refuse a role that does not belong on this kind of login."""
    if is_customer_login(account_type):
        if not is_customer_role(role):
            raise RoleRefused('A customer login can only have a customer role: '
                              'Original login, Administrator, Operator or Viewer.')
    elif is_customer_role(role):
        raise RoleRefused('Customer roles (Original login, Administrator, Operator, '
                          'Viewer) are only for customer logins.')


def client_name(cursor, client_uid):
    """The client's name, or RoleRefused(404) if there is no such client."""
    cursor.execute("SELECT client_name FROM dll_client_accounts "
                   "WHERE client_uid = %s AND (is_deleted = FALSE OR is_deleted IS NULL)",
                   (str(client_uid or ''),))
    row = cursor.fetchone()
    if row is None:
        raise RoleRefused('This login is not linked to an existing client, so it '
                          'cannot be given a customer role.', 404)
    return row[0]


def other_active_admins(cursor, account_root, account_uid):
    """How many active logins of [account_root], other than [account_uid],
    can manage the team."""
    cursor.execute("SELECT account_clearance FROM dll_access_relay "
                   "WHERE account_root = %s AND account_uid <> %s AND access_status = 'active'",
                   (str(account_root), str(account_uid)))
    return sum(1 for (role,) in cursor.fetchall() if manages_team(role))


def ensure_an_admin_remains(cursor, account_root, account_uid, role, status,
                            new_role=None, new_status=None):
    """Refuse a change that would leave the company with no active
    administrator. A login that is not an active administrator now changes
    nothing, so a company that already has none is not blocked by this."""
    was_admin = manages_team(role) and _norm(status) == 'active'
    if not was_admin:
        return
    still_admin = (manages_team(role if new_role is None else new_role)
                   and _norm(status if new_status is None else new_status) == 'active')
    if still_admin:
        return
    if other_active_admins(cursor, account_root, account_uid) == 0:
        raise RoleRefused('This is the company\'s last active administrator. Make '
                          'another login an Administrator first.', 409)
