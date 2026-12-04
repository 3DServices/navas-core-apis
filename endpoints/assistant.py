"""
assistant.py — Waswa AI Assistant.

Phases 1 and 2 of the Waswa build plan. What changed from the v1 proxy:

  * The account context is assembled server-side from the JWT (waswa_context),
    not taken from the client. A `context` field in the request body is now
    ignored — a client that can assert its own customer class or token balance
    can talk Waswa into saying things the account is not entitled to.
  * Conversations and messages are persisted, so intent, outcomes and the
    transparency log have somewhere to live, and history no longer depends on
    the client sending it back.
  * The runtime system prompt is read from dll_waswa_prompts (versioned), not
    from a constant in this file.
  * Pricing questions never reach a model. Appendix C records that no approved
    price list exists and Odoo is not wired; until it is, a templated hand-off
    is the honest answer and a deterministic one.
  * Product questions are answered from the PPMM tables through tool calls
    (waswa_products), never from the prompt.
  * Every answer records the evidence it was built from.
  * Portal Phase A: approved staff corrections are matched before the model
    is called and put in front of it as verified answers; document search is
    limited to what the caller's audience may read; every reply returns its
    message_uid so the app can flag it. The console endpoints live in
    waswa_console and are registered onto this blueprint.

One connection per request, passed down. Opening a connection per lookup is how
a chat turn quietly becomes a multi-second one.

The OpenRouter API key stays server-side (config.OPENROUTER_API_KEY) and is
never exposed to any client.
"""

import json
import os
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Blueprint, request, current_app

from . import waswa_app_guide
from . import waswa_console
from . import waswa_fleet
from . import waswa_knowledge
from . import waswa_products
from . import waswa_platform
from . import waswa_drivers_fuel
from . import waswa_data_auth
from .globals import reply, _extract_account_uid
from .waswa_data_client import DataApiError, DataClient
from .waswa_context import render_for_prompt
from . import waswa_v2
from config import (
    OPENROUTER_API_KEY,
    OPENROUTER_MODEL,
    OPENROUTER_SITE_URL,
    OPENROUTER_SITE_NAME,
)

assistant_bp = Blueprint("Assistant", __name__)
waswa_console.register(assistant_bp)
waswa_app_guide.register(assistant_bp)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Turns of stored history replayed to the model, to cap token spend.
_MAX_HISTORY = 10

# A new turn joins the most recent open conversation on the same surface if it
# is this fresh. Keeps multi-turn working for clients that do not yet echo the
# conversation_uid we return.
_CONVERSATION_IDLE_MINUTES = 60

# Model -> tools -> model rounds before we stop. Enough for look up a product,
# check its compatibility, answer; a model looping past that is stuck.
_MAX_TOOL_ROUNDS = 6

# Apps that send the screen the question came from: surface -> (who, app).
_SCREEN_SURFACES = {
    'cms': ('staff member', 'CMS'),
    'oliwa_console': ('customer', 'OLIWA tracking console'),
    # The mobile app sends the screen too. Without this line its module was
    # parsed, sanitised and then silently dropped, so a short question asked
    # from the Tokens screen read as if it came from nowhere.
    'mobile': ('customer', 'OLIWA mobile app'),
}

# A closing "Source: …" line names an internal document. Staff get it when a
# search actually returned something; customers never do (the documents are
# ours, not theirs, and they cannot open them). Matches plain or **bold**.
_SOURCE_LINE = re.compile(r'^\s*(?:[*_]{1,2})?source(?:s)?\s*(?:[*_]{1,2})?\s*:', re.I)


def _tidy_source_line(text, keep):
    """Drop "Source:" lines unless [keep]. Returns the cleaned text."""
    if keep:
        return text
    kept = [line for line in text.split('\n') if not _SOURCE_LINE.match(line)]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()


# Retries for a dropped connection to OpenRouter, and the pause before each.
_CONNECT_RETRIES = 2
_RETRY_BACKOFF = (0.6, 1.5)

# Busy or briefly failing upstream (429/502/503): retried the same number of
# times, waiting Retry-After when OpenRouter sends one, capped so a turn never
# sits idle for long.
_RETRY_STATUSES = frozenset({429, 502, 503})
_RETRY_AFTER_MAX = 5.0

# One model call may take this long, and a whole turn -- every model call and
# tool round together -- this long. Past the turn's budget no more tools are
# run and the model answers from what it has; a reply the person waits minutes
# for is worse than one that says what it could not check.
_CALL_TIMEOUT = 45
_TURN_SECONDS = max(30, int(os.environ.get('WASWA_TURN_SECONDS', '100') or 100))
# A tool round is only started with at least this much of the turn left.
_ROUND_RESERVE = 25

# Longest question accepted, in characters.
_MAX_MESSAGE_CHARS = max(200, int(os.environ.get('WASWA_MAX_MESSAGE_CHARS', '2000') or 2000))

# Any one tool result or fleet note handed to the model, in characters. A large
# fleet's full status used to go in whole and could overflow the model's
# context, which failed every question about it.
_TOOL_RESULT_MAX_CHARS = max(2000, int(os.environ.get('WASWA_TOOL_RESULT_MAX_CHARS', '12000') or 12000))


# A client id as staff paste it: a base64-style account id
# ('MTUzMDc1MDE2NDA0NTUyNjUy') or a UUID. Letters AND digits, so plates, IMEIs
# and ordinary words never match.
_CLIENT_ID = re.compile(
    r'\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{20,40}\b'
    r'|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b')


# Instructions every turn carries, as ONE block (they were six separate
# messages). Each paragraph is a rule a real answer once broke; the wording is
# shorter, the rules are the same:
#   vehicles     -- "why is a vehicle offline?" got a textbook answer with no
#                   lookup; ambiguous vehicles must be asked about, not guessed
#   documents    -- 2,679 approved chunks went unread because nothing said so
#   unavailable  -- a failed read was once reported as "you have no vehicles"
#   date ranges  -- unit_trips and fleet_activity cover different windows
#   totals       -- overviews listed every status but never said "5 vehicles"
#   (needs is separate: see _NEEDS_INSTRUCTION)
_STANDING_INSTRUCTIONS = (
    "VEHICLES: for any question about a vehicle, unit or trip, call unit_find "
    "first and answer from the account's actual data, never from general "
    "knowledge. If several units match, or none was named, ask which one and "
    "stop -- do not guess and do not answer generically instead. State the "
    "figures the tools return, including when a unit last reported and how "
    "long ago.\n\n"
    "DOCUMENTS: for how the platform works, a term, policy, procedure, "
    "product, billing, tokens, support or who to contact, search "
    "knowledge_search FIRST and answer from what it returns, not from general "
    "telematics knowledge: a plausible answer that is not what NAVAS does is "
    "worse than none. If it finds nothing, say so and offer someone who can "
    "help.\n\n"
    "UNAVAILABLE: if a tool result contains \"unavailable\": true, the system "
    "could not read that data. Say you cannot check it right now. Never turn "
    "it into a count, a zero or \"you have none\" -- a figure you did not read "
    "is worse than admitting the outage.\n\n"
    "DATE RANGES: trip counts, distances and fleet totals are always for a "
    "date range, and every tool result carries the from/to it used. Say the "
    "range with the figure (\"16 trips between 25 Sep and 2 Oct\", not \"16 "
    "trips last week\"). If two results cover different ranges, do not "
    "reconcile them: say what each covers.\n\n"
    "TOTALS: when you list or break down items -- vehicles by status, "
    "geofences, alerts, units -- open with the total (\"You have 5 vehicles: "
    "...\", \"You have 9 geofences: ...\"), then the breakdown. A list "
    "without its total leaves the person to count.")


# Product recommendations (upsell / downsell). Stored prompts before v10 said
# "do not raise sales opportunities" while this paragraph, added after them,
# told the model to recommend: the two contradicted each other on every turn.
# Prompt v10 carries ONE reconciled policy itself, so this paragraph is added
# only while the active prompt is older than v10 -- production, still on v9,
# behaves exactly as before until v10 is activated.
_NEEDS_INSTRUCTION = (
    "NEEDS: when someone describes a problem a product could solve (fuel "
    "loss, driver behaviour, theft, idle or misused vehicles, compliance, "
    "maintenance), call product_search with their words and recommend at "
    "most two fitting products, saying what each does for their problem and, "
    "where the account context shows it, why it suits their fleet. When "
    "someone finds it too costly, look up with app_guide_search and "
    "knowledge_search how to keep the service for less (pausing tracking on "
    "unused vehicles, turning auto-renew off, listing idle vehicles on VEBA) "
    "and suggest what fits. Either way recommend only what a tool returned, "
    "never invent a product or feature, never quote or compare prices (offer "
    "sales), and do not push: one clear suggestion with its reason.")

_PROMPT_WITH_SALES_POLICY = 10


def _standing_instructions(prompt_version):
    """The standing block for this prompt version (see _NEEDS_INSTRUCTION)."""
    try:
        has_policy = int(prompt_version or 0) >= _PROMPT_WITH_SALES_POLICY
    except (TypeError, ValueError):
        has_policy = False
    if has_policy:
        return _STANDING_INSTRUCTIONS
    return _STANDING_INSTRUCTIONS + "\n\n" + _NEEDS_INSTRUCTION


def _tools_for(all_clients, is_internal=False):
    """The tool list for this caller: the company-wide tools only for staff
    who may read every client; a customer's own drivers and fuel tools for
    customers (the data API pins those to the caller's own company).

    Everyone keeps client_uid on the fleet tools, with its short description.
    Removing it for customers was tried and measured: a customer who named
    another client's id then had it put into unit_find's search text, which
    found nothing, and was told "no vehicles registered to client X" -- a
    false statement about another account. With the parameter the data API
    drops the id and says so, and the answer is right. (The saving came from
    the long description repeated in nine tools, which is gone either way.)
    """
    if all_clients:
        return _TOOL_SPECS + waswa_platform.TOOL_SPECS + waswa_drivers_fuel.TOOL_SPECS
    if not is_internal:
        return _TOOL_SPECS + waswa_drivers_fuel.CUSTOMER_TOOL_SPECS
    return _TOOL_SPECS


def _guide_for(surface):
    """The app guide app_guide_search reads for a question from [surface]:
    the web console's for the console, the mobile app's for everything else
    (the mobile app, and the CMS, whose staff ask how customers do things)."""
    return 'oliwa-web' if surface == 'oliwa_console' else 'oliwa-mobile'


def _named_client(message):
    """The one client id in a staff question, or None (none, or several)."""
    found = {m.group(0) for m in _CLIENT_ID.finditer(message or '')}
    return found.pop() if len(found) == 1 else None


def _for_model(value):
    """[value] as JSON for the model, cut to _TOOL_RESULT_MAX_CHARS with a
    note saying so, so a long list is never read as the whole list."""
    text = json.dumps(value, default=str, ensure_ascii=False)
    if len(text) <= _TOOL_RESULT_MAX_CHARS:
        return text
    return (text[:_TOOL_RESULT_MAX_CHARS]
            + f'\n[TRUNCATED: {len(text) - _TOOL_RESULT_MAX_CHARS} more characters '
              'were not shown. This is NOT the complete result: do not count or '
              'total from it, and say the list is longer than what you can see.]')


class _Usage:
    """Tokens the model used across every call in one turn."""

    def __init__(self):
        self.prompt = 0
        self.completion = 0

    def add(self, outcome):
        usage = (outcome or {}).get('usage') or {}
        try:
            self.prompt += int(usage.get('prompt_tokens') or 0)
            self.completion += int(usage.get('completion_tokens') or 0)
        except (TypeError, ValueError):
            pass

# Product tools (Phase 2) and document retrieval (Phase 3) are one list to the
# model. Order matters a little: the product tools come first so that a question
# naming a product is answered from the approved catalogue rather than from a
# paragraph in a user-story document that happens to mention it.
_TOOL_SPECS = (waswa_products.TOOL_SPECS + waswa_knowledge.TOOL_SPECS
               + waswa_fleet.TOOL_SPECS)

# Used only if dll_waswa_prompts is unreachable — migration 030 seeds v1 there.
_FALLBACK_PROMPT = (
    "You are Waswa, the in-app assistant for OLIWA, a fleet-tracking service "
    "powered by the NAVAS IoT engine and used mainly in East Africa. Answer "
    "only from the account context you are given. Never invent numbers, "
    "prices, products or account details. If you do not have something, say "
    "so plainly and say where the user can find it."
)

_PRICING_ROUTED_REPLY = (
    "I'm not able to quote prices. Pricing depends on your country, currency "
    "and account, and it has to come from our sales team rather than from me.\n\n"
    "I can pass your requirement to them with the details you've given me, or "
    "answer anything about how your current tokens and charges work. Which "
    "would you like?"
)


# ── Pricing detection ───────────────────────────────────────────────────────
# Narrow by design. It catches acquisition pricing — what something costs to
# buy, discounts, quotes — and not questions about charges the customer already
# has, which the account context can answer and which the app offers as a quick
# reply ("Explain My Charges").

_PRICING_PATTERNS = (
    r'\bhow much (?:is|are|does|do|would|will|for)\b',
    r'\b(?:price|prices|pricing|price list|rate card|tariff)\b',
    r'\b(?:quote|quotation|pfi|proforma|pro-forma)\b',
    r'\b(?:discount|discounted|cheaper|reduce the price|best price)\b',
    r'\bcost (?:of|for|to buy|per unit|per vehicle)\b',
    r'\bwhat (?:would|will) it cost\b',
    r'\bbei gani\b',            # Swahili: how much
    r'\bgharama\b',             # Swahili: cost
)

_OWN_CHARGES_PATTERNS = (
    r'\bmy (?:charges|charge|bill|billing|invoice|balance|tokens?|account)\b',
    r'\b(?:explain|understand|why) .{0,20}(?:charged|charges|deduction|deducted)\b',
    r'\bwhy (?:is|are) my\b',
)


# How discounts are governed -- who approves one, what the policy says -- as
# opposed to how big a discount someone can have. The Sales Procedures answer
# the first ("no discount without SMU/KCM approval"), and staff need it; the
# blanket "discount" pattern above sent "what is the maximum discount a
# salesperson can give without approval?" to the canned pricing reply.
_DISCOUNT_POLICY_PATTERNS = (
    r'\b(?:approv\w*|authori[sz]\w*|sign(?:s|ed)? off|polic(?:y|ies)|rules?|'
    r'process|procedure|who (?:can|may))\b',
)

# Asking for an amount stays pricing even when the words above appear.
_PRICE_AMOUNT_PATTERNS = tuple(
    p for p in _PRICING_PATTERNS if 'discount' not in p)


def _is_pricing_enquiry(text, audience='everyone'):
    """True when the question asks what something costs.

    A customer asking about discounts at all is routed to sales: how far a
    salesperson may go is not something to hand a buyer. Staff asking how
    discounts are approved get an answer from the documents.
    """
    lowered = (text or '').lower()
    for pattern in _OWN_CHARGES_PATTERNS:
        if re.search(pattern, lowered):
            return False
    if (audience == 'staff'
            and any(re.search(p, lowered) for p in _DISCOUNT_POLICY_PATTERNS)
            and not any(re.search(p, lowered) for p in _PRICE_AMOUNT_PATTERNS)):
        return False
    for pattern in _PRICING_PATTERNS:
        if re.search(pattern, lowered):
            return True
    return False


# ── Persistence helpers ─────────────────────────────────────────────────────
# The chat route holds no database connection: each of these asks the data API
# (endpoints/waswa_data_api.py) through the turn's DataClient. All swallow their
# own errors: a logging failure must never cost the user an answer; it costs
# us a row, and the gap shows up in the log.

def _active_prompt(data):
    """(body, version) of the active runtime prompt, or the fallback."""
    try:
        return data.prompt()
    except DataApiError:
        return _FALLBACK_PROMPT, None


def _resume_or_open_conversation(data, surface, requested_uid, fresh=False):
    """A conversation_uid, resuming the caller's recent one unless [fresh]
    (the person pressed "New chat"). The data API decides whose conversations
    those are, from the token."""
    try:
        return data.open_conversation(surface, requested_uid, fresh=fresh)
    except DataApiError as error:
        _log('conversation not opened: %s', error)
        return None


def _stored_history(data, conversation_uid, limit=_MAX_HISTORY):
    """Prior turns as OpenRouter-style role/content dicts, oldest first."""
    if not conversation_uid:
        return []
    try:
        return _trim_history(data.history(conversation_uid, limit))
    except DataApiError as error:
        _log('history not read: %s', error)
        return []


# Older answers in the history are cut to this many characters; the latest
# answer is kept whole, because a follow-up ("the second one", "which one?")
# usually refers to it. A long fleet list from three turns ago was otherwise
# sent again, in full, with every later model call.
_HISTORY_ANSWER_CHARS = 1200


def _trim_history(messages):
    last_answer = max((i for i, m in enumerate(messages)
                       if m.get('role') == 'assistant'), default=None)
    out = []
    for i, message in enumerate(messages):
        content = str(message.get('content') or '')
        if (message.get('role') == 'assistant' and i != last_answer
                and len(content) > _HISTORY_ANSWER_CHARS):
            message = dict(message, content=content[:_HISTORY_ANSWER_CHARS]
                           + ' [... earlier answer shortened]')
        out.append(message)
    return out


def _record_turn(data, conversation_uid, role, content, **fields):
    """Append a message. Returns its message_uid, or None if it could not be
    stored (in which case the turn still proceeds)."""
    if not conversation_uid:
        return None
    try:
        return data.record_turn(conversation_uid, role, content, **fields)
    except DataApiError as error:
        _log('turn not recorded: %s', error)
        return None


def _record_evidence(data, message_uid, items):
    """items: list of (source_kind, source_ref, authority_level)."""
    if not message_uid or not items:
        return
    try:
        data.record_evidence(message_uid, items)
    except DataApiError as error:
        _log('evidence not recorded: %s', error)


def _log_transparency(data, entry_type, conversation_uid, message_uid,
                      action=None, rationale=None):
    if not conversation_uid:
        return
    try:
        data.log_transparency(conversation_uid, entry_type, message_uid,
                              action=action, rationale=rationale)
    except DataApiError as error:
        _log('transparency entry not written: %s', error)


# ── Model call ──────────────────────────────────────────────────────────────

# User-facing text per OpenRouter failure. The detail (status, OpenRouter's own
# error message) goes to the server log instead: a customer should not be told
# the account is out of credits, but whoever reads the log must be.
_OPENROUTER_FAILURES = {
    400: (502, 'The assistant could not process that request.'),
    401: (503, 'The assistant is not configured correctly. Please try again later.'),
    402: (503, 'The assistant is temporarily unavailable. Please try again later.'),
    403: (503, 'The assistant is not configured correctly. Please try again later.'),
    408: (504, 'The assistant took too long to respond.'),
    429: (503, 'The assistant is busy right now. Please try again in a moment.'),
}


def _log(message, *args):
    """Waswa's OpenRouter diagnostics, at WARNING so they show in the Flask
    console without any logging configuration."""
    current_app.logger.warning('[waswa] ' + message, *args)


def _openrouter_error_detail(resp):
    """OpenRouter's own error text, for the log — never for the customer."""
    try:
        err = (resp.json() or {}).get('error') or {}
        detail = err.get('message') or str(err)
        meta = err.get('metadata')
        if meta:
            detail = f'{detail} | metadata={meta}'
    except ValueError:
        detail = resp.text
    return (detail or '').strip()[:500]


# Waswa answered 26 of its first 40 real questions with no lookup at all:
# confident prose about token packs, support contacts and offline vehicles,
# none of it read from NAVAS. The cause was not the wording of the prompt —
# the tools were declared, described and ignored. So the question is no longer
# "does this turn need a lookup?" but "is there any reason NOT to look?".
#
# Hence the inversion: everything forces a tool call except social turns,
# which have nothing to look up. Keep this list short and literal. A missed
# lookup produces an invented answer a customer cannot tell from a correct
# one; a needless lookup costs one round trip and returns "found: false".
# Those are not symmetrical mistakes.
_NO_LOOKUP = re.compile(
    r"^\s*(hi|hey|hello|yo|good\s+(morning|afternoon|evening|day)|"
    r"thanks?|thank\s+you|thx|cheers|ok(ay)?|alright|got\s+it|understood|"
    r"sure|fine|great|nice|cool|perfect|lovely|"
    r"yes|yeah|yep|yup|no|nope|"
    r"bye|goodbye|see\s+you|later|good\s?night)"
    r"[\s!.,:;)\u2019']*$", re.I)


def _needs_lookup(message):
    """True unless the turn is pure pleasantry.

    Inverted on purpose: see the comment above. When in doubt, look it up.
    """
    text = (message or '').strip()
    if not text:
        return False
    return not _NO_LOOKUP.match(text)

# Vehicle-shaped questions. Narrower than _needs_lookup on purpose: that gate
# also fires for tokens and charges, which waswa_context already carries, and a
# fleet read for "what is my balance" would be two wasted queries.
# "Is anything running right now" -- answerable only from heartbeats, never
# from a subscription status or a trip record.
_LIVENESS_QUESTION = re.compile(
    r"\b(online|offline|reporting|live|active now|still (on|going|running)|"
    r"last seen|disconnected|not showing|connected|transmitting)\b", re.I)

# "How many are moving / parked / idling" -- answerable only from each unit's
# latest live report under the fleet status rule, never from heartbeats (a
# parked vehicle reports too) or trip records.
# Only about the fleet, not one unit: "Who is driving UBK 415T?" or "Why has
# tracking stopped?" would otherwise read the whole fleet's state.
_MOTION_QUESTION = re.compile(
    r"^(?=.*\b(moving|in motion|on the move|driving|parked|idl(e|ing)|stopped|"
    r"stationary)\b)"
    r"(?=.*\b(how many|which|list|count|any(thing|one)?|all|fleet|vehicles|"
    r"units|trucks|cars|lorries|bikes)\b)", re.I | re.S)

_FLEET_QUESTION = re.compile(
    r"\b(unit|units|vehicle|vehicles|truck|lorry|car|bike|boda|fleet|"
    r"trip|trips|route|journey|mileage|odometer|driver|"
    r"offline|online|reporting|disconnected|not showing|last seen|"
    r"moving|parked|idle|stopped|speed|speeding|overspeed|"
    r"where is|where was|location|position|geofence)\b", re.I)


def _plate_or_imei(message):
    """The vehicle the person named, or None.

    Plates here look like UBF 364U or UBJ916W; an IMEI is fifteen digits. Both
    are passed to unit_find as a query, which matches on name, plate, VIN,
    make, model and IMEI, so a near miss still finds the unit.
    """
    text = str(message or '')
    imei = re.search(r"\b\d{15}\b", text)
    if imei:
        return imei.group(0)
    plate = re.search(r"\b[A-Z]{2,3}\s?\d{3}\s?[A-Z]?\b", text)
    return plate.group(0).strip() if plate else None


# Slots where nothing held means the person cannot do something, so the
# answer needs a next step. open_incidents is not here: no open incidents is
# good news and a complete answer by itself.
_BLOCKING_WHEN_EMPTY = ('token_balance_and_burn_rate',
                        'asset_count_and_types',
                        'active_products')


def _holds_nothing(value):
    """True when a resolved slot says the customer holds none of something."""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower().startswith('none')
    if isinstance(value, (list, tuple)):
        return len(value) == 0
    if isinstance(value, dict):
        numbers = [v for v in value.values()
                   if isinstance(v, (int, float)) and not isinstance(v, bool)]
        return bool(numbers) and all(x == 0 for x in numbers)
    return False


def _zero_state_note(context):
    """A system note for an account that holds nothing.

    Why: a customer with two payments recorded against their account, and no
    token packs, asked how many tokens they had on three separate days. Each
    time Waswa answered "your account doesn't have any token packs yet" and
    stopped. That is correct and it is useless -- the reason they had none
    was sitting one context slot away, in payments.

    This does NOT interpret a payment status. Whether "pending" means
    awaiting settlement or stuck is the business's to define, and
    _payment_history refuses to guess for the same reason. The note states
    that records exist and what they are labelled, nothing more.

    Returns a note, or None when the account holds something.
    """
    known = (context or {}).get('known') or {}
    empty = [slot for slot in _BLOCKING_WHEN_EMPTY
             if slot in known and _holds_nothing(known[slot])]
    if not empty:
        return None

    lines = [
        "This account holds nothing in: %s." % ', '.join(empty),
        "Reporting that is correct and you must not soften it or invent a "
        "holding. But do not stop there: an answer of 'you have none' with "
        "nothing after it leaves the person with nowhere to go.",
    ]

    standing = known.get('payment_standing')
    recent = (standing or {}).get('recent_payments') if isinstance(
        standing, dict) else None
    if recent:
        listed = '; '.join(
            '%s recorded as %s' % (r.get('date', 'date unrecorded'),
                                   r.get('status', 'unrecorded'))
            for r in recent[:3])
        lines.append(
            "Payments ARE on record for this account: %s. Say so, with the "
            "dates and the status exactly as labelled above. Do NOT say what "
            "a status means, do not say a payment will or will not complete, "
            "and do not promise a timeframe -- you do not know. Offer to put "
            "them in touch with someone who can check it." % listed)
    else:
        lines.append(
            "No payments are on record either. Say that plainly and offer who "
            "can help them get started. Never quote a price or a cost.")

    return '\n'.join(lines)


class _FleetUnavailable(Exception):
    """The data API could not read the vehicle register (its 503). Kept apart
    from every other failure, as waswa_fleet.FleetUnavailable was: "could not
    look" must never reach the model as "there is nothing there"."""


def _strict_fleet_read(data, tool_name, arguments):
    """One fleet read for the prefetch, through the data API."""
    try:
        return data.tool(tool_name, arguments, strict=True)['result']
    except DataApiError as error:
        if error.status == 503:
            raise _FleetUnavailable(error.message)
        raise


def _prefetch_fleet(message, data, client_uid=None):
    """Read the account's fleet before the model is asked anything.

    Returns (notes, evidence) — notes are system messages to append, evidence
    are rows for the trail so the audit shows a real lookup rather than "nothing
    but the standing account context".

    At most two reads: which vehicles exist, and if the person named exactly one,
    how it is doing. Everything else stays a tool call, because a range of trips
    or a route probe is too expensive to do speculatively.
    """
    # Staff asking about a named client: read THAT client, not 3D Services'
    # own account (the data API decides whether the caller may).
    def read(tool_name, arguments):
        if client_uid:
            arguments = dict(arguments, client_uid=client_uid)
        return _strict_fleet_read(data, tool_name, arguments)

    notes, evidence = [], []
    if not _FLEET_QUESTION.search(str(message or '')):
        return notes, evidence

    named = _plate_or_imei(message)
    try:
        found = read(
            'unit_find', {'query': named} if named else {})
    except _FleetUnavailable as error:
        _log('fleet prefetch: register unreachable (%s)', error)
        notes.append(
            "The vehicle register could not be read just now. This is a fault "
            "on our side and says NOTHING about what this account owns. Tell "
            "the person you cannot check their vehicles at the moment. Do not "
            "say they have none and do not give a count.")
        evidence.append(('fleet', 'unit_find(unavailable)', 1))
        return notes, evidence
    except Exception as error:      # noqa: BLE001 - never break the turn
        _log('fleet prefetch failed: %s: %s', error.__class__.__name__, error)
        return notes, evidence

    if found.get('searched_all_clients'):
        # Staff with access to every client, a plate or IMEI and no client
        # named: the match came from every client's fleet.
        evidence.append(('fleet', f'unit_find({named}, prefetched, all clients)', 1))
        notes.append(
            "Vehicles matching what they named, searched across ALL clients "
            "just now (staff). Each carries its client: say which client a "
            "vehicle belongs to, and never present it as 3D Services' own:\n"
            + _for_model(found))
    else:
        evidence.append(('fleet', f'unit_find({named or "all"}, prefetched)', 1))
        notes.append(
            "This account's own vehicles, read from the database just now — not "
            "from the screen, and not from your training. Answer from these "
            "figures:\n" + _for_model(found))

    # One named vehicle, unambiguous: fetch how it is doing too, since that is
    # what "why is it offline" and "where is it" both need.
    units = found.get('units') or []
    if named and found.get('found') and len(units) == 1:
        imei = units[0].get('imei')
        if imei:
            try:
                status = read('unit_status', {'imei': imei})
            except _FleetUnavailable as error:
                _log('status prefetch: unreachable (%s)', error)
                status = None
            except Exception as error:      # noqa: BLE001
                _log('status prefetch failed: %s', error)
                status = None
            if status:
                evidence.append(('fleet', f'unit_status({imei}, prefetched)', 1))
                notes.append(
                    "Its current state, measured just now. last_reported_at and "
                    "last_position.at are LOCAL times. State these figures; if a "
                    "field is null say it could not be read rather than filling "
                    "the gap:\n" + _for_model(status))
    elif named and len(units) > 1:
        # Only an ambiguity when they actually named a vehicle. Without the
        # `named` guard this fired on every fleet-wide question too --
        # telling the model to ask which vehicle they meant when they had
        # asked about all of them.
        notes.append(
            "More than one vehicle matches what they said. Ask which one, "
            "naming the candidates above, and stop there.")

    # A question about what is running NOW needs every unit's heartbeat, not
    # one unit's. Reading them here means the model cannot answer from a
    # sample: the whole fleet's state is already in front of it.
    if _LIVENESS_QUESTION.search(str(message or '')) and len(units) > 1:
        try:
            live = read('fleet_liveness', {})
        except _FleetUnavailable as error:
            _log('liveness prefetch: unreachable (%s)', error)
            notes.append(
                "The heartbeat registry could not be read just now. Say you "
                "cannot tell which vehicles are reporting at the moment. Do "
                "NOT fall back to the subscription status: 'active' there is "
                "a billing state and says nothing about whether a vehicle is "
                "transmitting.")
            evidence.append(('fleet', 'fleet_liveness(unavailable)', 1))
        except Exception as error:      # noqa: BLE001 - never break the turn
            _log('liveness prefetch failed: %s: %s',
                 error.__class__.__name__, error)
        else:
            evidence.append(('fleet', 'fleet_liveness(all, prefetched)', 1))
            notes.append(
                "Which units are reporting right now, every one of them "
                "measured just now. Answer the count from these figures and "
                "no others. A unit under could_not_read was not reached and "
                "must not be called offline. Never describe a unit as "
                "reporting or online if its hours_since_last_report says "
                "otherwise:\n" + _for_model(live))

    # Moving / parked / idling NOW: the whole fleet's state, by the rule the
    # dashboard and Live Monitoring use. Without it the model counted units
    # that were reporting and called them moving (4 against Live
    # Monitoring's 2).
    if _MOTION_QUESTION.search(str(message or '')) and len(units) > 1:
        try:
            motion = read('fleet_status', {})
        except _FleetUnavailable as error:
            _log('motion prefetch: unreachable (%s)', error)
            notes.append(
                "Live positions could not be read just now. Say you cannot "
                "tell which vehicles are moving at the moment. Do NOT count "
                "reporting units or trips as moving.")
            evidence.append(('fleet', 'fleet_status(unavailable)', 1))
        except Exception as error:      # noqa: BLE001 - never break the turn
            _log('motion prefetch failed: %s: %s',
                 error.__class__.__name__, error)
        else:
            evidence.append(('fleet', 'fleet_status(all, prefetched)', 1))
            notes.append(
                "What every unit is doing right now, measured just now by the "
                "rule the dashboard and Live Monitoring use. Answer moving / "
                "idling / parked / offline counts from these figures and no "
                "others; reporting is not moving. A unit under unread was not "
                "reached and must not be called offline:\n"
                + _for_model(motion))

    return notes, evidence


def _call_model(messages, allow_tools=True, force_tools=False, deadline=None,
                tools=None):
    """One round trip to OpenRouter.

    With allow_tools=False the tools stay declared (earlier turns in
    `messages` may reference them) but tool_choice='none' makes the model
    answer in text. Used when the tool-round budget runs out.

    [deadline]: time.monotonic() by which the whole turn must be done; the
    call's timeout shrinks to fit, and no call starts once it has passed.

    Returns {'status': 'ok', 'message': ..., 'finish_reason': ..., 'usage': ...}
    or {'status': 'error', 'code': ..., 'message': <user-facing text>}.
    Every error is logged with its real cause.
    """
    payload = {
        "model": OPENROUTER_MODEL,
        "messages": messages,
        "tools": tools or _TOOL_SPECS,
        "max_tokens": 1200,
        "temperature": 0.3,
    }
    if not allow_tools:
        payload["tool_choice"] = "none"
    elif force_tools:
        # "required" = call SOMETHING. Which tool is still the
        # model's choice; answering without looking is not.
        payload["tool_choice"] = "required"

    # What actually goes out. Four account-data questions once produced zero
    # tool calls, and from the outside that is indistinguishable between "the
    # code is not running", "the gate said no" and "the model ignored us".
    # One line removes the guessing.
    _log('-> model: %s tools, tool_choice=%s', len(payload['tools']),
         payload.get('tool_choice', 'auto (not forced)'))

    # A dropped connection (RemoteDisconnected, SSL EOF, reset) is usually a
    # blip on the network between here and OpenRouter, so it is retried a
    # couple of times before the person sees an error. So is HTTP 429/502/503
    # (busy or briefly failing upstream), after Retry-After or a short pause,
    # while the turn has time for it. A timeout is not retried: the model may
    # still be working, and waiting twice is worse than saying so.
    too_slow = {'status': 'error', 'code': 504,
                'message': 'Waswa took too long to answer. Please try again.'}
    resp = None
    for attempt in range(1 + _CONNECT_RETRIES):
        timeout = _CALL_TIMEOUT
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout < 3:
                _log('turn time budget spent before a model call (model=%s)',
                     OPENROUTER_MODEL)
                return too_slow
        try:
            resp = requests.post(
                OPENROUTER_URL,
                headers={
                    "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                    "HTTP-Referer": OPENROUTER_SITE_URL,
                    "X-Title": OPENROUTER_SITE_NAME,
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
        except requests.Timeout:
            _log('OpenRouter timed out after %.0fs (model=%s)', timeout,
                 OPENROUTER_MODEL)
            return too_slow
        except requests.RequestException as error:
            if attempt < _CONNECT_RETRIES:
                _log('OpenRouter connection dropped (%s), retrying %s/%s',
                     error.__class__.__name__, attempt + 1, _CONNECT_RETRIES)
                time.sleep(_RETRY_BACKOFF[attempt])
                continue
            _log('OpenRouter unreachable after %s attempts: %s: %s',
                 attempt + 1, error.__class__.__name__, error)
            return {'status': 'error', 'code': 502,
                    'message': "Waswa couldn't reach its AI service just now "
                               "(a network drop). Please try again."}
        if resp.status_code in _RETRY_STATUSES and attempt < _CONNECT_RETRIES:
            wait = _retry_after(resp, _RETRY_BACKOFF[attempt])
            if deadline is None or time.monotonic() + wait + 3 < deadline:
                _log('OpenRouter HTTP %s, retrying in %.1fs (%s/%s)',
                     resp.status_code, wait, attempt + 1, _CONNECT_RETRIES)
                time.sleep(wait)
                continue
        break

    if resp.status_code != 200:
        _log('OpenRouter HTTP %s (model=%s): %s', resp.status_code,
             OPENROUTER_MODEL, _openrouter_error_detail(resp))
        code, message = _OPENROUTER_FAILURES.get(
            resp.status_code,
            (502, 'The assistant is unavailable right now.'))
        return {'status': 'error', 'code': code, 'message': message}

    try:
        body = resp.json()
    except ValueError:
        _log('OpenRouter returned non-JSON with HTTP 200: %s', resp.text[:300])
        return {'status': 'error', 'code': 502,
                'message': 'The assistant returned an unreadable response.'}

    # OpenRouter can answer 200 with an error object when the upstream
    # provider fails after the request was accepted.
    if body.get('error'):
        _log('OpenRouter error in a 200 body (model=%s): %s',
             OPENROUTER_MODEL, str(body['error'])[:500])
        return {'status': 'error', 'code': 502,
                'message': 'The assistant is unavailable right now.'}

    choices = body.get("choices") or []
    if not choices:
        _log('OpenRouter returned no choices: %s', str(body)[:300])
        return {'status': 'error', 'code': 502,
                'message': 'The assistant returned no response.'}

    return {'status': 'ok',
            'message': choices[0].get("message") or {},
            'finish_reason': choices[0].get("finish_reason"),
            'usage': body.get('usage') or {}}


def _retry_after(resp, default):
    """Seconds to wait before retrying [resp]: its Retry-After if it gave a
    number of seconds, else [default]; never more than _RETRY_AFTER_MAX."""
    try:
        wait = float(resp.headers.get('Retry-After', ''))
    except (TypeError, ValueError):
        wait = default
    return max(0.0, min(wait, _RETRY_AFTER_MAX))


def _evidence_arg(arguments):
    """The argument worth recording beside a tool name in the evidence trail."""
    if not arguments:
        return ''
    for key in ('name', 'product_name', 'names', 'capability', 'text',
                'query', 'service_type', 'asset_type', 'document_type'):
        if key in arguments:
            value = arguments[key]
            if isinstance(value, (list, tuple)):
                return ', '.join(str(v) for v in value)[:80]
            return str(value)[:80]
    return ', '.join(f'{k}={v}' for k, v in list(arguments.items())[:2])[:80]


def _unknown_report(context):
    """context_unknown as [{slot, reason}] — the reason is what makes an empty
    slot diagnosable rather than merely absent.

    Nothing is filtered out. An earlier version hid keys beginning with an
    underscore, which is where the assembly error was being stored, so the one
    field that explained a failure was the one field never shown.
    """
    return [
        {'slot': slot, 'reason': reason}
        for slot, reason in sorted(context.get('unknown', {}).items())
    ]


# Up to 35 characters, as branding_rules.NAME_MAX allows.
_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z0-9 '\-]{1,34}$")


def _assistant_name(context):
    """The client's name for the assistant, from the account context; "Waswa"
    when there is none or it does not look like one (it goes into the prompt,
    so nothing but a plain name is let through)."""
    name = str((context or {}).get('assistant_name') or '').strip()
    return name if _NAME_OK.match(name) else 'Waswa'


def _fetch_context(store, surface):
    """The account context from the data API, or a context that says why
    there is none. Never raises: like build_context, a failure degrades the
    context, not the turn."""
    try:
        return store.context(surface)
    except DataApiError as error:
        _log('account context not read: %s', error)
        reason = 'the data API could not assemble it just now'
        degraded = {'known': {'surface': surface},
                    'unknown': {'context_assembly': reason}}
        return {'scope': {}, 'rendered': render_for_prompt(degraded),
                'zero_state_note': None, 'unknown': _unknown_report(degraded)}


_LIMIT_MESSAGES = {
    'per_minute': "You're sending questions faster than Waswa can answer. "
                  "Please wait a minute and try again.",
    'per_hour': "You've asked Waswa a lot of questions this hour. Please try "
                "again a little later.",
    'per_day': "You've reached today's limit of questions to Waswa. Please "
               "try again tomorrow.",
    'account_tokens': "You've reached today's limit for Waswa. Please try "
                      "again tomorrow.",
    'total_tokens': "Waswa is not taking new questions just now. Please try "
                    "again later.",
}


def _over_limit(outcome):
    """A 429 reply when this account may not ask again yet, else None.
    [outcome] is (allowance, error) from _in_parallel.

    If the limits cannot be read the question goes ahead and the failure is
    logged: an outage of the counter must not become an outage of Waswa.
    """
    allowance, error = outcome
    if error is not None:
        _log('limits not read, allowing this turn: %s', error)
        return None
    allowance = allowance or {}
    if allowance.get('allowed', True):
        return None
    reason = allowance.get('reason') or 'per_minute'
    _log('turn refused: limit %s reached', reason)
    resp, status = reply('error', 429, _LIMIT_MESSAGES.get(
        reason, _LIMIT_MESSAGES['per_minute']),
        {'limit': reason, 'retry_after': allowance.get('retry_after')})
    if allowance.get('retry_after'):
        resp.headers['Retry-After'] = str(int(allowance['retry_after']))
    return resp, status


def _in_parallel(**jobs):
    """Run independent data API calls at the same time.

    {name: callable} -> {name: (result, error)}; error is the DataApiError a
    job raised, else None. Any other exception is a bug and is re-raised.
    Each job runs inside this app's context, so the helpers' logging works.
    """
    app = current_app._get_current_object()

    def run(job):
        with app.app_context():
            try:
                return job(), None
            except DataApiError as error:
                return None, error

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(run, job) for name, job in jobs.items()}
    return {name: future.result() for name, future in futures.items()}


# ── Endpoints ───────────────────────────────────────────────────────────────

@assistant_bp.route("/assistant/context", methods=["GET", "POST"])
def AssistantContext():
    """What Waswa knows about the caller, and what it does not, with reasons.

    Diagnostic: it returns only the caller's own context, resolved from their
    own token, so it exposes nothing they cannot already see. Use it to tell an
    empty account apart from a broken query.

    Read-only, and accepts POST as well as GET purely so that a REST client
    left on POST from /assistant/chat does not answer 405 instead of the
    diagnosis you came for.
    """
    account_uid = _extract_account_uid()
    if not account_uid:
        return reply("error", 401, "Authentication required.", "")

    # Through the data API, like the chat itself, so this shows what the
    # agent is actually given rather than a second, parallel reading.
    try:
        context = DataClient(waswa_data_auth.mint(account_uid)).context(
            'diagnostic')
    except DataApiError as error:
        return reply("error", error.status or 502,
                     "The data API could not assemble the context: %s"
                     % error.message, "")
    return reply("success", 200, "OK", {
        "scope": context['scope'],
        "known": context['known'],
        "unknown": context['unknown'],
    })


@assistant_bp.route("/assistant/knowledge", methods=["GET", "POST"])
def AssistantKnowledge():
    """Exactly what a knowledge_search tool call would hand the model.

    The counterpart to /assistant/context, and for the same reason: when an
    answer is wrong, this separates "retrieval returned the wrong paragraph"
    from "retrieval was right and the model misread it". Without it the two
    look identical from outside.

    With no q, it lists the documents Waswa can draw on.

        GET /assistant/knowledge
        GET /assistant/knowledge?q=what+is+in+the+add-on+apps+library
        GET /assistant/knowledge?q=fuel&include_unapproved=true

    include_unapproved is why this endpoint is worth having before anything is
    approved: it shows what retrieval WOULD find, so the corpus can be checked
    before it is switched on for customers. It is a diagnostic only — the chat
    path has no way to set it.
    """
    account_uid = _extract_account_uid()
    if not account_uid:
        return reply("error", 401, "Authentication required.", "")

    # Through the data API, which applies the same audience the chat path
    # would use for this person, so the diagnostic shows what Waswa would
    # really see. Whether unapproved documents may be shown is decided there
    # too: a reviewer's tool, not everyone's.
    store = DataClient(waswa_data_auth.mint(account_uid))

    payload = request.get_json(silent=True) or {}
    query = (request.args.get('q') or payload.get('query') or '').strip()
    flag = str(request.args.get('include_unapproved')
               or payload.get('include_unapproved') or '').lower()
    try:
        if not query:
            return reply("success", 200, "OK", store.knowledge_sources())
        result = store.knowledge_search(
            query,
            product=request.args.get('product') or payload.get('product'),
            document_type=(request.args.get('document_type')
                           or payload.get('document_type')),
            limit=request.args.get('limit') or payload.get('limit'),
            include_unapproved=flag in ('1', 'true', 'yes'),
        )
    except DataApiError as error:
        return reply("error", error.status or 502,
                     "The data API could not run the search: %s"
                     % error.message, "")
    return reply("success", 200, "OK", result)


@assistant_bp.route("/assistant/chat", methods=["POST"])
def AssistantChat():
    try:
        account_uid = _extract_account_uid()
        if not account_uid:
            return reply("error", 401, "Authentication required.", "")

        payload = request.get_json(silent=True) or {}
        data = payload.get("data") or {}

        user_message = str(data.get("message", "")).strip()
        if not user_message:
            return reply("error", 400, "A message is required.", "")
        if len(user_message) > _MAX_MESSAGE_CHARS:
            return reply("error", 400,
                         f"Please keep your question under {_MAX_MESSAGE_CHARS} "
                         "characters.", "")
        # Everything this turn does -- every model call and tool round --
        # must finish by this time.
        deadline = time.monotonic() + _TURN_SECONDS
        usage = _Usage()

        surface = str(data.get("surface") or "mobile").strip().lower()[:20]
        # The CMS screen a staff question came from ("Billing", "SIM Cards"),
        # so a short question is read in that context. Context only: it grants
        # nothing and is never trusted for access. Letters, digits, spaces and
        # a little punctuation, 60 characters at most.
        module = re.sub(r"[^A-Za-z0-9 &/+.\-]", "", str(data.get("module") or ""))[:60].strip()

        requested_conversation = data.get("conversation_uid")
        start_fresh = data.get("new_conversation") is True
        # data.get("context") and data.get("history") are accepted for
        # backward compatibility and deliberately ignored — see the module
        # docstring. Both are resolved server-side.

        # No database connection from here on. Everything this turn reads or
        # writes goes through the data API, with a token that acts for the
        # account just authenticated and for nothing else.
        store = DataClient(waswa_data_auth.mint(account_uid))

        # Who this is decides what Waswa may read to them: staff-only
        # documents and corrections reach staff, never a fleet customer. The
        # data API applies the same audience to every search and correction
        # itself; here it shapes the wording and the pricing check below.
        # Who is asking, and whether they may ask now: read at the same time.
        early = _in_parallel(caller=store.caller, allowance=store.allowance)
        caller_info, error = early['caller']
        if error is not None:
            # The narrower answer: unable to tell, treat as a customer.
            _log('caller not read, treating as customer: %s', error)
            caller_info = {}
        audience = caller_info.get('audience') or 'everyone'
        is_internal = bool(caller_info.get('is_internal'))
        # Staff who may read any client and named exactly one in the question:
        # fleet calls that leave client_uid out get it, rather than reading
        # 3D Services' own account and presenting that as the client's.
        named_client = (_named_client(user_message)
                        if is_internal and caller_info.get('all_clients') else None)
        # Company-wide figures and client lookup: offered only to staff who
        # may read every client (the data API refuses anyone else anyway).
        all_clients = bool(is_internal and caller_info.get('all_clients'))
        turn_tools = _tools_for(all_clients, is_internal)

        # ── agent version ────────────────────────────────────────────
        # v2 can be picked per request so the eval harness can score both
        # versions in one pass, with no restart between them -- but only by
        # 3D Services reviewers. Anyone else gets the configured version, so
        # a customer cannot step around the v2 checks by asking for v1.
        agent_version = os.environ.get("WASWA_AGENT_VERSION", "v1")
        if data.get("agent_version") and is_internal and caller_info.get('can_review'):
            agent_version = data.get("agent_version")
        agent_version = str(agent_version).strip().lower()
        if agent_version not in ('v1', 'v2'):
            agent_version = 'v1'
        _v2 = (agent_version == 'v2')

        # Limits, before anything is recorded or any model is called: how
        # often this account may ask, and how many model tokens it and the
        # whole platform may use today (waswa_data_api.allowance).
        refused = _over_limit(early['allowance'])
        if refused:
            return refused

        # Everything else the turn needs before the model, read at the same
        # time rather than one after another: each is a separate data API
        # request, and in a row they were most of a turn's wait.
        def conversation_steps():
            uid = _resume_or_open_conversation(
                store, surface, requested_conversation, fresh=start_fresh)
            # Prior turns BEFORE recording this one, or the new message would
            # appear twice in what we send the model.
            past = _stored_history(store, uid)
            _record_turn(store, uid, 'user', user_message)
            return uid, past

        setup = _in_parallel(
            context=lambda: _fetch_context(store, surface),
            conversation=conversation_steps,
            prompt=lambda: _active_prompt(store),
            matched=lambda: store.match_answers(user_message))
        context = setup['context'][0]
        conversation_uid, history = setup['conversation'][0] or (None, [])
        if setup['conversation'][1] is not None:
            raise setup['conversation'][1]

        # Pricing never reaches a model.
        if _is_pricing_enquiry(user_message, audience):
            message_uid = _record_turn(
                store, conversation_uid, 'assistant', _PRICING_ROUTED_REPLY,
                intent='pricing_enquiry', router_tier=1,
                blocked_reason='pricing_not_available')
            _log_transparency(
                store, 'blocked_action', conversation_uid, message_uid,
                action='state_price',
                rationale='No approved price book; Odoo pricing not wired. '
                          'Routed to sales per the master prompt (Appendix C).')
            return reply("success", 200, "OK", {
                "reply": _PRICING_ROUTED_REPLY,
                "model": None,
                "conversation_uid": conversation_uid,
                "message_uid": message_uid,
                "verified_answers": [],
                "intent": "pricing_enquiry",
                "router_tier": 1,
                "evidence": [],
                "context_unknown": context['unknown'],
            })

        if not OPENROUTER_API_KEY:
            return reply(
                "error", 503,
                "The assistant is not configured yet. Please try again later.",
                "",
            )

        prompt_body, prompt_version = setup['prompt'][0]

        # What the fleet tools may read is no longer decided here. The data
        # API builds that scope from the token's account on every tool call,
        # so nothing in the conversation -- or in this process -- can widen it.

        # Corrections first. Matched here, before the model, rather than
        # offered as a tool: a correction exists because the model got this
        # wrong once, so it is not left to the model to remember to look.
        verified, verified_note = [], None
        matched, error = setup['matched']
        if error is None:
            verified = (matched or {}).get('verified') or []
            verified_note = (matched or {}).get('rendered')
        else:
            # A lookup failure costs the verified answer, never the reply.
            _log('verified-answer lookup failed (conversation=%s): %s',
                 conversation_uid, error)

        # The instructions that never change go straight after the stored
        # prompt, before anything about this account: the provider caches the
        # longest unchanged beginning of a request, so this keeps the shared
        # part shared across every account (see _STANDING_INSTRUCTIONS).
        messages = [{"role": "system", "content": prompt_body},
                    {"role": "system",
                     "content": _standing_instructions(prompt_version)}]
        messages.append({"role": "system", "content": context['rendered']})
        zero_note = context['zero_state_note']
        if zero_note:
            messages.append({"role": "system", "content": zero_note})
        if verified and verified_note:
            messages.append({"role": "system", "content": verified_note})
        if all_clients:
            # Said once here instead of in all nine fleet tools.
            messages.append({"role": "system", "content": (
                "This is 3D Services staff with access to every client. The "
                "fleet tools read 3D Services' own account unless you pass "
                "client_uid. When the question is about a client, pass that "
                "client's id exactly as written in the question; if only a "
                "name is given, get the id with client_find first. Never "
                "present 3D Services' own account as a client's. Clients' "
                "drivers, which vehicle each driver is on, driver permits, and "
                "fuel refills, losses and reviews ARE recorded on the "
                "platform: answer those from driver_fuel_overview, "
                "driver_assignments, fuel_refills or driver_fuel_alerts, "
                "never from the documents.")})
        if not is_internal:
            # Asked about their drivers or fuel, customers were told the
            # platform does not hold it. It does, for their own account.
            messages.append({"role": "system", "content": (
                "This account's drivers (who drives which vehicle, status, "
                "permits) and fuel refills (litres, cost, stations, flagged "
                "refills, reviews, fuel losses) ARE recorded in OLIWA. Answer "
                "those questions from driver_fuel_overview, "
                "driver_assignments, fuel_refills or driver_fuel_alerts, "
                "giving only what they return; if they find nothing, say "
                "nothing is recorded yet.")})
        if audience != 'staff':
            messages.append({"role": "system", "content": (
                "This person is a customer, not 3D Services staff. Do not add "
                "a source line and do not name any document, file or internal "
                "system. Answer in plain words from what you were given; if "
                "nothing you were given covers it, say so and offer who can "
                "help.")})
        # Asked from the app, "how do I create a geofence?" was answered from
        # the CMS manual or not at all. The app now has its own guide, kept in
        # step with the app (waswa_app_guide); this says to use it first and
        # never to dress another application's steps up as the app's.
        if waswa_v2.surface_family(surface) == 'mobile':
            messages.append({"role": "system", "content": (
                "This person is using the OLIWA mobile app. For any question "
                "about how to do something in the app -- a screen, a button, "
                "a setting, where to find something -- call app_guide_search "
                "FIRST and give the steps it returns, in order, with the "
                "app's own labels. If it finds nothing, say the app guide "
                "does not cover that. Never give steps from another "
                "application, such as the NAVAS CMS, as if they were steps "
                "in the app; if only the CMS can do it, say that plainly.")})
        # Asked "how do I create a geofence here?" from the web console, Waswa
        # gave the mobile app's steps ("tap the menu ☰ ... tap New at the
        # bottom right") as the console's. The console now has its own guide
        # (oliwa-web), and app_guide_search reads it for this surface.
        if surface == 'oliwa_console':
            messages.append({"role": "system", "content": (
                "This person is using the OLIWA web console in a browser, not "
                "the mobile app. For any question about how to do something "
                "in the console -- a page, a button, a setting, where to find "
                "something -- call app_guide_search FIRST: it searches the "
                "web console guide, and you give the steps it returns, in "
                "order, with the console's own labels. If it finds nothing, "
                "say the web console guide does not cover that. Never give "
                "steps from the mobile app (tap, bottom bar, the ☰ menu) or "
                "from the NAVAS CMS as if they were the web console's.")})
        # Customers quote what their screen shows. The web console once showed
        # a hardcoded "Waswa triage" panel ("Recommend mint 5,000 tokens",
        # "VEBA Boda leakage signal"), and Waswa explained it as real advice:
        # possible fuel theft, buy tokens. Waswa sees none of the screen.
        if not is_internal:
            messages.append({"role": "system", "content": (
                "You cannot see the person's screen. When they quote a panel, "
                "card, recommendation, alert or figure from it, do not explain "
                "it as fact or as your own advice. Check it against their "
                "account with your tools and say what their data shows; if "
                "you cannot confirm it, say you cannot see it and that it may "
                "be sample or outdated content.")})

        # "I have data and training up to October 2023" was a real answer to a
        # real customer. Waswa is a NAVAS assistant, not a chatbot discussing
        # its own construction.
        # The client may have renamed its assistant (branding.py, in the
        # account context). The stored prompt still says "Waswa", so the
        # name is restated here, after it, and wins.
        name = _assistant_name(context)
        if name != 'Waswa':
            messages.append({"role": "system", "content": (
                f"In this account your name is {name}. Always call yourself "
                f"{name}, never Waswa; where any instruction says Waswa, it "
                f"means you, {name}.")})
        messages.append({"role": "system", "content": (
            f"You are {name}, the assistant for the NAVAS platform and the OLIWA "
            "apps. Never mention your training data, a knowledge cut-off date, "
            "any model name, or who built you; you have no useful knowledge of "
            "those and they are not what was asked. When you do not know "
            "something, say you could not find it in NAVAS, and stop there.")})

        # A tool that reports unavailable: true has told us it could not look.
        # Waswa used to turn that into "you have no vehicles", which is the one
        # answer a customer cannot check and must never be guessed.

        # unit_trips takes a date range; fleet_activity takes a number of
        # days. Asked about "last week" they can return different counts for
        # the same vehicle, both correct for their own window. Every tool result
        # carries from/to, so the only way to contradict yourself here is to
        # quote a figure without the window it came from.

        if module and surface in _SCREEN_SURFACES:
            _, app = _SCREEN_SURFACES[surface]
            # Who is asking comes from the account, never from the surface
            # name the app sent: a customer posting surface "cms" is still a
            # customer.
            who = 'staff member' if is_internal else 'customer'
            # The earlier wording of this ("you do not see what is on their
            # screen ... say so") was being used as a reason to decline
            # questions about their own vehicles, which is the opposite of the
            # point. Not seeing the screen says nothing about what can be
            # looked up.
            messages.append({"role": "system", "content": (
                f"The {who} is asking from the {app} \"{module}\" screen. "
                "Read short or ambiguous questions in that context. You cannot "
                "see their screen, but that is NEVER a reason to decline a "
                "question about their vehicles, trips, tokens or charges — "
                "those come from your tools, not from the screen, so call the "
                "tools. Only say you cannot see something when it exists just "
                "on their screen and no tool can fetch it.")})
        messages.extend(history)
        messages.append({"role": "user", "content": user_message})

        evidence = [('account_context', 'waswa_context', 3)]
        for item in verified:
            evidence.append(('verified_answer',
                             f"answer:{item['answer_uid']} v{item['version']}", 1))

        started = time.time()
        text = None
        finish_reason = None
        answered = False
        docs_found = False          # a document search returned something

        # v2 turn state. Computed even when the flag is off -- plan_turn is a
        # regex match over the question, it touches nothing, and having it
        # always present keeps the two paths one body of code rather than two.
        _v2_plan = waswa_v2.plan_turn(user_message, surface=surface,
                                      module=module)
        _v2_rejected = 0
        must_look_up = _needs_lookup(user_message)
        # "What is the Ivms Product?" was answered from a product row with no
        # detail loaded -- "I can't say what it solves" -- while the approved
        # manual described it at length. Forcing applies to round 0 only and
        # any tool satisfies it, so nothing made the model read the documents.
        # A product lookup that came back empty or thin now earns one forced
        # document search before the answer is accepted.
        searched_docs = False
        product_gap = False
        docs_nudged = False
        force_next = False

        # Looked up here rather than left to the model. See _prefetch_fleet:
        # asking the model to call a tool is a request that can be declined
        # somewhere between here and the provider; reading the data first is
        # not. Tools remain available for everything past the first lookup.
        prefetched = False
        if must_look_up:
            fleet_notes, fleet_evidence = _prefetch_fleet(
                user_message, store, client_uid=named_client)
            for note in fleet_notes:
                messages.append({"role": "system", "content": note})
            evidence.extend(fleet_evidence)
            # The data is already in front of the model. Forcing a tool call
            # on top of it only made the model fetch the same thing again and
            # spend a second model call answering. Forcing stays whenever what
            # was read may not be the account the question is about:
            #   - staff who may read every client but named none: it read 3D
            #     Services' own account;
            #   - anyone else who named an account id: it read THEIR account,
            #     and only the forced call (whose result says the id was
            #     ignored) stopped the model presenting their own vehicles as
            #     the other account's -- measured, acceptance S2/S8.
            # (A plate found across every client is the right account too.)
            staff_without_client = (all_clients and not named_client and not any(
                ref.endswith('all clients)') for _, ref, _ in fleet_evidence))
            names_other_account = (not all_clients
                                   and _named_client(user_message) is not None)
            prefetched = (not staff_without_client and not names_other_account
                          and any(ref.endswith(('prefetched)', 'all clients)'))
                                  for _, ref, _ in fleet_evidence))

        for _round in range(_MAX_TOOL_ROUNDS):
            if _round and deadline - time.monotonic() < _ROUND_RESERVE:
                # Out of time for another lookup: answer from what was found.
                _log('turn time budget nearly spent after %s round(s); '
                     'answering now (conversation=%s)', _round, conversation_uid)
                break
            forced = (_round == 0 and must_look_up and not prefetched) or force_next
            force_next = False
            outcome = _call_model(messages, force_tools=forced, deadline=deadline,
                                  tools=turn_tools)
            usage.add(outcome)
            if outcome['status'] != 'ok':
                # The conversation is open and the user turn is recorded by
                # now. Without its uid the caller cannot continue or close it,
                # and an eval run piles every later question into it.
                return reply("error", outcome['code'], outcome['message'],
                             {"conversation_uid": conversation_uid})

            assistant_message = outcome['message']
            finish_reason = outcome.get('finish_reason')
            tool_calls = assistant_message.get('tool_calls') or []
            _log('<- model: %s tool call(s)%s, finish_reason=%s (round %s, '
                 'forced=%s)',
                 len(tool_calls),
                 ': ' + ', '.join(
                     (c.get('function') or {}).get('name', '?')
                     for c in tool_calls) if tool_calls else '',
                 finish_reason, _round, forced)

            if not tool_calls:
                if product_gap and not searched_docs and not docs_nudged:
                    _log('product lookup was empty or thin and no document '
                         'was searched; forcing knowledge_search '
                         '(conversation=%s)', conversation_uid)
                    docs_nudged = True
                    force_next = True
                    messages.append({"role": "system", "content": (
                        "Do not answer yet. The product catalogue had no "
                        "usable detail for this, and you have not searched "
                        "the approved documents. Call knowledge_search now "
                        "with the product or term the person asked about, "
                        "and answer from what it returns.")})
                    continue
                text = (assistant_message.get('content') or '').strip()
                answered = True
                break

            messages.append(assistant_message)
            for call in tool_calls:
                function = call.get('function') or {}
                tool_name = function.get('name', '')
                try:
                    arguments = json.loads(function.get('arguments') or '{}')
                except ValueError:
                    arguments = None
                # Arguments that are not a JSON object (cut off at the length
                # limit, or a bare list/string) are sent back to the model as
                # an error to retry, never run as an empty call -- a different
                # call from the one it meant -- and never crash the turn.
                bad_arguments = not isinstance(arguments, dict)
                if bad_arguments:
                    arguments = {}

                # The data API runs the tool for the token's account: fleet
                # tools first, then knowledge, then products, whose dispatcher
                # gives an unknown name its readable "no such tool" answer.
                # The model may name a unit; only the server decides whose
                # fleet it is allowed to look in.
                try:
                    if bad_arguments:
                        raise DataApiError(400, 'arguments were not a JSON object')
                    if (named_client and tool_name in waswa_fleet._DISPATCH
                            and not arguments.get('client_uid')):
                        arguments['client_uid'] = named_client
                    # Which app's guide: the one the question was asked
                    # from, decided here -- whatever the model passed.
                    if tool_name == 'app_guide_search':
                        arguments['app'] = _guide_for(surface)
                    ran = store.tool(tool_name, arguments)
                    owner, result = ran.get('owner'), ran.get('result')
                    if tool_name in ('knowledge_search', 'app_guide_search'):
                        searched_docs = True
                    elif tool_name == 'product_lookup':
                        found = isinstance(result, dict) and result.get('found')
                        loaded = found and (result.get('product') or {}).get(
                            'attributes_loaded')
                        product_gap = product_gap or not loaded
                except DataApiError as error:
                    _log('tool %s failed in the data API: %s', tool_name, error)
                    owner = None
                    result = ({'error': f'{tool_name} was not run: its arguments '
                                        'were not a valid JSON object. Call it '
                                        'again with valid arguments.'}
                              if bad_arguments else
                              {'error': f'{tool_name} could not be run just now',
                               'unavailable': True})
                if owner == 'fleet':
                    # The account's own telemetry — the most authoritative
                    # thing Waswa can cite, and measured rather than written.
                    authority = 1
                    kind = 'fleet'
                elif owner == 'products':
                    authority = 1          # PPMM tables are level 1 by definition
                    kind = 'tool'
                elif owner == 'platform':
                    authority = 1          # counted from the live tables
                    kind = 'tool'
                elif owner is None:
                    authority = None       # nothing was read
                    kind = 'tool'
                else:
                    if _v2:
                        # THE WRONG-CORPUS GUARD. A how-to from the mobile app
                        # must not be answered out of the CMS manual. Chunks
                        # whose document does not state the right scope are
                        # dropped here, before the model ever sees them --
                        # filtering the prompt is stronger than asking the
                        # model to ignore what it was handed.
                        result, _v2_dropped = waswa_v2.filter_for_scope(
                            result, _v2_plan.get('require_scope'))
                        _v2_rejected += _v2_dropped
                    # A document answer is only as authoritative as the weakest
                    # chunk it was built from, and that varies per search.
                    authority = waswa_knowledge.authority_of(result)
                    kind = 'document'
                    if isinstance(result, dict) and result.get('found'):
                        docs_found = True
                evidence.append((
                    kind, f'{tool_name}({_evidence_arg(arguments)})', authority))
                messages.append({
                    'role': 'tool',
                    'tool_call_id': call.get('id'),
                    'name': tool_name,
                    'content': _for_model(result),
                })

        if not answered:
            # Every round asked for more tools. The data it fetched is already
            # in `messages`; make the model answer from it instead of failing.
            _log('tool budget (%s rounds) exhausted; forcing a final answer '
                 '(conversation=%s)', _MAX_TOOL_ROUNDS, conversation_uid)
            outcome = _call_model(messages, allow_tools=False, deadline=deadline,
                                  tools=turn_tools)
            usage.add(outcome)
            if outcome['status'] != 'ok':
                return reply("error", outcome['code'], outcome['message'],
                             {"conversation_uid": conversation_uid})
            finish_reason = outcome.get('finish_reason')
            text = (outcome['message'].get('content') or '').strip()

        latency_ms = int((time.time() - started) * 1000)

        truncated = finish_reason == 'length'
        if truncated:
            _log('reply hit max_tokens and was cut off (conversation=%s)',
                 conversation_uid)

        # A source line only when staff asked and a document was really read
        # this turn — never a citation copied from an example.
        text = _tidy_source_line(text, keep=(audience == 'staff' and docs_found))

        if not text:
            _log('model returned empty content (finish_reason=%s, '
                 'conversation=%s)', finish_reason, conversation_uid)
            return reply("error", 502, "The assistant returned no response.",
                         {"conversation_uid": conversation_uid})

        # ── v2 verification gate ─────────────────────────────────────
        # The draft is checked against what was actually retrieved BEFORE the
        # user sees it, and one repair round is spent on any violation. v1
        # has no equivalent: every guarantee there rests on the model having
        # behaved.
        _v2_unresolved = []
        _v2_repairs = 0
        if _v2:
            _v2_retrieval = {'chunks': [1] if docs_found else [],
                             'rejected_for_scope': [1] * _v2_rejected}
            _v2_unresolved = waswa_v2.verify(
                text, _v2_plan, _v2_retrieval, tool_refs=[e[1] for e in evidence])
            if _v2_unresolved:
                _v2_repairs = 1
                messages.append({'role': 'assistant', 'content': text})
                messages.append({
                    'role': 'system',
                    'content': 'This draft was rejected before it reached the '
                               'user. Fix every point and answer again:\n'
                               + '\n'.join('- ' + v for v in _v2_unresolved)})
                repaired = _call_model(messages, allow_tools=False,
                                       deadline=deadline, tools=turn_tools)
                usage.add(repaired)
                if repaired['status'] == 'ok':
                    candidate = (repaired['message'].get('content') or '').strip()
                    if candidate:
                        text = _tidy_source_line(
                            candidate,
                            keep=(audience == 'staff' and docs_found))
                        _v2_unresolved = waswa_v2.verify(
                            text, _v2_plan, _v2_retrieval,
                            tool_refs=[e[1] for e in evidence])

        message_uid = _record_turn(
            store, conversation_uid, 'assistant', text,
            router_tier=3, model=OPENROUTER_MODEL,
            prompt_version=prompt_version, latency_ms=latency_ms,
            prompt_tokens=usage.prompt, completion_tokens=usage.completion,
            # Saved with the answer: one request instead of two.
            evidence=[list(item) for item in evidence])

        return reply("success", 200, "OK", {
            "reply": text,
            "model": OPENROUTER_MODEL,
            "conversation_uid": conversation_uid,
            # The id the app sends back to POST /assistant/feedback.
            "message_uid": message_uid,
            # Corrections put in front of the model this turn. Whether it
            # used them is in the reply; that they were offered is here.
            "verified_answers": [
                {"answer_uid": v['answer_uid'], "question": v['question'],
                 "approved_at": v['approved_at'], "matched_on": v['matched_on']}
                for v in verified
            ],
            "audience": audience,
            "prompt_version": prompt_version,
            "router_tier": 3,
            "latency_ms": latency_ms,
            "truncated": truncated,
            "agent_version": agent_version,
            # Step efficiency and the verification result -- the two signals
            # the evaluation plan found missing. Recorded on every turn,
            # whichever version answered, so v1 and v2 are comparable.
            "tool_rounds": _round + 1,
            "scope_rejected": _v2_rejected,
            "repairs": _v2_repairs,
            "unresolved": _v2_unresolved,
            "evidence": [
                {"source_kind": e[0], "source_ref": e[1], "authority_level": e[2]}
                for e in evidence
            ],
            "context_unknown": context['unknown'],
        })

    except Exception as error:
        current_app.logger.exception('[waswa] /assistant/chat failed')
        # The detail is in the log above. The customer sees plain words, not
        # a driver message such as "server closed the connection".
        return reply("error", 500,
                     "Waswa could not answer just now. Please try again.", "")

