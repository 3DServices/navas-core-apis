from flask import Flask
from flask import Blueprint
from flask import request, make_response, g, send_from_directory
import psycopg2
from flask import json
from flask import jsonify
import datetime
import os
from werkzeug.utils import secure_filename
from flask import current_app
import bcrypt
import base64
import logging
from decimal import Decimal
from .globals import (reply, require_permission, require_permission_or_self,
                      require_auth, log_audit_event)
from . import customer_roles
from .customer_roles import RoleRefused
import uuid
from . import profile_rules
import requests
from .jwt_utils import create_access_token, create_refresh_token
from config import JWT_REFRESH_EXPIRY_DAYS


users_bp = Blueprint('users_bp', __name__)

# ── Profile photo upload config ───────────────────────────────────────────────
_ALLOWED_PROFILE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
_MAX_PROFILE_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROFILE_UPLOAD_DIR = os.path.join(_PROJECT_ROOT, "uploads", "profiles")


def _allowed_profile_photo(filename):
    return "." in filename and \
        filename.rsplit(".", 1)[1].lower() in _ALLOWED_PROFILE_EXTENSIONS


def _ensure_profile_dir():
    os.makedirs(_PROFILE_UPLOAD_DIR, exist_ok=True)

@users_bp.route("/", methods=["GET", "POST"])
def home():
    return "<h1 style='color: red;'>SENTINEL_API_BASE</h1>"



# ── Role name resolution ────────────────────────────────────────────────────
#
# Accepts EITHER a role name (canonical, stored in dll_access_relay) OR a
# role UID (PK of dll_roles). Returns the canonical name, or None if the
# input matches neither. Lets the user-creation endpoints accept whichever
# the caller sends without writing a dangling reference into
# account_clearance — the latter caused the "user has no permissions"
# diagnosis we shipped a fix for.

def _resolve_role_name(cursor, role_identifier):
    """Return canonical role_name for an identifier (either name or UID).

    Performs at most two SELECTs. Returns None if neither lookup matches.
    """
    ident = str(role_identifier or "").strip()
    if not ident:
        return None
    # 1) Try by name (the common case)
    cursor.execute(
        "SELECT role_name FROM dll_roles "
        "WHERE role_name = %s AND (is_deleted = FALSE OR is_deleted IS NULL)",
        (ident,),
    )
    row = cursor.fetchone()
    if row is not None:
        return row[0]
    # 2) Fall back to UID
    cursor.execute(
        "SELECT role_name FROM dll_roles "
        "WHERE role_uid = %s AND (is_deleted = FALSE OR is_deleted IS NULL)",
        (ident,),
    )
    row = cursor.fetchone()
    if row is not None:
        return row[0]
    return None


def _role_for_login(cursor, role_identifier, account_type, not_found_status):
    """The role name to store for a login of [account_type], or RoleRefused.

    A customer's team roles (customer_roles.py) are not in dll_roles and are
    taken as given; any other role is looked up there by name or UID. Then
    the role must suit the login: customer roles for customer logins only,
    and nothing else for them.
    """
    ident = str(role_identifier or '').strip()
    if customer_roles.is_customer_role(ident):
        name = ident.lower()
    else:
        name = _resolve_role_name(cursor, ident)
        if name is None:
            raise RoleRefused(f"Role not found: {ident!r}", not_found_status)
    customer_roles.check_role_for_login(account_type, name)
    return name


@users_bp.route("/users/create", methods=["POST"])
@require_permission('users.create')
def create_user():

    dbconnect = psycopg2.connect(current_app.config['db_link'])
    payload_data = request.get_json()

    try:

        if(len(str(payload_data['data']['account_name'])) > 4) and (len(str(payload_data['data']['username'])) > 2) and (len(str(payload_data['data']['account_type'])) > 2) and (len(str(payload_data['data']['assigned_role'])) > 2) and (len(str(payload_data['data']['email'])) > 4) and (len(str(payload_data['data']['password'])) > 4) and (len(str(payload_data['data']['root_account'])) > 4):

            AccountName = payload_data['data']['account_name']
            Username = payload_data['data']['username']
            AccountType = payload_data['data']['account_type']
            AccountRoleRaw = payload_data['data']['assigned_role']
            AccountEmail = payload_data['data']['email']
            UserCreating = payload_data['data']['author']
            RootAccount = payload_data['data']['root_account']
            raw_password = payload_data['data']['password']
            Password = bcrypt.hashpw(raw_password.encode(), bcrypt.gensalt()).decode()
            BillingType = "column_deprecated_use_billing_type_instead"

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    # Resolve assigned_role to its canonical name. Accepts
                    # either a role name OR a role UID — we always store the
                    # NAME in account_clearance because that's what the
                    # downstream permission lookup queries by.
                    # A customer login only gets a customer role, and only in
                    # a client that exists (customer_roles.py).
                    try:
                        AccountRole = _role_for_login(cursor, AccountRoleRaw, AccountType, 400)
                        if customer_roles.is_customer_login(AccountType):
                            customer_roles.client_name(cursor, RootAccount)
                    except RoleRefused as refused:
                        return reply('error', refused.status, str(refused), '')
                    if AccountRole is None:
                        return reply(
                            'error', 400,
                            f"Role not found: {AccountRoleRaw!r}",
                            '',
                        )

                    cursor.execute("SELECT account_root FROM dll_access_relay WHERE log_username=%s;", (str(Username),))
                    if(cursor.rowcount == 0):
                        UserID = str(uuid.uuid4())

                        cursor.execute("INSERT INTO dll_access_relay VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, %s)", (RootAccount, UserID, AccountType, AccountRole, 'active', datetime.datetime.now().date(), AccountEmail, UserCreating, Username, Password, AccountName, 'no', 'no', 'no', BillingType, '0',))
                        
                        data_created = {
                            "account_uid": UserID
                        }

                        log_audit_event(
                            actor=UserCreating,
                            action='CREATE',
                            obj=f"User '{AccountName}' ({Username}) created with role '{AccountRole}'",
                            domain='RBAC',
                            severity='Info',
                            tenant_id=RootAccount,
                            ip_address=request.remote_addr,
                            meta={"account_uid": UserID, "account_type": AccountType, "role": AccountRole}
                        )

                        return reply('success', 200, 'Account Created SuccessFully', data_created)

                    elif(cursor.rowcount >= 1):
                        return reply('error', 400, 'Username Not Available', '')

                    else:
                        return reply('error', 400, 'Unable to complete process', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply('error', 500, 'An internal error occurred', error)



@users_bp.route("/users/sp/create", methods=["POST"])
@require_permission('users.create')
def create_sp_user():

    dbconnect = psycopg2.connect(current_app.config['db_link'])
    payload_data = request.get_json()

    try:

        if(len(str(payload_data['data']['account_name'])) > 4) and (len(str(payload_data['data']['username'])) > 2) and (len(str(payload_data['data']['account_type'])) > 2) and (len(str(payload_data['data']['assigned_role'])) > 2) and (len(str(payload_data['data']['email'])) > 4) and (len(str(payload_data['data']['password'])) > 4) and (len(str(payload_data['data']['root_account'])) > 4):

            AccountName = payload_data['data']['account_name']
            Username = payload_data['data']['username']
            AccountType = payload_data['data']['account_type']
            AccountRoleRaw = payload_data['data']['assigned_role']
            AccountEmail = payload_data['data']['email']
            UserCreating = payload_data['data']['author']
            RootAccount = payload_data['data']['root_account']
            raw_password = payload_data['data']['password']
            Password = bcrypt.hashpw(raw_password.encode(), bcrypt.gensalt()).decode()
            BillingType = payload_data['data']['billing_type']
            ServiceProviderUID = payload_data['data']['sp_uid']

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    # Resolve assigned_role to its canonical name (same fix as create_user).
                    # A customer login only gets a customer role, and only in
                    # a client that exists (customer_roles.py).
                    try:
                        AccountRole = _role_for_login(cursor, AccountRoleRaw, AccountType, 400)
                        if customer_roles.is_customer_login(AccountType):
                            customer_roles.client_name(cursor, RootAccount)
                    except RoleRefused as refused:
                        return reply('error', refused.status, str(refused), '')
                    if AccountRole is None:
                        return reply(
                            'error', 400,
                            f"Role not found: {AccountRoleRaw!r}",
                            '',
                        )

                    cursor.execute("SELECT account_root FROM dll_access_relay WHERE log_username=%s;", (str(Username),))
                    if(cursor.rowcount == 0):
                        UserID = str(uuid.uuid4())

                        cursor.execute("INSERT INTO dll_access_relay VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, %s, %s)", (RootAccount, UserID, AccountType, AccountRole, 'active', datetime.datetime.now().date(), AccountEmail, UserCreating, Username, Password, AccountName, 'no', 'no', 'no', BillingType, '0', str(ServiceProviderUID),))
                        
                        data_created = {
                            "account_uid": UserID
                        }
                        return reply('success', 200, 'Account Created SuccessFully', data_created)

                    elif(cursor.rowcount >= 1):
                        return reply('error', 400, 'Username Not Available', '')
                    
                    else:
                        return reply('error', 400, 'Unable to complete process', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply('error', 500, 'An internal error occurred', '')

#auth user
    
@users_bp.route("/users/auth", methods=["POST"])
def auth_user():

    dbconnect = psycopg2.connect(current_app.config['db_link'])
    payload_data = request.get_json()

    try:

        if(len(str(payload_data['data']['username'])) > 2) and (len(str(payload_data['data']['password'])) > 2):

            UsernameInputed = payload_data['data']['username']
            RawPassword = payload_data['data']['password']

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    # Fetch user by username only (password verified with bcrypt below)
                    cursor.execute(
                        "SELECT access_status, account_root, account_uid, account_clearance, account_type, log_password, display_name "
                        "FROM dll_access_relay WHERE log_username=%s;",
                        (UsernameInputed,)
                    )

                    if(cursor.rowcount == 1):

                        data_adapter = cursor.fetchone()
                        stored_password = data_adapter[5]

                        # Verify password — bcrypt preferred, base64 legacy fallback.
                        password_valid = False
                        if stored_password and stored_password.startswith('$2'):
                            password_valid = bcrypt.checkpw(RawPassword.encode(), stored_password.encode())
                        elif stored_password:
                            # Legacy base64 fallback — auto-upgrade to bcrypt on success
                            try:
                                decoded_pw = base64.b64decode(stored_password).decode()
                                if decoded_pw == RawPassword:
                                    password_valid = True
                                    # Auto-upgrade: re-hash with bcrypt so future logins use bcrypt
                                    upgraded_hash = bcrypt.hashpw(RawPassword.encode(), bcrypt.gensalt()).decode()
                                    cursor.execute(
                                        "UPDATE dll_access_relay SET log_password=%s WHERE log_username=%s",
                                        (upgraded_hash, UsernameInputed)
                                    )
                            except Exception:
                                pass  # not valid base64 — password_valid stays False

                        if not password_valid:
                            log_audit_event(
                                actor=UsernameInputed,
                                action='LOGIN_FAILED',
                                obj=f"Failed login attempt for '{UsernameInputed}'",
                                domain='SYSTEM',
                                severity='Warn',
                                ip_address=request.remote_addr
                            )
                            return reply('error', 400, 'Invalid Credentials, try again', '')

                        AccessStatus = data_adapter[0]

                        if(AccessStatus == 'active'):

                            account_uid = data_adapter[2]
                            account_root = data_adapter[1]
                            account_role = data_adapter[3]
                            account_type = data_adapter[4]
                            account_name = data_adapter[6] or UsernameInputed or ""  # display_name → username fallback

                            # Update last login timestamp
                            cursor.execute("UPDATE dll_access_relay SET last_login_at = NOW() WHERE account_uid = %s", (account_uid,))

                            # Generate JWT access token
                            access_token = create_access_token(account_uid, account_role, account_type, account_root)

                            # Generate refresh token
                            refresh_token, refresh_expires = create_refresh_token(account_uid)

                            user_data = {
                                "account_uid": account_uid,
                                "account_root": account_root,
                                "account_role": account_role,
                                "account_type": account_type,
                                "access_token": access_token,
                            }

                            log_audit_event(
                                actor=account_uid,
                                action='LOGIN',
                                obj=f"User '{UsernameInputed}' logged in",
                                domain='SYSTEM',
                                severity='Info',
                                tenant_id=account_root,
                                ip_address=request.remote_addr,
                                meta={"account_type": account_type, "role": account_role}
                            )

                            # Build response with HttpOnly refresh token cookie
                            response_body, status_code = reply('success', 200, 'Authentication SuccessFul', user_data)
                            resp = make_response(response_body, status_code)
                            resp.set_cookie(
                                '_nvxs_refresh_token',
                                refresh_token,
                                max_age=JWT_REFRESH_EXPIRY_DAYS * 86400,
                                httponly=True,
                                secure=True,
                                samesite='Strict',
                                path='/',
                            )
                            return resp

                        elif(AccessStatus == 'locked'):
                            log_audit_event(
                                actor=UsernameInputed,
                                action='LOGIN_BLOCKED',
                                obj=f"Login attempt by locked account '{UsernameInputed}'",
                                domain='SYSTEM',
                                severity='Warn',
                                ip_address=request.remote_addr
                            )
                            return reply('error', 401, 'Account is blocked, contact support', '')

                        elif(AccessStatus == 'deactivated'):
                            return reply('error', 401, 'Account has been deactivated, contact support', '')

                        elif(AccessStatus == 'password_reset_required'):
                            return reply('error', 403, 'Password reset required, contact your administrator', '')

                        else:
                            return reply('error', 401, 'Account is not active, contact support', '')

                    elif(cursor.rowcount == 0):
                        log_audit_event(
                            actor=UsernameInputed,
                            action='LOGIN_FAILED',
                            obj=f"Failed login attempt for '{UsernameInputed}'",
                            domain='SYSTEM',
                            severity='Warn',
                            ip_address=request.remote_addr
                        )
                        return reply('error', 400, 'Invalid Credentials, try again', '')
                    else:
                        return reply('error', 400, 'Unable to authenticate account', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply('error', 500, 'An internal error occurred', '')
    


#get user details
@users_bp.route("/users/<account_uid>/details", methods=["GET"])
# Your own profile needs no permission; anyone else's still needs users.view.
@require_permission_or_self('account_uid', 'users.view')
def get_user_details(account_uid):

    dbconnect = psycopg2.connect(current_app.config['db_link'])

    try:

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("SELECT * FROM dll_access_relay WHERE account_uid=%s;", (str(account_uid),))

                if(cursor.rowcount == 1):
                    data_adapter = cursor.fetchone()
                    CreatedBY = data_adapter[7]
                    cursor.execute("SELECT display_name FROM dll_access_relay WHERE account_uid=%s", (str(CreatedBY),))
                    UserData = cursor.fetchone()
                    UserFullName = UserData[0] if UserData else str(CreatedBY)

                    # Profile fields added in migration 024 (appended columns).
                    profile_pic = data_adapter[16] if len(data_adapter) > 16 else None
                    date_of_birth = data_adapter[17] if len(data_adapter) > 17 else None

                    user_data = {
                        "account_name": data_adapter[10] or data_adapter[8] or "",
                        "account_type": data_adapter[2],
                        "account_role": data_adapter[3],
                        "access_status": data_adapter[4],
                        "email": data_adapter[6],
                        "account_creator": data_adapter[7],
                        "account_creator_full_name": UserFullName,
                        "username": data_adapter[8],
                        "billing_type": data_adapter[14],
                        "primary_account": data_adapter[0],
                        "token_balance": data_adapter[15],
                        "date_created": data_adapter[5],
                        "profile_pic": profile_pic or "",
                        "date_of_birth": str(date_of_birth) if date_of_birth else ""
                    }
                    return reply('success', 200, 'Account Found', user_data)

                elif(cursor.rowcount == 0):
                    return reply('error', 400, 'No Account Found', '')

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply('error', 500, 'An internal error occurred', '')


#get all users
    
@users_bp.route("/users/all", methods=["POST"])
@require_permission('users.view')
def all_users():
    
    dbconnect = psycopg2.connect(current_app.config["db_link"])
    payload_data = request.get_json()

    try:
        if(len(str(payload_data['data']['primary_account'])) > 3):

            TargetPrimary_Account = payload_data['data']['primary_account']

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT * FROM dll_access_relay WHERE account_root=%s;", (str(TargetPrimary_Account),))

                    if(cursor.rowcount >= 1):

                        data_adapter = cursor.fetchall()
                        user_data = []

                        for row in data_adapter:

                            CreatedBY = row[7]
                            cursor.execute("SELECT display_name FROM dll_access_relay WHERE account_uid=%s", (str(CreatedBY),))
                            UserData = cursor.fetchone()
                            UserFullName = UserData[0] if UserData else str(CreatedBY)

                            single_user = {
                                "account_name": row[10],
                                "account_type": row[2],
                                "account_role": row[3],
                                "access_status": row[4],
                                "email": row[6],
                                "account_creator": row[7],
                                "account_creator_full_name": UserFullName,
                                "username": row[8],
                                "billing_type": row[14],
                                "primary_account": row[0],
                                "account_uid": row[1],
                                "token_balance": row[15],
                                "date_created": row[5]
                            }

                            user_data.append(single_user)

                        return reply('success', 200, 'User Accounts Found', user_data)

                    elif(cursor.rowcount == 0):
                        return reply('error', 400, 'No Accounts Found', '')
                    else:
                        return reply('error', 400, 'Unable to complete request', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')
        
    except Exception as errors:
        logging.getLogger('users').exception('Operation failed: %s', errors)
        return reply('error', 500, 'An internal error occurred', '')


#Get client user a service provider
@users_bp.route("/users/<service_provider_uid>/all", methods=["GET"])
@require_permission('users.view')
def all_SP_users(service_provider_uid):
    
    dbconnect = psycopg2.connect(current_app.config["db_link"])

    try:
        if True:
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT * FROM dll_access_relay WHERE service_provider_uid=%s;", (str(service_provider_uid),))

                    if(cursor.rowcount >= 1):

                        data_adapter = cursor.fetchall()
                        user_data = []

                        for row in data_adapter:

                            CreatedBY = row[7]
                            cursor.execute("SELECT display_name FROM dll_access_relay WHERE account_uid=%s", (str(CreatedBY),))
                            UserData = cursor.fetchone()
                            UserFullName = UserData[0] if UserData else str(CreatedBY)

                            single_user = {
                                "account_name": row[10],
                                "account_type": row[2],
                                "account_role": row[3],
                                "access_status": row[4],
                                "email": row[6],
                                "account_creator": row[7],
                                "account_creator_full_name": UserFullName,
                                "username": row[8],
                                "billing_type": row[14],
                                "primary_account": row[0],
                                "account_uid": row[1],
                                "token_balance": row[15],
                                "date_created": row[5]
                            }

                            user_data.append(single_user)

                        return reply('success', 200, 'User Accounts Found', user_data)

                    elif(cursor.rowcount == 0):
                        return reply('error', 400, 'No Accounts Found', '')
                    else:
                        return reply('error', 400, 'Unable to complete request', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')
        
    except Exception as errors:
        logging.getLogger('users').exception('Operation failed: %s', errors)
        return reply('error', 500, 'An internal error occurred', '')
    
#as centinel system
@users_bp.route("/users/allx", methods=["GET"])
@require_permission('users.view')
def all_users_backOffice():
    
    dbconnect = psycopg2.connect(current_app.config["db_link"])

    try:
        if(True):
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT * FROM dll_access_relay WHERE account_type!= 'system_account' ORDER BY date_created DESC")

                    if(cursor.rowcount >= 1):

                        data_adapter = cursor.fetchall()
                        user_data = []

                        for row in data_adapter:

                            CreatedBY = row[7]
                            cursor.execute("SELECT display_name FROM dll_access_relay WHERE account_uid=%s", (str(CreatedBY),))
                            UserData = cursor.fetchone()
                            UserFullName = UserData[0] if UserData else str(CreatedBY)

                            PrimaryAccount = row[0]
                            cursor.execute("SELECT client_name FROM dll_client_accounts WHERE client_uid=%s;", (str(PrimaryAccount),))
                            if(cursor.rowcount == 1):
                                dataAdapter = cursor.fetchone()
                                ClientFullName = dataAdapter[0]
                            else:
                                ClientFullName = 'NotFound'

                            single_user = {
                                "account_name": row[10],
                                "account_type": row[2],
                                "account_role": row[3],
                                "access_status": row[4],
                                "email": row[6],
                                "account_creator": row[7],
                                "account_creator_full_name": UserFullName,
                                "username": row[8],
                                "billing_type": row[14],
                                "primary_account": row[0],
                                "primary_account_name": ClientFullName,
                                "account_uid": row[1],
                                "token_balance": row[15],
                                "date_created": row[5]
                            }

                            user_data.append(single_user)

                        return reply('success', 200, 'User Accounts Found', user_data)

                    elif(cursor.rowcount == 0):
                        return reply('error', 400, 'No Accounts Found', '')
                    else:
                        return reply('error', 400, 'Unable to complete request', '')
        
    except Exception as errors:
        logging.getLogger('users').exception('Operation failed: %s', errors)
        return reply('error', 500, 'An internal error occurred', '')
    
#block unblock user    
@users_bp.route("/users/action", methods=["POST"])
@require_permission('users.edit')
def action_user():

    dbconnect = psycopg2.connect(current_app.config["db_link"])
    payload_data = request.get_json()

    try:

        if(len(str(payload_data['data']['action'])) > 2) and (len(str(payload_data['data']['account_uid'])) > 2):

            Action = payload_data['data']['action']
            AccountID = payload_data['data']['account_uid']

            if(Action == 'active') or (Action == 'locked') or (Action == 'deactivated'):
                with dbconnect:
                    with dbconnect.cursor() as cursor:
                        cursor.execute("UPDATE dll_access_relay SET access_status=%s WHERE account_uid=%s;", (str(Action), str(AccountID),))

                        action_label = 'UNBLOCK' if Action == 'active' else 'BLOCK'
                        log_audit_event(
                            actor=g.current_user['account_uid'] if hasattr(g, 'current_user') else 'system',
                            action=action_label,
                            obj=f"User {AccountID} {'unblocked' if Action == 'active' else 'blocked'}",
                            domain='RBAC',
                            severity='Alarm',
                            tenant_id=g.current_user.get('account_root') if hasattr(g, 'current_user') else None,
                            ip_address=request.remote_addr,
                            meta={"target_uid": AccountID, "new_status": Action}
                        )

                        return reply('success', 200, 'Action SuccessFull', '')

            else:
                return reply('error', 400, 'Invalid action value (active, locked, or deactivated) expected', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply('error', 500, 'An internal error occurred', '')


# Deactivate / soft-delete a user account
@users_bp.route("/users/<user_uid>/delete", methods=["POST"])
@require_permission('users.delete')
def delete_user(user_uid):
    """Soft-delete a user by setting access_status to 'deactivated'."""
    dbconnect = psycopg2.connect(current_app.config["db_link"])

    try:
        uid = str(user_uid).strip()
        if len(uid) < 5:
            return reply('error', 400, 'Invalid user UID', '')

        with dbconnect:
            with dbconnect.cursor() as cursor:
                # Verify user exists and is not already deactivated
                cursor.execute(
                    "SELECT access_status, account_type FROM dll_access_relay WHERE account_uid=%s;",
                    (uid,),
                )
                if cursor.rowcount == 0:
                    return reply('error', 404, 'User not found', '')

                row = cursor.fetchone()
                if row[0] == 'deactivated':
                    return reply('error', 400, 'User is already deactivated', '')

                # Prevent deleting system accounts
                if row[1] == 'system_account':
                    return reply('error', 403, 'Cannot deactivate system accounts', '')

                # Soft-delete: set status to deactivated
                cursor.execute(
                    "UPDATE dll_access_relay SET access_status='deactivated' WHERE account_uid=%s;",
                    (uid,),
                )

                log_audit_event(
                    actor=g.current_user['account_uid'] if hasattr(g, 'current_user') else 'system',
                    action='DEACTIVATE_USER',
                    obj=f"User {uid} deactivated (soft-deleted)",
                    domain='RBAC',
                    severity='Alarm',
                    tenant_id=g.current_user.get('account_root') if hasattr(g, 'current_user') else None,
                    ip_address=request.remote_addr,
                    meta={"target_uid": uid, "previous_status": row[0]}
                )

                return reply('success', 200, 'User deactivated successfully', '')

    except Exception as error:
        logging.getLogger('users').exception('delete_user failed: %s', error)
        return reply('error', 500, 'An internal error occurred', '')


@users_bp.route("/users/<user_uid>/assign-role", methods=["PUT"])
@require_permission('rbac.manage')
def assign_user_role(user_uid):
    """Assign a role to an existing user (updates account_clearance)."""
    dbconnect = psycopg2.connect(current_app.config['db_link'])
    payload_data = request.get_json()

    try:
        role_name = str(payload_data['data']['role_name']).strip()
        updated_by = str(payload_data['data'].get('updated_by', 'system')).strip()

        if len(role_name) < 2:
            return reply('error', 400, 'role_name is required', '')

        with dbconnect:
            with dbconnect.cursor() as cursor:
                # Verify user exists
                cursor.execute(
                    "SELECT account_type, account_root, account_clearance, access_status, "
                    "display_name, log_username "
                    "FROM dll_access_relay WHERE account_uid = %s",
                    (str(user_uid),)
                )
                target = cursor.fetchone()
                if target is None:
                    return reply('error', 404, 'User not found', '')
                account_type, account_root, previous_role, status, display_name, username = target
                client = None

                # Resolve role: accept either name or UID, store the canonical
                # name. A customer login only gets a customer role, in a client
                # that exists, and never loses the company's last active
                # administrator (customer_roles.py).
                try:
                    resolved_role_name = _role_for_login(cursor, role_name, account_type, 404)
                    if customer_roles.is_customer_login(account_type):
                        client = customer_roles.client_name(cursor, account_root)
                        customer_roles.ensure_an_admin_remains(
                            cursor, account_root, user_uid, previous_role, status,
                            new_role=resolved_role_name)
                except RoleRefused as refused:
                    return reply('error', refused.status, str(refused), '')

                # Update user's role
                cursor.execute(
                    "UPDATE dll_access_relay SET account_clearance = %s WHERE account_uid = %s",
                    (resolved_role_name, str(user_uid))
                )
                role_name = resolved_role_name  # use canonical name in audit log below

                meta = {"target_uid": user_uid, "role_name": role_name,
                        "previous_role": previous_role, "updated_by": updated_by}
                obj = f"Role '{role_name}' assigned to user {user_uid}"
                tenant = g.current_user.get('account_root')
                if client is not None:
                    # Logged in the customer's account, so it also shows in
                    # their own Team audit (team.py /team/audit).
                    meta.update({"client_uid": account_root, "client_name": client})
                    obj = (f"3D Services staff changed {display_name or username} "
                           f"({username}): role from "
                           f"{customer_roles.role_label(previous_role)} to "
                           f"{customer_roles.role_label(role_name)}")
                    tenant = account_root
                log_audit_event(
                    actor=g.current_user['account_uid'],
                    action='ASSIGN_ROLE',
                    obj=obj,
                    domain='RBAC',
                    severity='Alarm',
                    tenant_id=tenant,
                    ip_address=request.remote_addr,
                    meta=meta
                )

                return reply('success', 200, 'Role assigned successfully', {
                    'account_uid': str(user_uid),
                    'role_name': role_name
                })

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply('error', 500, 'An internal error occurred', '')


@users_bp.route("/users/<user_uid>/reset-password", methods=["PUT"])
@require_permission('users.reset_password')
def reset_password(user_uid):
    """
    Admin password reset — generates a random temporary password,
    hashes it with bcrypt, and returns the plaintext so the admin
    can share it with the user securely.  The user should change it
    on next login.
    """
    import secrets
    import string

    try:
        dbconnect = psycopg2.connect(current_app.config["db_link"])

        # Generate a random 12-character temporary password
        alphabet = string.ascii_letters + string.digits
        temp_password = ''.join(secrets.choice(alphabet) for _ in range(12))
        hashed_password = bcrypt.hashpw(temp_password.encode(), bcrypt.gensalt()).decode()

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute(
                    "UPDATE dll_access_relay SET log_password=%s WHERE account_uid=%s;",
                    (hashed_password, str(user_uid),)
                )

                if cursor.rowcount == 0:
                    return reply('error', 404, 'User not found', '')

                log_audit_event(
                    actor=g.current_user['account_uid'],
                    action='PASSWORD_RESET',
                    obj=f"Admin reset password for user {user_uid}",
                    domain='RBAC',
                    severity='Alarm',
                    tenant_id=g.current_user.get('account_root'),
                    ip_address=request.remote_addr,
                    meta={"target_uid": user_uid}
                )

                return reply('success', 200, "Password reset successful", {
                    "temporary_password": temp_password,
                    "message": "Share this password securely with the user. They should change it on next login."
                })

    except Exception as error:
        _logger = logging.getLogger('users')
        _logger.exception('reset_password failed: %s', error)
        return reply('error', 500, 'Could not reset password', '')


@users_bp.route("/users/<user_uid>/change-password", methods=["PUT"])
@require_auth
def change_password(user_uid):
    """
    Change a user's password.  Regular users can only change their own
    password and must provide their current password.  Admins with
    users.reset_password can change any user's password.
    """
    try:
        caller = g.current_user
        is_self = str(user_uid) == caller['account_uid']
        is_privileged = caller['role'] in ('super_admin', 'system') or caller['account_type'] == 'system_account'

        if not is_self and not is_privileged:
            return reply('error', 403, 'You can only change your own password', '')

        dbconnect = psycopg2.connect(current_app.config["db_link"])
        payload = request.get_json()
        new_password = str(payload['data']['new_password'])

        if len(new_password) < 6:
            return reply('error', 400, 'Password must be at least 6 characters', '')

        # If changing your own password, verify the current one first
        if is_self:
            current_password = str(payload['data'].get('current_password', ''))
            if not current_password:
                return reply('error', 400, 'current_password is required when changing your own password', '')

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute(
                        "SELECT log_password FROM dll_access_relay WHERE account_uid = %s",
                        (str(user_uid),)
                    )
                    if cursor.rowcount == 0:
                        return reply('error', 404, 'User not found', '')

                    stored_hash = cursor.fetchone()[0]
                    if not stored_hash or not stored_hash.startswith('$2'):
                        return reply('error', 400, 'Account requires admin password reset', '')

                    if not bcrypt.checkpw(current_password.encode(), stored_hash.encode()):
                        return reply('error', 400, 'Current password is incorrect', '')

                    updated_hash = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt()).decode()
                    cursor.execute(
                        "UPDATE dll_access_relay SET log_password=%s WHERE account_uid=%s",
                        (updated_hash, str(user_uid),)
                    )
                    return reply('success', 200, 'Password changed successfully', '')
        else:
            # Privileged user changing someone else's password
            updated_hash = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt()).decode()
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute(
                        "UPDATE dll_access_relay SET log_password=%s WHERE account_uid=%s",
                        (updated_hash, str(user_uid),)
                    )
                    if cursor.rowcount == 0:
                        return reply('error', 404, 'User not found', '')
                    return reply('success', 200, 'Password changed successfully', '')

    except Exception as error:
        _logger = logging.getLogger('users')
        _logger.exception('change_password failed: %s', error)
        return reply('error', 500, 'Could not change password', '')
    

def _can_edit_profile(caller, user_uid):
    """A user may edit their own profile; privileged accounts may edit anyone."""
    is_self = str(user_uid) == caller.get('account_uid')
    is_privileged = caller.get('role') in ('super_admin', 'system') \
        or caller.get('account_type') == 'system_account'
    return is_self or is_privileged


@users_bp.route("/users/<user_uid>/profile", methods=["PUT"])
@require_auth
def update_profile(user_uid):
    """Update editable profile fields: display_name, email, date_of_birth.

    Regular users may only edit their own profile. Only the fields in the
    body change (profile_rules.py). Changing your own email needs your
    current password, as the email is where password resets go; the username
    is not editable, as it is what the account signs in with.

    Body: { "data": { "display_name": "Jane Achieng",
                      "email": "jane@example.com",
                      "current_password": "...",   # with a new email, for self
                      "date_of_birth": "YYYY-MM-DD" | "" } }
    Returns the saved value of each field that was sent.
    """
    try:
        caller = g.current_user
        if not _can_edit_profile(caller, user_uid):
            return reply('error', 403, 'You can only edit your own profile', '')

        payload = request.get_json(silent=True) or {}
        data = payload.get('data', {}) if isinstance(payload, dict) else {}
        try:
            changes = profile_rules.changes_from(data)
        except profile_rules.ProfileError as error:
            return reply('error', 400, str(error), '')

        is_self = str(user_uid) == caller.get('account_uid')
        dbconnect = psycopg2.connect(current_app.config["db_link"])
        try:
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute(
                        "SELECT email, log_password, display_name, date_of_birth "
                        "FROM dll_access_relay WHERE account_uid=%s", (str(user_uid),))
                    row = cursor.fetchone()
                    if row is None:
                        return reply('error', 404, 'User not found', '')
                    saved = dict(zip(profile_rules.COLUMNS, (row[2], row[0], row[3])))
                    stored_hash = row[1]

                    if changes.get('email') == str(row[0] or '').strip().lower():
                        del changes['email']  # unchanged: no password needed
                    if 'email' in changes:
                        if is_self:
                            password = str(data.get('current_password') or '')
                            if not password:
                                return reply('error', 400, 'Enter your current password '
                                             'to change your email.', '')
                            if not stored_hash or not str(stored_hash).startswith('$2') \
                                    or not bcrypt.checkpw(password.encode(),
                                                          str(stored_hash).encode()):
                                return reply('error', 400,
                                             'Your current password is not right.', '')
                        cursor.execute(
                            "SELECT 1 FROM dll_access_relay WHERE LOWER(email)=%s "
                            "AND account_uid<>%s AND access_status='active' LIMIT 1",
                            (changes['email'], str(user_uid)))
                        if cursor.fetchone():
                            return reply('error', 409, 'Another account already '
                                         'uses that email address.', '')

                    if changes:
                        # Column names come from profile_rules.COLUMNS, never
                        # from the body.
                        assignments = ", ".join(
                            "%s=%%s" % column for column in changes
                            if column in profile_rules.COLUMNS)
                        cursor.execute(
                            "UPDATE dll_access_relay SET " + assignments
                            + " WHERE account_uid=%s",
                            (*changes.values(), str(user_uid)))
                        saved.update(changes)
        finally:
            dbconnect.close()

        if 'email' in changes:
            log_audit_event(caller['account_uid'], 'UPDATE',
                            f'user {user_uid} email', 'RBAC',
                            tenant_id=caller.get('account_root'),
                            ip_address=request.remote_addr)

        return reply('success', 200, 'Profile updated', {
            field: '' if saved[field] is None else str(saved[field])
            for field in profile_rules.COLUMNS if field in data})

    except Exception as error:
        logging.getLogger('users').exception('update_profile failed: %s', error)
        return reply('error', 500, 'Could not update profile', '')


@users_bp.route("/users/<user_uid>/profile-photo", methods=["POST"])
@require_auth
def upload_profile_photo(user_uid):
    """Upload/replace a user's profile picture.

    Accepts multipart/form-data with a "photo" file field (jpg/jpeg/png/webp,
    max 5 MB). Saves the file, stores its relative URL on dll_access_relay,
    deletes any previous photo, and returns { photo_url }.
    """
    try:
        if not _can_edit_profile(g.current_user, user_uid):
            return reply('error', 403, 'You can only change your own photo', '')

        if "photo" not in request.files:
            return reply('error', 400, "No file field 'photo' in the request", '')

        photo = request.files["photo"]
        if not photo.filename:
            return reply('error', 400, 'Empty filename', '')
        if not _allowed_profile_photo(photo.filename):
            return reply(
                'error', 400,
                "File type not allowed. Accepted: " +
                ", ".join(sorted(_ALLOWED_PROFILE_EXTENSIONS)),
                '')

        photo_bytes = photo.read()
        if len(photo_bytes) > _MAX_PROFILE_SIZE_BYTES:
            return reply('error', 400, 'Photo exceeds the 5 MB limit', '')

        ext = photo.filename.rsplit(".", 1)[1].lower()
        safe_name = f"{secure_filename(str(user_uid))}_{uuid.uuid4().hex[:12]}.{ext}"

        _ensure_profile_dir()
        file_path = os.path.join(_PROFILE_UPLOAD_DIR, safe_name)
        with open(file_path, "wb") as f:
            f.write(photo_bytes)

        photo_url = f"/users/profile-photos/{safe_name}"

        dbconnect = psycopg2.connect(current_app.config["db_link"])
        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute(
                    "SELECT profile_pic FROM dll_access_relay WHERE account_uid=%s",
                    (str(user_uid),)
                )
                if cursor.rowcount == 0:
                    try:
                        os.remove(file_path)
                    except OSError:
                        pass
                    return reply('error', 404, 'User not found', '')

                old = cursor.fetchone()[0]
                cursor.execute(
                    "UPDATE dll_access_relay SET profile_pic=%s WHERE account_uid=%s",
                    (photo_url, str(user_uid),)
                )

        # Best-effort cleanup of the previous photo.
        if old:
            old_name = str(old).rsplit("/", 1)[-1]
            old_path = os.path.join(_PROFILE_UPLOAD_DIR, old_name)
            if old_path != file_path and os.path.isfile(old_path):
                try:
                    os.remove(old_path)
                except OSError:
                    pass

        return reply('success', 200, 'Photo uploaded', {"photo_url": photo_url})

    except Exception as error:
        logging.getLogger('users').exception('upload_profile_photo failed: %s', error)
        return reply('error', 500, 'Could not upload photo', '')


@users_bp.route("/users/profile-photos/<filename>", methods=["GET"])
def serve_profile_photo(filename):
    """Serve an uploaded profile photo. The filename carries a random slug."""
    safe = secure_filename(filename)
    if not safe or not _allowed_profile_photo(safe):
        return reply('error', 400, 'Invalid filename', '')
    _ensure_profile_dir()
    if not os.path.isfile(os.path.join(_PROFILE_UPLOAD_DIR, safe)):
        return reply('error', 404, 'Photo not found', '')
    return send_from_directory(_PROFILE_UPLOAD_DIR, safe, max_age=86400)


#Authenticate Block
@users_bp.route("/authenticate/command", methods=["POST"])
def AuthUser():

    try:
        dbconnect = psycopg2.connect(current_app.config["db_link"])
        _payload = request.get_json()

        _CommandIntent = _payload['data']['command']
        _deviceImeiNumber = _payload['data']['imei_number']
        _userPassword = _payload['data']['user_password']
        _userAuthenticating = _payload['data']['user_authenticating']
        _ActionSpeed = _payload['data']['moving_speed']
        if(len(str(_ActionSpeed)) > 0) and (len(str(_userPassword)) > 3):

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT email, log_password FROM dll_access_relay WHERE account_uid=%s", (str(_userAuthenticating),))

                    if(cursor.rowcount == 1):
                        _row = cursor.fetchone()
                        _stored_pw = _row[1]
                        _pw_valid = False
                        if _stored_pw and _stored_pw.startswith('$2'):
                            _pw_valid = bcrypt.checkpw(_userPassword.encode(), _stored_pw.encode())
                        elif _stored_pw:
                            try:
                                _decoded = base64.b64decode(_stored_pw).decode()
                                if _decoded == _userPassword:
                                    _pw_valid = True
                                    _upgraded = bcrypt.hashpw(_userPassword.encode(), bcrypt.gensalt()).decode()
                                    cursor.execute("UPDATE dll_access_relay SET log_password=%s WHERE account_uid=%s", (_upgraded, str(_userAuthenticating)))
                            except Exception:
                                pass

                        if not _pw_valid:
                            return reply("error", 400, "Incorrect Password - Rejected", "")

                        if(_CommandIntent == 'block'):

                            _Command_Payload = {
                                "data": {
                                    "command_speed": str(_ActionSpeed),
                                    "custom_command": "NO",
                                    "custom_command_text": "NA",
                                    "commanding_user": str(_userAuthenticating),
                                    "device_unit": str(_deviceImeiNumber)
                                }
                            }
                            _ApiCommand = requests.post('https://narvas.3dservices.co.ug/management/activate/immobilizer', data=json.dumps(_Command_Payload), headers={"content-type":"application/json"})
                            _ApiReply = _ApiCommand.json()

                            if(_ApiReply['status'] == 'success'):
                                return reply("success", 200, "Success-Command Sent to Unit", "")
                            elif(_ApiReply['status'] == 'error'):
                                return reply("error", 400, _ApiReply['message'], "")

                        elif(_CommandIntent == 'restore'):

                            _Command_Payload = {
                                "data": {
                                    "command_speed": "NA",
                                    "custom_command": "NO",
                                    "custom_command_text": "NA",
                                    "commanding_user": str(_userAuthenticating),
                                    "device_unit": str(_deviceImeiNumber)
                                }
                            }
                            _ApiCommand = requests.post('https://narvas.3dservices.co.ug/management/restore/immobilizer', data=json.dumps(_Command_Payload), headers={"content-type":"application/json"})
                            _ApiReply = _ApiCommand.json()

                            if(_ApiReply['status'] == 'success'):
                                return reply("success", 200, "Success-Command Sent to Unit", "")
                            elif(_ApiReply['status'] == 'error'):
                                return reply("error", 400, _ApiReply['message'], "")

                    elif(cursor.rowcount == 0):
                        return reply("error", 400, "Incorrect Password - Rejected", "")
        else:
            return reply("error", 400, "Some details are missing", "")
        
    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply("error", 500, "An internal error occurred", "")


@users_bp.route("/accounts/users/reset-password", methods=["POST"])
def ResetPassword():
    try:
        dbconnect = psycopg2.connect(current_app.config["db_link"])
        _payload = request.get_json()

        _UserReseting = str(_payload['data']['user_resetting'])
        _OldPassword = str(_payload['data']['old_password'])
        _NewPassword = str(_payload['data']['new_password'])

        if(len(_UserReseting) > 5) and (len(_OldPassword) > 2) and (len(_NewPassword) > 2):

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT log_password FROM dll_access_relay WHERE account_uid=%s", (str(_UserReseting),))

                    if(cursor.rowcount == 1):
                        _stored_pw = cursor.fetchone()[0]
                        _pw_valid = False
                        if _stored_pw and _stored_pw.startswith('$2'):
                            _pw_valid = bcrypt.checkpw(_OldPassword.encode(), _stored_pw.encode())
                        elif _stored_pw:
                            try:
                                _decoded = base64.b64decode(_stored_pw).decode()
                                if _decoded == _OldPassword:
                                    _pw_valid = True
                            except Exception:
                                pass

                        if not _pw_valid:
                            return reply("error", 400, "Invalid Old Password - Rejected", "")

                        _NewHash = bcrypt.hashpw(_NewPassword.encode(), bcrypt.gensalt()).decode()
                        cursor.execute("UPDATE dll_access_relay SET log_password=%s WHERE account_uid=%s", (str(_NewHash), str(_UserReseting),))

                        return reply("success", 200, "Password Reset SuccessFul", "")

                    elif(cursor.rowcount == 0):
                        return reply("error", 400, "Invalid Old Password - Rejected", "")

        else:
            return reply("error", 400, "Some details are missing", "")

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply("error", 500, "An internal error occurred", "")


@users_bp.route("/app/version", methods=["GET"])
def AppVersion():
    try:
        dbconnect = psycopg2.connect(current_app.config["db_link"])

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("SELECT app_version FROM dll_app_version")
                _dataTunnel = cursor.fetchone()
                _AppVersion = _dataTunnel[0]
                _Response = {
                    "app_version": _AppVersion,
                    "android_url": "https://play.google.com/store/apps/details?id=com.santripe.cards",
                    "ios_url": "https://apps.apple.com/no/app/mcf-radio/id1543167917"
                }
                return reply("success", 200, "Version Found", _Response)

    except Exception as error:
        logging.getLogger('users').exception('Operation failed: %s', error)
        return reply("error", 500, "An internal error occurred", "")