from flask import Flask
from flask import Blueprint
from flask import request
from flask import g
import logging
import psycopg2
import psycopg2.errors
from . import db_pool
from .owner_root import client_root
from flask import json
from flask import jsonify
import datetime
import random
from flask import current_app
import base64
from decimal import Decimal
from .globals import reply
import base64
from .globals import check_device
from .globals import require_auth, log_audit_event
from .globals import require_service_or_staff, require_signed_in
from .alert_severity import severity_of
from .notification_window import BadSince, window as notification_window
import uuid

device_eventsbp = Blueprint("Device Events", __name__)


# ── Notification Logging & History ──────────────────────────────────────────
#
# Table: dll_event_notifications
# CREATE TABLE IF NOT EXISTS dll_event_notifications (
#     notification_uid   VARCHAR(64) PRIMARY KEY,
#     event_uid          VARCHAR(64) NOT NULL,
#     event_name         VARCHAR(256),
#     device_imei        VARCHAR(64),
#     device_name        VARCHAR(256),
#     condition          VARCHAR(64),
#     trigger_value      TEXT,
#     geozone_name       VARCHAR(256),
#     breach_type        VARCHAR(16),
#     alert_channels     TEXT,
#     owner_uid          VARCHAR(64) NOT NULL,
#     is_read            BOOLEAN DEFAULT FALSE,
#     date_triggered     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
#     acknowledged_at    TIMESTAMP,       -- migration 047
#     acknowledged_by    VARCHAR(64),     -- migration 047
#     acknowledge_note   TEXT             -- migration 047
# );
# The list also returns a severity (critical / warning / info), worked out
# from the row by alert_severity.severity_of -- it is not a column.
# CREATE INDEX idx_notif_owner ON dll_event_notifications(owner_uid);
# CREATE INDEX idx_notif_event ON dll_event_notifications(event_uid);


def _vehicle_client(imei):
    """(client_uid the vehicle is registered to, problem).

    client_uid is None when the vehicle is not in the register, '' when it is
    registered to no client yet; problem is set when the register could not
    be read."""
    from .waswa_fleet import _cassandra
    try:
        session = _cassandra()
        if session is None:
            return None, 'no Cassandra session'
        rows = list(session.execute(
            session.prepare("SELECT device_client FROM dll_device_basic_data "
                            "WHERE device_imei = ?"), (str(imei).strip(),)))
    except Exception as error:      # noqa: BLE001
        logging.getLogger(__name__).warning('notifications/log: register unreadable: %s', error)
        return None, str(error)
    if not rows:
        return None, None
    return str(rows[0].device_client or '').strip(), None


@device_eventsbp.route("/notifications/log", methods=["POST"])
# Machine-to-machine (access_guard.INTERNAL_RULES): anyone else could write
# alerts into a customer's feed.
@require_service_or_staff
def log_notification():
    """Log a triggered event notification."""
    try:
        data = request.get_json()
        if not data:
            return reply("error", 400, "No data provided", "")

        notification_uid = str(uuid.uuid4())
        event_uid = data.get("event_uid", "")
        event_name = data.get("event_name", "")
        device_imei = data.get("device_imei", "")
        device_name = data.get("device_name", "")
        condition = data.get("condition", "")
        trigger_value = data.get("trigger_value", "")
        geozone_name = data.get("geozone_name", "")
        breach_type = data.get("breach_type", "")
        alert_channels = json.dumps(data.get("alert_channels", []))
        owner_uid = data.get("owner_uid", "")

        if not event_uid or not owner_uid:
            return reply("error", 400, "event_uid and owner_uid are required", "")

        dbconnect = psycopg2.connect(current_app.config['db_link'])
        cur = dbconnect.cursor()

        # Filed under the client the console and the app read, whichever of
        # its logins the caller named (usually the rule owner's account_uid).
        owner_uid = client_root(cur, owner_uid)

        # An alert about a vehicle may only go to that vehicle's client. In
        # June 2026 three alerts about Timothy Mwandha's UAJ 712X were logged
        # here under TEST ACCOUNT and shown to that customer (and repeated by
        # Waswa). Refused when the vehicle is another client's or is not in
        # the register; 503 when the register cannot be read, so the caller
        # retries rather than an alert being filed blind.
        if str(device_imei or '').strip():
            vehicle_client, problem = _vehicle_client(device_imei)
            if problem:
                cur.close()
                dbconnect.close()
                return reply("error", 503, "The vehicle register could not be "
                             "read; try again.", "")
            if vehicle_client is None or (vehicle_client and vehicle_client != owner_uid):
                cur.close()
                dbconnect.close()
                return reply("error", 409, "This vehicle does not belong to that "
                             "account; the alert was not logged.", "")

        cur.execute("""
            INSERT INTO dll_event_notifications
                (notification_uid, event_uid, event_name, device_imei, device_name,
                 "condition", trigger_value, geozone_name, breach_type, alert_channels,
                 owner_uid, is_read, date_triggered)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, NOW())
        """, (
            notification_uid, event_uid, event_name, device_imei, device_name,
            condition, trigger_value, geozone_name, breach_type, alert_channels,
            owner_uid,
        ))
        dbconnect.commit()
        cur.close()
        dbconnect.close()

        return reply("success", 200, "Notification logged", notification_uid)

    except Exception as e:
        return reply("error", 500, f"Error logging notification: {str(e)}", "")


@device_eventsbp.route("/notifications/<owner_uid>/list", methods=["GET"])
@require_signed_in
def get_notifications(owner_uid):
    """Fetch notification history for an owner, most recent first.

    ?since=YYYY-MM-DD (or a date and time) returns every alert from then on,
    up to notification_window.SINCE_CAP, instead of the latest 200; see
    notification_window.py. X-Truncated: true says the cap was hit.
    """
    try:
        since, limit = notification_window(request.args.get("since"))
    except BadSince:
        return reply("error", 400,
                     "since must be a date (YYYY-MM-DD) or a date and time "
                     "(YYYY-MM-DD HH:MM:SS)", "")
    try:
        dbconnect = psycopg2.connect(current_app.config['db_link'])
        cur = dbconnect.cursor()

        # The acknowledgement columns are read through to_jsonb so the list
        # keeps working on a database that has not run migration 047 yet:
        # a missing key reads as NULL where a missing column would fail.
        cur.execute("""
            SELECT notification_uid, event_uid, event_name, device_imei, device_name,
                   "condition", trigger_value, geozone_name, breach_type, alert_channels,
                   is_read, date_triggered,
                   to_jsonb(n) ->> 'acknowledged_at',
                   to_jsonb(n) ->> 'acknowledged_by',
                   to_jsonb(n) ->> 'acknowledge_note',
                   to_jsonb(n) ->> 'driver_uid',
                   to_jsonb(n) ->> 'driver_name'
            FROM dll_event_notifications n
            WHERE owner_uid = %s
              AND (%s::timestamp IS NULL OR date_triggered >= %s::timestamp)
            ORDER BY date_triggered DESC
            LIMIT %s
        """, (owner_uid, since, since, limit))

        rows = cur.fetchall()

        # Geofence categories (migration 048), for the severity of crossings.
        # Read through to_jsonb like the acknowledgement columns, so a
        # database without them reads every zone as general.
        cur.execute("""
            SELECT LOWER(geozone_name), to_jsonb(z) ->> 'geozone_category'
            FROM dll_geozones z
            WHERE geozone_owner = %s
        """, (owner_uid,))
        zone_categories = {name: category for name, category in cur.fetchall()}
        cur.close()
        dbconnect.close()

        notifications = []
        for row in rows:
            notifications.append({
                "notification_uid": row[0],
                "event_uid": row[1],
                "event_name": row[2],
                "device_imei": row[3],
                "device_name": row[4],
                "condition": row[5],
                "trigger_value": row[6],
                "geozone_name": row[7],
                "breach_type": row[8],
                "alert_channels": row[9],
                "is_read": row[10],
                "date_triggered": row[11].strftime("%Y-%m-%d %H:%M:%S") if row[11] else "",
                "acknowledged_at": _json_stamp(row[12]),
                "acknowledged_by": row[13] or "",
                "acknowledge_note": row[14] or "",
                # The driver the alert is about (migration 060), or "".
                "driver_uid": row[15] or "",
                "driver_name": row[16] or "",
                # Worked out here, not stored: see alert_severity.py.
                "severity": severity_of(
                    row[2], row[5], row[6], row[8],
                    zone_categories.get((row[7] or "").strip().lower(), "")),
            })

        response, status = reply("success", 200, "Notifications loaded", notifications)
        if since is not None and len(rows) >= limit:
            response.headers["X-Truncated"] = "true"
        return response, status

    except Exception as e:
        return reply("error", 500, f"Error fetching notifications: {str(e)}", "")


@device_eventsbp.route("/notifications/<notification_uid>/read", methods=["PUT"])
@require_signed_in
def mark_notification_read(notification_uid):
    """Mark a single notification as read."""
    try:
        dbconnect = psycopg2.connect(current_app.config['db_link'])
        cur = dbconnect.cursor()

        cur.execute("""
            UPDATE dll_event_notifications
            SET is_read = TRUE
            WHERE notification_uid = %s
        """, (notification_uid,))
        dbconnect.commit()
        cur.close()
        dbconnect.close()

        return reply("success", 200, "Notification marked as read", "")

    except Exception as e:
        return reply("error", 500, f"Error updating notification: {str(e)}", "")


def _json_stamp(value):
    """A timestamp read through to_jsonb ('2026-10-12T09:41:07.123456') in the
    list's own format, 'YYYY-MM-DD HH:MM:SS'; '' when there is none."""
    return str(value)[:19].replace("T", " ") if value else ""


@device_eventsbp.route("/notifications/<notification_uid>/acknowledge", methods=["PUT"])
@require_auth
def acknowledge_notification(notification_uid):
    """Acknowledge an alert: somebody has seen it and is dealing with it.

    Acknowledging also marks the alert read. The first acknowledgement stands:
    calling again changes nothing and answers with who acknowledged it and
    when, so two people acknowledging at once cannot overwrite each other.

    Body (optional): { "data": { "note": "Called the driver" } }
    Needs migration 047; before it, answers 503 rather than failing.
    """
    payload = request.get_json(silent=True) or {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    note = str(data.get("note") or "").strip()[:500] or None
    actor = g.current_user["account_uid"]

    try:
        dbconnect = db_pool.connect()
        try:
            with dbconnect:
                with dbconnect.cursor() as cur:
                    cur.execute("""
                        UPDATE dll_event_notifications
                        SET acknowledged_at = NOW(), acknowledged_by = %s,
                            acknowledge_note = %s, is_read = TRUE
                        WHERE notification_uid = %s AND acknowledged_at IS NULL
                    """, (actor, note, notification_uid))
                    newly = cur.rowcount == 1
                    cur.execute("""
                        SELECT acknowledged_at, acknowledged_by, acknowledge_note
                        FROM dll_event_notifications
                        WHERE notification_uid = %s
                    """, (notification_uid,))
                    row = cur.fetchone()
        finally:
            dbconnect.close()
    except psycopg2.errors.UndefinedColumn:
        return reply("error", 503,
                     "Alert acknowledgement is not enabled on this server yet", "")
    except Exception as error:
        logging.getLogger("events").exception(
            "acknowledge_notification failed: %s", error)
        return reply("error", 500, "Could not acknowledge the alert", "")

    if row is None:
        return reply("error", 404, "Alert not found", "")

    if newly:
        log_audit_event(actor, "ACKNOWLEDGE", f"alert {notification_uid}", "ALARM",
                        tenant_id=g.current_user.get("account_root"),
                        ip_address=request.remote_addr,
                        meta={"note": note} if note else None)

    return reply("success", 200,
                 "Alert acknowledged" if newly else "Alert was already acknowledged",
                 {
                     "notification_uid": notification_uid,
                     "acknowledged_at": row[0].strftime("%Y-%m-%d %H:%M:%S") if row[0] else "",
                     "acknowledged_by": row[1] or "",
                     "acknowledge_note": row[2] or "",
                     "already_acknowledged": not newly,
                 })


@device_eventsbp.route("/notifications/<owner_uid>/mark-all-read", methods=["PUT"])
@require_signed_in
def mark_all_notifications_read(owner_uid):
    """Mark all notifications as read for an owner."""
    try:
        dbconnect = psycopg2.connect(current_app.config['db_link'])
        cur = dbconnect.cursor()

        cur.execute("""
            UPDATE dll_event_notifications
            SET is_read = TRUE
            WHERE owner_uid = %s AND is_read = FALSE
        """, (owner_uid,))
        updated = cur.rowcount
        dbconnect.commit()
        cur.close()
        dbconnect.close()

        return reply("success", 200, "All notifications marked as read", {"updated": updated})

    except Exception as e:
        return reply("error", 500, f"Error marking notifications as read: {str(e)}", "")


@device_eventsbp.route("/notifications/<owner_uid>/unread-count", methods=["GET"])
@require_signed_in
def get_unread_count(owner_uid):
    """Get the count of unread notifications for an owner."""
    try:
        # Read-only: one SELECT COUNT(*).
        dbconnect = db_pool.connect(readonly=True)
        cur = dbconnect.cursor()

        cur.execute("""
            SELECT COUNT(*) FROM dll_event_notifications
            WHERE owner_uid = %s AND is_read = FALSE
        """, (owner_uid,))

        count = cur.fetchone()[0]
        cur.close()
        dbconnect.close()

        return reply("success", 200, "Unread count", {"count": count})

    except Exception as e:
        return reply("error", 500, f"Error fetching unread count: {str(e)}", "")
