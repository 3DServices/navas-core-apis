"""
waswa_data_api.py -- the only way the Waswa agent reaches data.

POST /assistant/chat used to open its own database connection and hand it to
a dozen helpers, and its tools opened more. Now the agent holds no connection
at all: it calls these routes (through waswa_data_client) with a short-lived
token from waswa_data_auth, and everything that touches Postgres or Cassandra
on its behalf happens here.

WHOSE DATA
The account is the token's `sub`, verified on every request. Nothing in a URL
or body can name another account:
  * conversation and message routes check ownership and answer 404 otherwise,
    so a uid belonging to someone else is indistinguishable from none;
  * tool calls build the fleet scope and the document audience here, from the
    account, and strip any scope, client_uid, audience or include_unapproved
    the model put in its arguments (the dispatchers did this already; it is
    still done here so that no future dispatcher can forget).

ERRORS
The old helpers swallowed their errors so that a failed write cost a row and
never an answer. That policy now lives in the client. These routes report
failures honestly, as 4xx/5xx with the reason in the message.

Routes (all under /waswa/data, all need `Authorization: Bearer <data token>`):
  GET  /caller                                    audience for this account
  GET  /context?surface=                          account context, rendered
  GET  /prompt                                    active runtime prompt
  POST /conversations                             resume or open one
  GET  /conversations/<uid>/messages?limit=       history, oldest first
  POST /conversations/<uid>/messages              append a turn
  POST /conversations/<uid>/transparency          transparency log entry
  POST /messages/<uid>/evidence                   evidence rows for a turn
  POST /answers/match                             verified answers for a question
  GET  /knowledge/sources                         documents this account may draw on
  POST /knowledge/search                          a search, as the diagnostic runs it
  POST /tools/<name>                              run a fleet/knowledge/product tool
  GET  /allowance                                 may this account ask again (limits)
"""

import json
import os
import re
import time
import uuid

import psycopg2
import psycopg2.errors
import psycopg2.extras

from flask import Blueprint, current_app, g, request

from . import db_pool
from . import waswa_answers
from . import waswa_data_auth
from . import waswa_fleet
from . import waswa_knowledge
from . import waswa_products
from . import waswa_platform
from . import waswa_drivers_fuel
from . import resources
from .globals import reply, log_audit_event, _is_platform_admin, resolve_client_account
from .waswa_context import _account, build_context, render_for_prompt

PREFIX = '/waswa/data'

waswa_data_bp = Blueprint('WaswaData', __name__, url_prefix=PREFIX)

# A turn joins the account's most recent open conversation on the same surface
# if it is this fresh (unchanged from when this lived in assistant.py).
_CONVERSATION_IDLE_MINUTES = 60
_MAX_HISTORY = 50

_ROLES = frozenset({'user', 'assistant'})

# Arguments only the server may set. Dropped from whatever the model sent.
_SERVER_ONLY_ARGS = ('scope', 'audience', 'include_unapproved', 'app_guide')


# ── Authentication ─────────────────────────────────────────────────────────

@waswa_data_bp.before_request
def _authenticate():
    """Every route, no exceptions, and whatever AUTH_GATE_MODE says: the
    access guard steps aside for this prefix because this check is stricter."""
    if request.method == 'OPTIONS':
        return None
    header = request.headers.get('Authorization', '')
    token = header[7:].strip() if header.startswith('Bearer ') else ''
    account_uid = waswa_data_auth.verify(token)
    if not account_uid:
        return reply('error', 401, 'A valid Waswa data token is required.', '')
    g.waswa_data_account = account_uid
    return None


def _account_uid():
    return g.waswa_data_account


# ── One connection per request ─────────────────────────────────────────────

def _conn():
    conn = getattr(g, '_waswa_data_conn', None)
    if conn is None:
        # From the pool: the agent now makes several calls per turn where it
        # used to open one connection, and a fresh connection to this
        # database costs about two seconds (see db_pool.py).
        #
        # readonly=True is the pool's name for autocommit, and autocommit is
        # what the chat route always ran these statements under: independent
        # appends and single reads, none needing a transaction across
        # statements. It does not block writes, and the pool turns autocommit
        # back off when the connection is returned.
        conn = db_pool.connect(current_app.config.get('waswa_db_link') or current_app.config['db_link'], readonly=True)
        g._waswa_data_conn = conn
    return conn


@waswa_data_bp.teardown_request
def _close(_error=None):
    conn = getattr(g, '_waswa_data_conn', None)
    if conn is not None:
        try:
            conn.close()
        finally:
            g._waswa_data_conn = None


def _plain(value):
    """[value] as the agent has always shown it to the model.

    jsonify would write a datetime as an HTTP date ("Sat, 10 Oct 2026 ...
    GMT"); the agent used json.dumps(default=str) ("2026-10-10 15:04:00"),
    and the prompt tells the model those are LOCAL times. Same format, then.
    """
    return json.loads(json.dumps(value, default=str))


def _body():
    return request.get_json(silent=True) or {}


def _owns_conversation(cur, conversation_uid, resumable=False):
    # resumable: a conversation archived in the console is not reopened;
    # the next message starts a new one instead.
    cur.execute(
        "SELECT 1 FROM dll_waswa_conversations "
        "WHERE conversation_uid = %s AND account_uid = %s "
        + ("AND status <> 'archived'" if resumable else ""),
        (str(conversation_uid), str(_account_uid())))
    return bool(cur.rowcount)


def _not_found():
    return reply('error', 404, 'No such conversation for this account.', '')


# ── Who is asking ──────────────────────────────────────────────────────────

def _who():
    """waswa_answers.caller() for this token's account, once per request."""
    if not hasattr(g, '_waswa_who'):
        g._waswa_who = waswa_answers.caller(_account_uid())
    return g._waswa_who


def _audience():
    return waswa_answers.audience_for(_who())


def _fleet_scope():
    """Whose fleet the tools may read, or None for an inactive account.

    This account's client; any client only for 3D Services staff holding
    waswa.fleet_all_clients. A customer's team member is further limited by
    resources, exactly as in the app. Built from the database, never from the
    request or the model.
    """
    who = _who()
    if who is None:
        return None
    with _conn().cursor() as cur:
        account = _account(cur, _account_uid())
    client_uid = account[0] if account else None
    return waswa_fleet.build_scope(
        _account_uid(), client_uid,
        is_staff=waswa_answers.can(who, waswa_answers.PERM_ALL_CLIENTS),
        resources=resources.policy_for_account(_account_uid()))


def _audit_cross_client(scope, tool_name, arguments):
    """Record a staff read of another client's fleet. Never breaks the call."""
    target = str(arguments.get('client_uid') or '').strip()
    if not target or target == scope.get('client_uid'):
        return
    try:
        log_audit_event(
            actor=_account_uid(), action='WASWA_CLIENT_READ',
            obj=f'Waswa {tool_name} on client {target[:80]}',
            domain='AI', tenant_id=target,
            meta={'tool': tool_name, 'client_uid': target})
    except Exception:       # noqa: BLE001 - the audit write must not lose the answer
        current_app.logger.exception('waswa: cross-client audit write failed')


def _audit_driver_fuel_read(tool_name, arguments):
    """Record a staff read of clients' drivers or refills, in the CMS audit
    only: no tenant, so the client's own audit list never shows it (the same
    rule as the CMS Driver & Fuel Monitor). Never breaks the call."""
    target = waswa_drivers_fuel.audit_target(tool_name, arguments)
    try:
        log_audit_event(
            actor=_account_uid(), action='WASWA_DRIVER_FUEL_READ',
            obj=f'Waswa {tool_name} on {target}',
            domain='AI', tenant_id=None,
            meta={'tool': tool_name, 'client_uid': target})
    except Exception:       # noqa: BLE001 - the audit write must not lose the answer
        current_app.logger.exception('waswa: driver/fuel audit write failed')


def _clients_in(result):
    """The client ids a fleet result says it read (staff cross-client reads)."""
    if not isinstance(result, dict):
        return set()
    found = {str(result.get('client_uid') or '').strip()}
    for unit in result.get('units') or []:
        if isinstance(unit, dict):
            found.add(str(unit.get('client_uid') or '').strip())
    return {c for c in found if c}


def _reads_named_clients(scope, result):
    """True when the result names whose vehicles it holds and they are not
    3D Services' own -- the 'this is 3D's own account' note would be wrong."""
    return bool(isinstance(result, dict)
                and (result.get('searched_all_clients')
                     or _clients_in(result) - {scope.get('client_uid')}))


def _audit_implicit_reads(scope, tool_name, arguments, result):
    """Audit a staff read of other clients that named no client: a search
    across every client, or a unit resolved in another client's fleet."""
    others = sorted(_clients_in(result) - {scope.get('client_uid')})
    searched = bool(result.get('searched_all_clients'))
    if not others and not searched:
        return
    try:
        log_audit_event(
            actor=_account_uid(),
            action='WASWA_CLIENT_SEARCH' if searched else 'WASWA_CLIENT_READ',
            obj=(f'Waswa {tool_name} across all clients for '
                 f'"{str(arguments.get("query") or "")[:40]}"' if searched
                 else f'Waswa {tool_name} on client {others[0][:80]}'),
            domain='AI', tenant_id=others[0] if len(others) == 1 else None,
            meta={'tool': tool_name, 'clients': others[:20],
                  'query': str(arguments.get('query') or '')[:80] or None})
    except Exception:       # noqa: BLE001 - the audit write must not lose the answer
        current_app.logger.exception('waswa: cross-client audit write failed')


# An account id as people paste it: base64-style ('MTUzMDc1MDE2NDA0NTUyNjUy')
# or a UUID -- letters AND digits, so plates and IMEIs never match.
_ACCOUNT_ID = re.compile(
    r'(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{20,40}'
    r'|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')


def _account_note(scope, requested):
    """What the model must be told about WHOSE fleet a result is, or None.

    Without it the model presented the caller's own vehicles as another
    client's (a customer who named a client), said a client had no vehicles
    (staff without the permission), and gave 3D Services' own geofences as a
    customer's (staff who named no client).
    """
    own = scope.get('client_uid') or ''
    if not scope.get('is_staff'):
        if requested and requested != own:
            return ('client_uid %s was IGNORED: this person may only see their '
                    'own account, so this result is THEIR OWN account and says '
                    'nothing about %s. Tell them you can only show their own '
                    'account; never present this as the other account, and '
                    'never say the other account has or lacks anything.'
                    % (requested[:40], requested[:40]))
        return None
    if not requested:
        return ("No client_uid was given, so this is 3D Services' OWN internal "
                "account, not any customer's. If the person asked about a "
                "client, call this tool again with client_uid set to that "
                "client's id (copy it exactly from the question). Never present "
                "this result as a client's.")
    return None


@waswa_data_bp.route('/caller', methods=['GET'])
def caller():
    who = _who()
    return reply('success', 200, 'OK', {
        'audience': _audience(),
        'is_internal': bool(who and who.get('is_internal')),
        'can_review': waswa_answers.can(who, waswa_answers.PERM_REVIEW),
        'all_clients': waswa_answers.can(who, waswa_answers.PERM_ALL_CLIENTS)})


@waswa_data_bp.route('/context', methods=['GET'])
def context():
    """The account context, with everything derived from it rendered here.

    Rendered server-side on purpose: the context holds dates and Decimals,
    and _zero_state_note tests for int/float. A JSON round trip would turn
    those into strings and quietly change which accounts get the note.
    """
    # Imported here: assistant.py is the agent, and it imports the client,
    # not this module, so there is no cycle -- but keep it obviously so.
    from .assistant import _unknown_report, _zero_state_note
    from .branding import assistant_name_for

    surface = str(request.args.get('surface') or 'mobile').strip().lower()[:20]
    ctx = build_context(_account_uid(), surface=surface, conn=_conn())
    with _conn().cursor() as cur:
        # The name the client gave its assistant (branding.py); "Waswa" if none.
        assistant_name = assistant_name_for(cur, _account_uid())
    return reply('success', 200, 'OK', {
        'assistant_name': assistant_name,
        'scope': _plain(ctx['scope']),
        # The raw slots, for the /assistant/context diagnostic. The agent
        # itself uses the rendered text below.
        'known': _plain(ctx['known']),
        'rendered': render_for_prompt(ctx),
        'zero_state_note': _zero_state_note(ctx),
        'unknown': _unknown_report(ctx),
    })


@waswa_data_bp.route('/prompt', methods=['GET'])
def prompt():
    with _conn().cursor() as cur:
        cur.execute(
            "SELECT body, version FROM dll_waswa_prompts "
            "WHERE prompt_key = 'runtime_system' AND is_active = TRUE LIMIT 1")
        row = cur.fetchone() if cur.rowcount else None
    if not row:
        return reply('error', 404, 'No active runtime prompt.', '')
    return reply('success', 200, 'OK', {'body': row[0], 'version': row[1]})


# ── Conversations ──────────────────────────────────────────────────────────

@waswa_data_bp.route('/conversations', methods=['POST'])
def open_conversation():
    """Resume the requested conversation if it is this account's, else the
    account's recent open one on this surface, else open a new one.

    new_conversation=true skips the resume: the person pressed "New chat" and
    must not be answered from turns they can no longer see.
    """
    body = _body()
    surface = str(body.get('surface') or 'mobile').strip().lower()[:20]
    requested = body.get('conversation_uid')
    fresh = body.get('new_conversation') is True
    with _conn().cursor() as cur:
        if requested and _owns_conversation(cur, requested, resumable=True):
            return reply('success', 200, 'OK',
                         {'conversation_uid': str(requested), 'resumed': True})
        # An unknown or someone else's uid is not honoured; a fresh
        # conversation is opened rather than writing into theirs.
        if not fresh:
            cur.execute(
                "SELECT conversation_uid FROM dll_waswa_conversations "
                "WHERE account_uid = %s AND surface = %s AND status = 'open' "
                "  AND last_activity_at > NOW() - (%s * INTERVAL '1 minute') "
                "ORDER BY last_activity_at DESC LIMIT 1",
                (str(_account_uid()), surface, _CONVERSATION_IDLE_MINUTES))
            if cur.rowcount:
                return reply('success', 200, 'OK',
                             {'conversation_uid': cur.fetchone()[0],
                              'resumed': True})

        account = _account(cur, _account_uid())
        root = account[0] if account else None
        conversation_uid = str(uuid.uuid4())
        cur.execute(
            "INSERT INTO dll_waswa_conversations "
            "(conversation_uid, account_uid, account_root, client_uid, surface) "
            "VALUES (%s, %s, %s, %s, %s)",
            (conversation_uid, str(_account_uid()), root, root, surface))
    return reply('success', 201, 'Created',
                 {'conversation_uid': conversation_uid, 'resumed': False})


@waswa_data_bp.route('/conversations/<conversation_uid>/messages',
                     methods=['GET'])
def history(conversation_uid):
    try:
        limit = max(1, min(int(request.args.get('limit') or 10), _MAX_HISTORY))
    except ValueError:
        limit = 10
    with _conn().cursor() as cur:
        if not _owns_conversation(cur, conversation_uid):
            return _not_found()
        # Blocked replies are included on purpose: they are server templates,
        # and dropping them left a question with no answer in the history.
        cur.execute(
            "SELECT role, content FROM dll_waswa_messages "
            "WHERE conversation_uid = %s ORDER BY turn_index DESC LIMIT %s",
            (str(conversation_uid), limit))
        rows = cur.fetchall() if cur.rowcount > 0 else []
    return reply('success', 200, 'OK', {
        'messages': [{'role': r[0], 'content': r[1]} for r in reversed(rows)]})


@waswa_data_bp.route('/conversations/<conversation_uid>/messages',
                     methods=['POST'])
def record_turn(conversation_uid):
    body = _body()
    role = body.get('role')
    content = body.get('content')
    if role not in _ROLES or not isinstance(content, str):
        return reply('error', 400, 'role must be user or assistant, and '
                     'content a string.', '')
    evidence = body.get('evidence') or []
    if not isinstance(evidence, list):
        return reply('error', 400, 'evidence must be a list.', '')
    message_uid = str(uuid.uuid4())
    columns = ['message_uid', 'conversation_uid', 'role', 'content', 'intent',
               'router_tier', 'model', 'prompt_version', 'blocked_reason',
               'latency_ms']
    values = [message_uid, str(conversation_uid), role, content,
              body.get('intent'), body.get('router_tier'), body.get('model'),
              body.get('prompt_version'), body.get('blocked_reason'),
              body.get('latency_ms')]
    conn = _conn()
    usage = [_tokens(body.get('prompt_tokens')),
             _tokens(body.get('completion_tokens'))]
    if any(n is not None for n in usage) and _has_usage_columns(conn):
        columns += ['prompt_tokens', 'completion_tokens']
        values += usage

    # ONE statement, so ONE round trip, and atomic on its own (no
    # transaction to manage on this autocommit connection): touching the
    # conversation checks it is this account's and locks it, and the turn is
    # numbered and inserted in the same statement. Two turns written at the
    # same instant can still read the same MAX: the unique index on
    # (conversation_uid, turn_index) (migration 064) refuses the second, which
    # is then numbered again with a fresh read.
    sql = (
        "WITH conv AS ("
        "  UPDATE dll_waswa_conversations SET last_activity_at = NOW() "
        "   WHERE conversation_uid = %%s AND account_uid = %%s "
        "  RETURNING conversation_uid) "
        "INSERT INTO dll_waswa_messages (%s, turn_index) "
        "SELECT %s, (SELECT COALESCE(MAX(turn_index), -1) + 1 "
        "              FROM dll_waswa_messages WHERE conversation_uid = %%s) "
        "  FROM conv RETURNING turn_index" % (
            ', '.join(columns), ', '.join(['%s'] * len(columns))))
    params = [str(conversation_uid), str(_account_uid())] + values + [str(conversation_uid)]
    with conn.cursor() as cur:
        for attempt in range(3):
            try:
                cur.execute(sql, params)
                break
            except psycopg2.errors.UniqueViolation:
                if attempt == 2:
                    raise
        if not cur.rowcount:
            return _not_found()
        if evidence:
            _insert_evidence(cur, message_uid, evidence)
    return reply('success', 201, 'Created', {'message_uid': message_uid})


def _insert_evidence(cur, message_uid, items):
    """All of a message's evidence rows in one statement."""
    rows = []
    for item in items:
        source_kind, source_ref, authority_level = (list(item) + [None] * 3)[:3]
        rows.append((str(message_uid), source_kind, source_ref, authority_level))
    psycopg2.extras.execute_values(
        cur,
        "INSERT INTO dll_waswa_evidence "
        "(message_uid, source_kind, source_ref, authority_level) VALUES %s",
        rows)


def _tokens(value):
    """A token count from the body, or None. Never negative, never absurd."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if 0 <= number < 10_000_000 else None


# Whether migration 064's token columns exist, and when that was last checked.
# Rechecked every few minutes, so the columns are picked up once the migration
# runs without a restart.
_USAGE_COLUMNS = {'present': None, 'checked': 0.0}


def _has_usage_columns(conn):
    now = time.monotonic()
    known = _USAGE_COLUMNS['present']
    if known or (known is not None and now - _USAGE_COLUMNS['checked'] < 300):
        return bool(known)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.columns "
            "WHERE table_name = 'dll_waswa_messages' "
            "AND column_name IN ('prompt_tokens', 'completion_tokens')")
        present = cur.fetchone()[0] == 2
    _USAGE_COLUMNS.update(present=present, checked=now)
    return present


# ── Limits ─────────────────────────────────────────────────────────────────
# Counted from the database, so every worker process enforces the same limit
# (the app's own rate limiter keeps its counts in each process's memory).

def _limit(name, default):
    try:
        return max(0, int(os.environ.get(name, default)))
    except ValueError:
        return default


@waswa_data_bp.route('/allowance', methods=['GET'])
def allowance():
    """May this account ask Waswa another question right now?

    {'allowed': bool, 'reason': str|None, 'retry_after': seconds|None}
    reason is one of: per_minute, per_hour, per_day, account_tokens,
    total_tokens. A limit set to 0 is off.
    """
    per_minute = _limit('WASWA_MESSAGES_PER_MINUTE', 8)
    per_hour = _limit('WASWA_MESSAGES_PER_HOUR', 60)
    per_day = _limit('WASWA_MESSAGES_PER_DAY', 300)
    account_tokens = _limit('WASWA_DAILY_TOKENS_PER_ACCOUNT', 1_000_000)
    total_tokens = _limit('WASWA_DAILY_TOKENS_TOTAL', 20_000_000)

    conn = _conn()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FILTER (WHERE m.created_at > NOW() - INTERVAL '1 minute'), "
            "       COUNT(*) FILTER (WHERE m.created_at > NOW() - INTERVAL '1 hour'), "
            "       COUNT(*) "
            "  FROM dll_waswa_messages m "
            "  JOIN dll_waswa_conversations c USING (conversation_uid) "
            " WHERE c.account_uid = %s AND m.role = 'user' "
            "   AND m.created_at > NOW() - INTERVAL '1 day'",
            (str(_account_uid()),))
        minute, hour, day = cur.fetchone()

        used_account = used_total = 0
        if (account_tokens or total_tokens) and _has_usage_columns(conn):
            cur.execute(
                "SELECT COALESCE(SUM(COALESCE(m.prompt_tokens, 0) "
                "                    + COALESCE(m.completion_tokens, 0)) "
                "         FILTER (WHERE c.account_uid = %s), 0), "
                "       COALESCE(SUM(COALESCE(m.prompt_tokens, 0) "
                "                    + COALESCE(m.completion_tokens, 0)), 0) "
                "  FROM dll_waswa_messages m "
                "  JOIN dll_waswa_conversations c USING (conversation_uid) "
                " WHERE m.role = 'assistant' "
                "   AND m.created_at >= date_trunc('day', NOW())",
                (str(_account_uid()),))
            used_account, used_total = cur.fetchone()

    checks = (
        ('per_minute', per_minute, minute, 60),
        ('per_hour', per_hour, hour, 15 * 60),
        ('per_day', per_day, day, 60 * 60),
        ('account_tokens', account_tokens, used_account, 60 * 60),
        ('total_tokens', total_tokens, used_total, 60 * 60),
    )
    for reason, ceiling, used, retry_after in checks:
        if ceiling and used >= ceiling:
            return reply('success', 200, 'OK', {
                'allowed': False, 'reason': reason, 'retry_after': retry_after})
    return reply('success', 200, 'OK',
                 {'allowed': True, 'reason': None, 'retry_after': None})


@waswa_data_bp.route('/conversations/<conversation_uid>/transparency',
                     methods=['POST'])
def log_transparency(conversation_uid):
    body = _body()
    with _conn().cursor() as cur:
        if not _owns_conversation(cur, conversation_uid):
            return _not_found()
        account = _account(cur, _account_uid())
        root = account[0] if account else None
        cur.execute(
            "INSERT INTO dll_waswa_transparency_log "
            "(entry_uid, account_uid, account_root, client_uid, "
            " conversation_uid, message_uid, entry_type, action, rationale) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (str(uuid.uuid4()), str(_account_uid()), root, root,
             str(conversation_uid), body.get('message_uid'),
             body.get('entry_type'), body.get('action'), body.get('rationale')))
    return reply('success', 201, 'Created', '')


@waswa_data_bp.route('/messages/<message_uid>/evidence', methods=['POST'])
def record_evidence(message_uid):
    items = _body().get('items') or []
    if not isinstance(items, list):
        return reply('error', 400, 'items must be a list.', '')
    with _conn().cursor() as cur:
        cur.execute(
            "SELECT 1 FROM dll_waswa_messages m "
            "JOIN dll_waswa_conversations c USING (conversation_uid) "
            "WHERE m.message_uid = %s AND c.account_uid = %s",
            (str(message_uid), str(_account_uid())))
        if not cur.rowcount:
            return reply('error', 404, 'No such message for this account.', '')
        if items:
            _insert_evidence(cur, message_uid, items)
    return reply('success', 201, 'Created', {'recorded': len(items)})


# ── Verified answers ───────────────────────────────────────────────────────

@waswa_data_bp.route('/answers/match', methods=['POST'])
def match_answers():
    question = str(_body().get('question') or '')
    with _conn().cursor() as cur:
        verified = waswa_answers.match(cur, question, _audience())
    return reply('success', 200, 'OK', {
        'verified': _plain(verified),
        'rendered': (waswa_answers.render_for_prompt(verified)
                     if verified else None)})


# ── Knowledge diagnostics ──────────────────────────────────────────────────
# For GET /assistant/knowledge, which shows exactly what retrieval returns.
# Unlike /tools/knowledge_search -- which the model drives, and which always
# drops include_unapproved -- this honours it, but only for an account that
# holds the reviewer permission, decided here from the token's account.

@waswa_data_bp.route('/knowledge/sources', methods=['GET'])
def knowledge_sources():
    return reply('success', 200, 'OK', _plain(
        waswa_knowledge.knowledge_sources(audience=_audience())))


@waswa_data_bp.route('/knowledge/search', methods=['POST'])
def knowledge_search():
    body = _body()
    query = str(body.get('query') or '').strip()
    if not query:
        return reply('error', 400, 'query is required.', '')
    who = waswa_answers.caller(_account_uid())
    audience = waswa_answers.audience_for(who)
    include_unapproved = (bool(body.get('include_unapproved'))
                          and waswa_answers.can(who, waswa_answers.PERM_REVIEW))
    result = waswa_knowledge.knowledge_search(
        query, product=body.get('product'),
        document_type=body.get('document_type'), limit=body.get('limit'),
        include_unapproved=include_unapproved, audience=audience)
    result['audience'] = audience
    result['include_unapproved'] = include_unapproved
    return reply('success', 200, 'OK', _plain(result))


# ── Tools ──────────────────────────────────────────────────────────────────

@waswa_data_bp.route('/tools/<name>', methods=['POST'])
def run_tool(name):
    """Run one tool for this account.

    strict=true is for the agent's own prefetch, which must tell "could not
    read the register" apart from "there is nothing there": the fleet
    function's FleetUnavailable becomes a 503 rather than the explanatory
    result the model is given.
    """
    body = _body()
    raw = body.get('arguments')
    arguments = {k: v for k, v in (raw if isinstance(raw, dict) else {}).items()
                 if k not in _SERVER_ONLY_ARGS}

    if name in waswa_platform.PLATFORM_TOOLS:
        # Company-wide: 3D Services staff who may read every client, only.
        who = _who()
        if not (who and who.get('is_internal')
                and waswa_answers.can(who, waswa_answers.PERM_ALL_CLIENTS)):
            result = {'found': False,
                      'reason': ('Company-wide figures and client lookup are '
                                 'only for 3D Services staff with access to '
                                 'all clients. Say you cannot share them.')}
        else:
            result = waswa_platform.dispatch(name, arguments, _conn())
        return reply('success', 200, 'OK', {'owner': 'platform',
                                               'result': _plain(result)})

    if name in waswa_drivers_fuel.TOOLS:
        who = _who()
        if who is None:
            return reply('error', 403, 'This account is not active.', '')
        if not who.get('is_internal'):
            # A client's own users (console, mobile app): their own company's
            # drivers and refills only -- the company the app's driver and
            # fuel screens use, decided here, never by the model. Any login of
            # the company may read them, as in the app.
            with _conn().cursor() as cur:
                own = resolve_client_account(cur, _account_uid())
            if not own:
                result = {'found': False,
                          'reason': ('This login is not part of a client account, '
                                     'so it has no drivers or fuel records.')}
            else:
                result = waswa_drivers_fuel.dispatch(
                    name, arguments, _conn(), {waswa_drivers_fuel.DRIVERS,
                                               waswa_drivers_fuel.FUEL},
                    only_client=own)
                asked = str(arguments.get('client_uid') or '').strip()
                if asked and asked != own and isinstance(result, dict):
                    result = dict(result, account_note=(
                        f'The id {asked[:80]} was ignored: this login can only '
                        "read its own account's drivers and fuel, and these "
                        'are its own. Say so; say nothing about the other id.'))
            return reply('success', 200, 'OK', {'owner': 'fleet',
                                                   'result': _plain(result)})
        # Every client's drivers and refills: staff who may read every client
        # AND hold drivers.monitor / fuel.monitor (as in the CMS Monitor).
        if not waswa_answers.can(who, waswa_answers.PERM_ALL_CLIENTS):
            result = {'found': False,
                      'reason': ('Driver and fuel records of clients are only '
                                 'for 3D Services staff with access to all '
                                 'clients. Say you cannot share them.')}
        else:
            allowed = waswa_drivers_fuel.allowed_for(
                who, _is_platform_admin(who.get('role'), who.get('account_type')))
            result = waswa_drivers_fuel.refusal(name, allowed)
            if result is None:
                result = waswa_drivers_fuel.dispatch(name, arguments, _conn(), allowed)
                _audit_driver_fuel_read(name, arguments)
        return reply('success', 200, 'OK', {'owner': 'platform',
                                               'result': _plain(result)})

    if name in waswa_fleet._DISPATCH:
        scope = _fleet_scope()
        if scope is None:
            return reply('error', 403, 'This account is not active.', '')
        requested = str(arguments.get('client_uid') or '').strip()
        # An account id put in a search instead of client_uid is the same
        # request, and gets the same "ignored" note (acceptance S2/S8).
        query = str(arguments.get('query') or '').strip()
        if not requested and _ACCOUNT_ID.fullmatch(query):
            requested = query
        if not scope.get('is_staff'):
            arguments.pop('client_uid', None)
        else:
            _audit_cross_client(scope, name, arguments)
        if body.get('strict'):
            try:
                result = waswa_fleet._DISPATCH[name](**arguments, scope=scope)
            except waswa_fleet.FleetUnavailable as error:
                return reply('error', 503, 'fleet_unavailable: %s' % error, '')
        else:
            result = waswa_fleet.dispatch(name, arguments, scope=scope)
        if scope.get('is_staff') and not requested and isinstance(result, dict):
            # A plate search across every client, or a unit found in another
            # client's fleet: audited like any cross-client read, and the
            # result already says whose vehicles they are.
            _audit_implicit_reads(scope, name, arguments, result)
        note = (None if _reads_named_clients(scope, result)
                else _account_note(scope, requested))
        if note and isinstance(result, dict):
            result = dict(result, account_note=note)
        return reply('success', 200, 'OK', {'owner': 'fleet',
                                               'result': _plain(result)})

    knowledge = waswa_knowledge.dispatch(name, arguments, audience=_audience())
    if knowledge is not None:
        return reply('success', 200, 'OK',
                     {'owner': 'knowledge', 'result': _plain(knowledge),
                      'authority': waswa_knowledge.authority_of(knowledge)})

    # Unknown names land here too, and get the product dispatcher's readable
    # "no such tool" answer for the model.
    return reply('success', 200, 'OK',
                 {'owner': 'products',
                  'result': _plain(waswa_products.dispatch(name, arguments))})
