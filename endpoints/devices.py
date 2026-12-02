from .globals import STORE_UNAVAILABLE
from .globals import require_team_can_change
from flask import Flask
from flask import Blueprint
from flask import request
import psycopg2
from . import db_pool
from flask import json
from flask import jsonify
import datetime
import random
from flask import current_app
import base64
from decimal import Decimal
from cassandra.cluster import Cluster, ExecutionProfile, EXEC_PROFILE_DEFAULT
from cassandra.auth import PlainTextAuthProvider
from cassandra import ConsistencyLevel
from cassandra.policies import TokenAwarePolicy, DCAwareRoundRobinPolicy
from cassandra.query import SimpleStatement
from flask import g
from .globals import reply, require_permission, require_signed_in
from .resources import resource_policy
import base64
from .globals import check_device
from .device_listing import (LIVE_STATUSES, cassandra_in, live_snapshots, live_summary, matches, page_request,
                             paged_reply, paginate, pg_lookup)
import uuid


devices_bp = Blueprint('devices', __name__)

# Cassandra connection configuration
# Cassandra connection settings, including the password, come from the
# environment via config.py. They used to be written out in full in each
# of these six files.
import logging
from config import (
    CASSANDRA_KEYSPACE,
    CASSANDRA_CONTACT_POINTS,
    CASSANDRA_PORT,
    CASSANDRA_USERNAME,
    CASSANDRA_PASSWORD,
    CASSANDRA_LOCAL_DC,
)

# B9: one Cassandra session per PROCESS, not one per module. This module
# used to define its own get_cassandra_session() over its own globals and
# its own Cluster(); six identical copies meant a worker could hold six
# pools to the same database, each paying its own 6-7s handshake. The
# name is re-exported so this module's callers and importers are unchanged.
from .cassandra_store import get_cassandra_session



def get_postgres_connection():
    dbconnect = db_pool.connect()
    return dbconnect
#register device
@devices_bp.route("/devices/create", methods=["POST"])
@require_permission('devices.create')
def register_device():

    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')
    payload_data = request.get_json()

    try:

        if(len(str(payload_data['data']['asset_model'])) > 1) and (len(str(payload_data['data']['unit_vendor'])) > 3) and (len(str(payload_data['data']['unit_imei'])) > 3) and (len(str(payload_data['data']['service_provider'])) > 3):

            AssetModel = str(payload_data['data']['asset_model'])
            AssetVendor = str(payload_data['data']['unit_vendor'])
            AssetImei = str(payload_data['data']['unit_imei'])
            AssetParentOwner = str(payload_data['data']['service_provider'])

            print(f"*********** IMEI Passed : {AssetImei} ***********\n\n")
            select_query = _cassandra_session.prepare("SELECT device_local_uid FROM dll_device_registrar WHERE device_imei = ?")
            rows = _cassandra_session.execute(select_query, [str(AssetImei)])

            if not rows:
                DeviceLocal_UID = str(uuid.uuid4())

                _save_device_query = _cassandra_session.prepare("INSERT INTO dll_device_registrar (device_local_uid, device_imei, device_hardware, device_vendor, device_status, date_created, service_provider_uid, last_updated) VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
                _cassandra_session.execute(_save_device_query,
                    (DeviceLocal_UID, AssetImei, AssetModel, AssetVendor, 'un_used', str(datetime.datetime.now().date()), AssetParentOwner, datetime.datetime.now().date())
                )
                
                data_back = {
                    "device_local_uid": DeviceLocal_UID,
                    "device_imei": AssetImei
                }
                return reply('success', 200, 'Device Registration SuccessFul', data_back)
            
            else:
                return reply('error', 400, 'Imei Number not available', '')
            
        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        # B10 class: `error` is an exception OBJECT. scrub_secrets() passes
        # non-strings through, jsonify then raises TypeError and the caller
        # gets a 500 with no message at all.
        logging.exception('devices: unhandled error')
        return reply('error', 500, str(error), '')
    

#get all devices
@devices_bp.route("/devices/all", methods=["POST"])
@require_permission('devices.view')
def get_devices():

    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')
    payload_data = request.get_json()

    try:
        data = payload_data['data']
        dataLevel = str(data.get('data_level') or '')
        AccountID = str(data.get('account_uid') or '')
        if len(dataLevel) <= 2 or len(AccountID) <= 2:
            return reply('error', 400, 'Something Is Missing', '')
        page, page_size, search, _ = page_request(data)

        columns = "device_local_uid, device_hardware, device_vendor, device_status, device_imei, date_created, service_provider_uid"
        if dataLevel == 'service_provider':
            query = _cassandra_session.prepare(
                "SELECT %s FROM dll_device_registrar WHERE service_provider_uid = ? ALLOW FILTERING" % columns)
            rows = list(_cassandra_session.execute(query, (AccountID,)))
        elif dataLevel == 'client':
            owned = _cassandra_session.prepare(
                "SELECT device_imei FROM dll_device_basic_data WHERE device_client = ? ALLOW FILTERING")
            imeis = [row.device_imei for row in _cassandra_session.execute(owned, (AccountID,)) if row.device_imei]
            rows = cassandra_in(_cassandra_session,
                                "SELECT %s FROM dll_device_registrar WHERE device_imei IN ?" % columns, imeis)
        elif dataLevel == 'inhouse':
            rows = list(_cassandra_session.execute("SELECT %s FROM dll_device_registrar" % columns))
        else:
            return reply('error', 400, 'Unknown data level', '')

        if not rows:
            return reply('error', 400, 'No Devices Found', '')

        rows = [row for row in rows if matches(search, row.device_imei, row.device_hardware, row.device_vendor,
                                               row.device_status)]
        rows.sort(key=lambda row: str(row.device_imei or ''))
        page_rows, pagination = paginate(rows, page, page_size)

        page_imeis = [row.device_imei for row in page_rows]
        # Billing comes from the Cassandra register with the owner. It was read
        # from the Postgres copy, which stopped being written when the device
        # listener moved: units registered since read "not-found", and billing
        # changes since (written to Cassandra) never showed.
        register = cassandra_in(
            _cassandra_session,
            "SELECT device_imei, device_client, device_billing_status FROM dll_device_basic_data "
            "WHERE device_imei IN ?", page_imeis)
        owners, billing = {}, {}
        for reg in register:
            owners[reg.device_imei] = reg.device_client
            billing[str(reg.device_imei)] = reg.device_billing_status
        client_names = pg_lookup("SELECT client_uid, client_name FROM dll_client_accounts WHERE client_uid = ANY(%s)",
                                 set(owners.values()))

        devices_found = []
        for row in page_rows:
            owner = owners.get(row.device_imei)
            item = {
                "device_local_uid": row.device_local_uid,
                "device_hardware": row.device_hardware,
                "device_vendor": row.device_vendor,
                "device_status": row.device_status,
                "device_imei": row.device_imei,
                "date_created": row.date_created,
                "billing_status": billing.get(str(row.device_imei), 'not-found'),
                "client_uid": owner,
                "client_name": client_names.get(str(owner)) if owner else None,
            }
            if dataLevel == 'inhouse':
                item["service_provider"] = row.service_provider_uid
            devices_found.append(item)
        return paged_reply('Found Account', devices_found, pagination)

    except Exception as error:
        return reply('error', 500, str(error), '')


#get configured devices
@devices_bp.route("/devices/configured/all", methods=["POST"])
def get_configured_devices():
    """Every unit at a data level (client, service_provider or inhouse), with
    its details, SIM number, hardware, client name and subscription.

    Each source is read once for the whole list. This used to make about
    eight round trips per unit (two Cassandra reads, four Postgres queries and
    a pooled connection that was never given back): ~2 s for 35 units next to
    the databases, 153 s from a development machine, where the console's
    Track Playback (15 s) and Live Monitoring (30 s) gave up first. The reply
    is the same, field for field, as it was.
    """
    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')
    payload_data = request.get_json()

    try:
        if(len(str(payload_data['data']['data_level'])) > 2) and (len(str(payload_data['data']['account_uid'])) > 2):
            dataLevel = payload_data['data']['data_level']
            AccountID = payload_data['data']['account_uid']
            if dataLevel not in ('service_provider', 'client', 'inhouse'):
                return reply('error', 400, 'Unknown data level', '')
            devices_found = configured_devices(_cassandra_session, dataLevel, AccountID)
            if devices_found is None:
                return reply('error', 400, 'No Devices Found', '')
            if not devices_found and dataLevel != 'inhouse':
                return reply('error', 400, 'No Devices Found', '')
            return reply('success', 200, 'Found Devices', devices_found)
        else:
            return reply('error', 400, 'Something Is Missing', '')
    except Exception as error:
        # B10 class: `error` is an exception OBJECT. scrub_secrets() passes
        # non-strings through, jsonify then raises TypeError and the caller
        # gets a 500 with no message at all.
        logging.exception('devices: unhandled error')
        return reply('error', 500, str(error), '')


def configured_devices(session, data_level, account_uid):
    """The /devices/configured/all list, or None when the level has no units
    at all. Units with no basic-data row are left out, as they always were."""
    if data_level == 'client':
        query = session.prepare(
            "SELECT %s FROM dll_device_basic_data WHERE device_client = ? ALLOW FILTERING" % BASIC_COLUMNS)
        basics = [row for row in session.execute(query, (account_uid,)) if row.device_imei]
        if not basics:
            return None
    else:
        if data_level == 'service_provider':
            query = session.prepare(
                "SELECT device_imei FROM dll_device_registrar WHERE service_provider_uid = ? ALLOW FILTERING")
            imeis = [row.device_imei for row in session.execute(query, (account_uid,)) if row.device_imei]
        else:  # inhouse
            imeis = [row.device_imei for row in session.execute(
                session.prepare("SELECT device_imei FROM dll_device_registrar")) if row.device_imei]
        if not imeis:
            return None
        by_imei = {row.device_imei: row for row in cassandra_in(
            session, "SELECT %s FROM dll_device_basic_data WHERE device_imei IN ?" % BASIC_COLUMNS, imeis)}
        # In the registrar's order, as the per-unit reads returned them.
        basics = [by_imei[imei] for imei in dict.fromkeys(imeis) if imei in by_imei]

    all_imeis = [row.device_imei for row in basics]
    hardware = {row.device_imei: row for row in cassandra_in(
        session, "SELECT device_imei, device_vendor, device_hardware FROM dll_device_registrar WHERE device_imei IN ?",
        all_imeis)}
    simcards = pg_lookup("SELECT asset_uid, simcard_number FROM dll_telecom_assets WHERE asset_uid = ANY(%s)",
                         {row.device_simcard for row in basics})
    client_names = pg_lookup("SELECT client_uid, client_name FROM dll_client_accounts WHERE client_uid = ANY(%s)",
                             {row.device_client for row in basics})
    if data_level == 'service_provider':
        subscriptions = pg_lookup(
            "SELECT device_imei_number, end_date FROM dll_device_subscriptions WHERE device_imei_number = ANY(%s)",
            all_imeis)
    else:
        subscriptions = pg_lookup(
            "SELECT device_imei_number, subscription_status FROM dll_device_subscriptions "
            "WHERE device_imei_number = ANY(%s)", all_imeis)

    devices_found = []
    for row in basics:
        hw = hardware.get(row.device_imei)
        item = {
            "device_name": row.device_name,
            "simcard": simcards.get(str(row.device_simcard)) if row.device_simcard else None,
            "simcard_uid": row.device_simcard,
            "car_make": row.device_car_make,
            "car_model": row.device_car_model,
            "vin_number": row.device_vin_number,
            "car_type": row.device_car_type,
            "events_attached": row.events_attached,
        }
        subscription = subscriptions.get(str(row.device_imei))
        if data_level == 'service_provider':
            item["billing_status"] = row.device_billing_status
            item["device_imei"] = row.device_imei
            item["subscription_end_date"] = subscription if subscription is not None else '0'
        else:
            status = subscription if subscription is not None else 'token_subscription_status_not_found'
            item["billing_status"] = status
            item["device_imei"] = row.device_imei
            item["subscription_status"] = status
        item["client_uid"] = row.device_client
        item["client_name"] = client_names.get(str(row.device_client)) if row.device_client else None
        item["hardware"] = hw.device_vendor if hw else None
        item["hardware_model"] = hw.device_hardware if hw else None
        devices_found.append(item)
    return devices_found


BASIC_COLUMNS = ("device_imei, device_name, device_simcard, device_car_make, device_car_model, device_vin_number, "
                 "device_car_type, events_attached, device_billing_status, device_client")


@devices_bp.route("/system32/devices/configured/all", methods=["POST"])
def get_system32_configured_devices():
    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')
    payload_data = request.get_json()

    try:
        data = payload_data['data']
        dataLevel = str(data.get('data_level') or '')
        AccountID = str(data.get('account_uid') or '')
        if len(dataLevel) <= 2 or len(AccountID) <= 2:
            return reply('error', 400, 'Something Is Missing', '')
        page, page_size, search, status_filter = page_request(data)

        if dataLevel == 'service_provider':
            registrar_query = _cassandra_session.prepare(
                "SELECT device_imei FROM dll_device_registrar WHERE service_provider_uid = ? ALLOW FILTERING")
            imeis = [row.device_imei for row in _cassandra_session.execute(registrar_query, (AccountID,)) if row.device_imei]
            basics = cassandra_in(_cassandra_session,
                                  "SELECT %s FROM dll_device_basic_data WHERE device_imei IN ?" % BASIC_COLUMNS, imeis)
        elif dataLevel == 'client':
            client_query = _cassandra_session.prepare(
                "SELECT %s FROM dll_device_basic_data WHERE device_client = ? ALLOW FILTERING" % BASIC_COLUMNS)
            basics = list(_cassandra_session.execute(client_query, (AccountID,)))
        elif dataLevel == 'inhouse':
            basics = list(_cassandra_session.execute("SELECT %s FROM dll_device_basic_data" % BASIC_COLUMNS))
        else:
            return reply('error', 400, 'Unknown data level', '')

        basics = [row for row in basics if row.device_imei]
        if not basics:
            return reply('error', 400, 'No Devices Found', '')

        all_imeis = [row.device_imei for row in basics]
        client_names = pg_lookup("SELECT client_uid, client_name FROM dll_client_accounts WHERE client_uid = ANY(%s)",
                                 {row.device_client for row in basics})
        subscriptions = pg_lookup(
            "SELECT device_imei_number, subscription_status FROM dll_device_subscriptions WHERE device_imei_number = ANY(%s)",
            all_imeis)
        snapshots = live_snapshots(all_imeis)

        rows = []
        for row in basics:
            client_name = client_names.get(str(row.device_client))
            if not matches(search, row.device_name, row.device_imei, client_name, row.device_car_make,
                           row.device_car_model, row.device_vin_number):
                continue
            rows.append((row, client_name, live_summary(snapshots.get(row.device_imei))))

        status_counts = {name: 0 for name in LIVE_STATUSES}
        for _, _, live in rows:
            status_counts[live['live_status']] += 1
        if status_filter:
            rows = [entry for entry in rows if entry[2]['live_status'] == status_filter]
        rows.sort(key=lambda entry: ((entry[0].device_name or '').lower(), entry[0].device_imei))
        page_rows, pagination = paginate(rows, page, page_size)

        page_imeis = [entry[0].device_imei for entry in page_rows]
        hardware = {row.device_imei: row for row in cassandra_in(
            _cassandra_session,
            "SELECT device_imei, device_vendor, device_hardware FROM dll_device_registrar WHERE device_imei IN ?",
            page_imeis)}
        simcards = {}
        if dataLevel == 'service_provider':
            simcards = pg_lookup("SELECT asset_uid, simcard_number FROM dll_telecom_assets WHERE asset_uid = ANY(%s)",
                                 {entry[0].device_simcard for entry in page_rows})

        devices_found = []
        for row, client_name, live in page_rows:
            hw = hardware.get(row.device_imei)
            item = {
                "device_name": row.device_name,
                "simcard": simcards.get(str(row.device_simcard)) if dataLevel == 'service_provider' else row.device_simcard,
                "simcard_uid": row.device_simcard,
                "car_make": row.device_car_make,
                "car_model": row.device_car_model,
                "vin_number": row.device_vin_number,
                "car_type": row.device_car_type,
                "events_attached": row.events_attached,
                "device_imei": row.device_imei,
                "client_uid": row.device_client,
                "client_name": client_name,
                "hardware": hw.device_vendor if hw else None,
                "hardware_model": hw.device_hardware if hw else None,
                "subscription_status": subscriptions.get(row.device_imei) or "",
                "live": live,
            }
            if dataLevel == 'service_provider':
                item["billing_status"] = row.device_billing_status
                item["subscription_end_date"] = '0'
            devices_found.append(item)

        return paged_reply('Found Devices', devices_found, pagination, status_counts=status_counts)

    except Exception as error:
        # B10 class: `error` is an exception OBJECT. scrub_secrets() passes
        # non-strings through, jsonify then raises TypeError and the caller
        # gets a 500 with no message at all.
        logging.exception('devices: unhandled error')
        return reply('error', 500, str(error), '')


@devices_bp.route("/devices/action", methods=["POST"])
@require_permission('devices.command')
def action():
    
    payload_data = request.get_json()

    try:
        if (len(str(payload_data['data']['device_imei'])) > 3) and (len(str(payload_data['data']['action'])) > 2):

            DeviceLocalID = str(payload_data['data']['device_imei'])
            Action = str(payload_data['data']['action'])

            _cassandra_session = get_cassandra_session()
            if not _cassandra_session:
                return reply('error', 503, STORE_UNAVAILABLE, '')

            logs = []

            if Action == 'delete':
                # Cassandra tables to check/delete
                cassandra_tables = [
                    ("dll_device_registrar", "device_imei"),
                    ("dll_device_basic_data", "device_imei"),
                    ("dll_device_local_configs", "local_device_imei"),
                    ("dll_location_registry", "data_device_imei"),
                    ("dll_wetrack_status_registry", "device_data_imei"),
                ]
                # Postgres tables to check/delete (these remain)
                postgres_tables = [
                    ("dll_fuel_level_logs", "device_imei"),
                    ("dll_mileage_logs", "device_imei"),
                    ("dll_display_params_config", "device_imei")
                ]

                # Helper for Cassandra deletes
                def cassandra_check_and_delete(table, column, value):
                    select_q = f"SELECT {column} FROM {table} WHERE {column} = ? LIMIT 1"
                    delete_q = f"DELETE FROM {table} WHERE {column} = ?"
                    stmt_select = _cassandra_session.prepare(select_q)
                    result = _cassandra_session.execute(stmt_select, (value,))
                    logs.append(f"Cassandra: Running query: {select_q} with value {value}")
                    if result and result.one():
                        logs.append(f"Record found in {table}, proceeding to delete in Cassandra.")
                        stmt_del = _cassandra_session.prepare(delete_q)
                        _cassandra_session.execute(stmt_del, (value,))
                        logs.append(f"Deleted from {table} where {column} = {value} (Cassandra)")
                    else:
                        logs.append(f"No record found in {table} where {column} = {value} (Cassandra)")

                # Helper for Postgres deletes
                def postgres_check_and_delete(table, column, value, cursor):
                    query_check = f"SELECT 1 FROM {table} WHERE {column} = %s LIMIT 1;"
                    query_delete = f"DELETE FROM {table} WHERE {column} = %s;"
                    logs.append(f"Postgres: Running query: {query_check} with value {value}")
                    cursor.execute(query_check, (value,))
                    if cursor.fetchone():  # If a record exists
                        logs.append(f"Record found in {table}, proceeding to delete. (Postgres)")
                        logs.append(f"Running query: {query_delete} with value {value}")
                        cursor.execute(query_delete, (value,))
                        logs.append(f"Deleted from {table} where {column} = {value} (Postgres)")
                    else:
                        logs.append(f"No record found in {table} where {column} = {value} (Postgres)")

                # Delete from Cassandra tables
                for table, col in cassandra_tables:
                    cassandra_check_and_delete(table, col, DeviceLocalID)

                # Delete from Postgres tables
                dbconnect = get_postgres_connection()
                with dbconnect:
                    with dbconnect.cursor() as cursor:
                        for table, col in postgres_tables:
                            postgres_check_and_delete(table, col, DeviceLocalID, cursor)
                    dbconnect.commit()
                logs.append("Cassandra & Postgres deletions committed successfully.")

                return reply('success', 200, 'Device deleted successfully', {"logs": logs})

            elif Action == 'block_billing':
                # Use Cassandra to update device_billing_status to 'blocked'
                update_query = "UPDATE dll_device_basic_data SET device_billing_status = ? WHERE device_imei = ?"
                stmt = _cassandra_session.prepare(update_query)
                _cassandra_session.execute(stmt, ('blocked', DeviceLocalID))
                return reply('success', 200, 'Device Blocking Successful', '')
            
            elif Action == 'enable_billing':
                # Use Cassandra to update device_billing_status to 'running'
                update_query = "UPDATE dll_device_basic_data SET device_billing_status = ? WHERE device_imei = ?"
                stmt = _cassandra_session.prepare(update_query)
                _cassandra_session.execute(stmt, ('running', DeviceLocalID))
                return reply('success', 200, 'Device Enabling Successful', '')

            else:
                return reply('error', 400, 'Unknown Action', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')


#List Devices By Client
@devices_bp.route("/devices/configured/<string:client_id>/client", methods=["GET"])
def ClientConfigured_Devices(client_id):
    """The mobile app's vehicle list: a client's units, read the batched way
    (configured_devices). It made about eight round trips per unit -- 128 s
    for 35 units from a development machine, where the app gives up at 20 s.

    The reply is as it was: billing_status and subscription_status are always
    "running" here (the subscription read beside them was never used).
    """
    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')
    try:
        if(len(str(client_id)) > 5):
            devices_found = configured_devices(_cassandra_session, 'client', str(client_id))
            if devices_found is None:
                return reply('error', 400, 'No Devices Found', '')
            for item in devices_found:
                item["billing_status"] = "running"
                item["subscription_status"] = "running"
            return reply('success', 200, 'Found Devices', devices_found)
        else:
            return reply('error', 400, 'Something Is Missing', '')
    except Exception as error:
        # B10 class: `error` is an exception OBJECT. scrub_secrets() passes
        # non-strings through, jsonify then raises TypeError and the caller
        # gets a 500 with no message at all.
        logging.exception('devices: unhandled error')
        return reply('error', 500, str(error), '')


@devices_bp.route("/devices/filter/clients/<client_uid>/network/group/<group_uid>/filter-out", methods=["GET"])
def FilterRequest(client_uid, group_uid):
    # B9: this route read the module global directly and never called the
    # accessor, so on a cold worker it raised AttributeError on None.
    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')

    try:
        ClientID = str(client_uid)
        GroupID = str(group_uid)
        if(ClientID != 'default_option') and (GroupID != 'default_option'):
            #filter by both
            _group_query = _cassandra_session.prepare("SELECT devices_attached FROM dll_device_groups WHERE group_local_uid = ?")
            rows = _cassandra_session.execute(_group_query, (GroupID,))
            if rows:
                data_adapterTunnel = rows[0]
                data_adapter = json.loads(data_adapterTunnel.devices_attached)
                if(len(data_adapter) > 0):
                    devices_found = []
                    for row in data_adapter:
                        FoundIMEI = row
                        _simcard_query = _cassandra_session.prepare("SELECT device_name, device_simcard, device_car_make, device_car_model, device_vin_number, device_car_type, events_attached, device_billing_status, device_client FROM dll_device_basic_data WHERE device_imei = ?")
                        rows_basic = _cassandra_session.execute(_simcard_query, (FoundIMEI,))
                        DeviceBasicData_Adapter = rows_basic[0] if rows_basic else None
                        if DeviceBasicData_Adapter:
                            SimCard = DeviceBasicData_Adapter.device_simcard
                            # Using PostgreSQL for dll_telecom_assets query
                            conn = get_postgres_connection()
                            cur = conn.cursor()
                            cur.execute("SELECT simcard_number FROM dll_telecom_assets WHERE asset_uid = %s", (SimCard,))
                            rows_simcard = cur.fetchone()
                            conn.close()
                            SimcardData = rows_simcard if rows_simcard else None
                            SimcardNumber = SimcardData[0] if SimcardData else None
                            _hardware_query = _cassandra_session.prepare("SELECT device_vendor, device_hardware FROM dll_device_registrar WHERE device_imei = ?")
                            rows_hardware = _cassandra_session.execute(_hardware_query, (FoundIMEI,))
                            Hardware_dataAdapter = rows_hardware[0] if rows_hardware else None
                            Hardware = Hardware_dataAdapter.device_vendor if Hardware_dataAdapter else None
                            HardwareModel = Hardware_dataAdapter.device_hardware if Hardware_dataAdapter else None
                            _client_query = _cassandra_session.prepare("SELECT client_name FROM dll_client_accounts WHERE client_uid = ?")
                            rows_client = _cassandra_session.execute(_client_query, (DeviceBasicData_Adapter.device_client,))
                            _dataLink = rows_client[0] if rows_client else None
                            _ClientName = _dataLink.client_name if _dataLink else None
                            SingleBasic_Data = {
                                "device_name": DeviceBasicData_Adapter.device_name,
                                "simcard": SimcardNumber,
                                "simcard_uid": SimCard,
                                "car_make": DeviceBasicData_Adapter.device_car_make,
                                "car_model": DeviceBasicData_Adapter.device_car_model,
                                "vin_number": DeviceBasicData_Adapter.device_vin_number,
                                "car_type": DeviceBasicData_Adapter.device_car_type,
                                "events_attached": DeviceBasicData_Adapter.events_attached,
                                "billing_status": DeviceBasicData_Adapter.device_billing_status,
                                "device_imei": FoundIMEI,
                                "client_uid": DeviceBasicData_Adapter.device_client,
                                "client_name": _ClientName,
                                "hardware": Hardware,
                                "hardware_model": HardwareModel
                            }
                            devices_found.append(SingleBasic_Data)
                    return reply('success', 200, 'Found Devices', devices_found)
                else:
                    return reply('error', 400, 'No Devices Found', '')
            else:
                return reply('error', 400, 'No Devices Found', '')
        elif(ClientID != 'default_option') and (GroupID == 'default_option'):
            #filter by client id
            _client_data_query = _cassandra_session.prepare("SELECT device_imei FROM dll_device_basic_data WHERE device_client = ?")
            rows = _cassandra_session.execute(_client_data_query, (ClientID,))
            if rows:
                data_adapter = rows
                devices_found = []
                for row in data_adapter:
                    FoundIMEI = row.device_imei
                    _simcard_query = _cassandra_session.prepare("SELECT device_name, device_simcard, device_car_make, device_car_model, device_vin_number, device_car_type, events_attached, device_billing_status, device_client FROM dll_device_basic_data WHERE device_imei = ?")
                    rows_basic = _cassandra_session.execute(_simcard_query, (FoundIMEI,))
                    DeviceBasicData_Adapter = rows_basic[0] if rows_basic else None
                    if DeviceBasicData_Adapter:
                        SimCard = DeviceBasicData_Adapter.device_simcard
                        # Using PostgreSQL for dll_telecom_assets query
                        conn = get_postgres_connection()
                        cur = conn.cursor()
                        cur.execute("SELECT simcard_number FROM dll_telecom_assets WHERE asset_uid = %s", (SimCard,))
                        rows_simcard = cur.fetchone()
                        conn.close()
                        SimcardData = rows_simcard if rows_simcard else None
                        SimcardNumber = SimcardData[0] if SimcardData else None
                        _hardware_query = _cassandra_session.prepare("SELECT device_vendor, device_hardware FROM dll_device_registrar WHERE device_imei = ?")
                        rows_hardware = _cassandra_session.execute(_hardware_query, (FoundIMEI,))
                        Hardware_dataAdapter = rows_hardware[0] if rows_hardware else None
                        Hardware = Hardware_dataAdapter.device_vendor if Hardware_dataAdapter else None
                        HardwareModel = Hardware_dataAdapter.device_hardware if Hardware_dataAdapter else None
                        _client_query = _cassandra_session.prepare("SELECT client_name FROM dll_client_accounts WHERE client_uid = ?")
                        rows_client = _cassandra_session.execute(_client_query, (DeviceBasicData_Adapter.device_client,))
                        _dataLink = rows_client[0] if rows_client else None
                        _ClientName = _dataLink.client_name if _dataLink else None
                        SingleBasic_Data = {
                            "device_name": DeviceBasicData_Adapter.device_name,
                            "simcard": SimcardNumber,
                            "simcard_uid": SimCard,
                            "car_make": DeviceBasicData_Adapter.device_car_make,
                            "car_model": DeviceBasicData_Adapter.device_car_model,
                            "vin_number": DeviceBasicData_Adapter.device_vin_number,
                            "car_type": DeviceBasicData_Adapter.device_car_type,
                            "events_attached": DeviceBasicData_Adapter.events_attached,
                            "billing_status": DeviceBasicData_Adapter.device_billing_status,
                            "device_imei": FoundIMEI,
                            "client_uid": DeviceBasicData_Adapter.device_client,
                            "client_name": _ClientName,
                            "hardware": Hardware,
                            "hardware_model": HardwareModel
                        }
                        devices_found.append(SingleBasic_Data)
                return reply('success', 200, 'Found Devices', devices_found)
            else:
                return reply('error', 400, 'No Devices Found', '')
        elif(ClientID == 'default_option') and (GroupID != 'default_option'):
            #filter by client id
            _group_query = _cassandra_session.prepare("SELECT devices_attached FROM dll_device_groups WHERE group_local_uid = ?")
            rows = _cassandra_session.execute(_group_query, (GroupID,))
            if rows:
                data_adapterTunnel = rows[0]
                data_adapter = json.loads(data_adapterTunnel.devices_attached)
                if(len(data_adapter) > 0):
                    devices_found = []
                    for row in data_adapter:
                        FoundIMEI = row
                        _simcard_query = _cassandra_session.prepare("SELECT device_name, device_simcard, device_car_make, device_car_model, device_vin_number, device_car_type, events_attached, device_billing_status, device_client FROM dll_device_basic_data WHERE device_imei = ?")
                        rows_basic = _cassandra_session.execute(_simcard_query, (FoundIMEI,))
                        DeviceBasicData_Adapter = rows_basic[0] if rows_basic else None
                        if DeviceBasicData_Adapter:
                            SimCard = DeviceBasicData_Adapter.device_simcard
                            # Using PostgreSQL for dll_telecom_assets query
                            conn = get_postgres_connection()
                            cur = conn.cursor()
                            cur.execute("SELECT simcard_number FROM dll_telecom_assets WHERE asset_uid = %s", (SimCard,))
                            rows_simcard = cur.fetchone()
                            conn.close()
                            SimcardData = rows_simcard if rows_simcard else None
                            SimcardNumber = SimcardData[0] if SimcardData else None
                            _hardware_query = _cassandra_session.prepare("SELECT device_vendor, device_hardware FROM dll_device_registrar WHERE device_imei = ?")
                            rows_hardware = _cassandra_session.execute(_hardware_query, (FoundIMEI,))
                            Hardware_dataAdapter = rows_hardware[0] if rows_hardware else None
                            Hardware = Hardware_dataAdapter.device_vendor if Hardware_dataAdapter else None
                            HardwareModel = Hardware_dataAdapter.device_hardware if Hardware_dataAdapter else None
                            _client_query = _cassandra_session.prepare("SELECT client_name FROM dll_client_accounts WHERE client_uid = ?")
                            rows_client = _cassandra_session.execute(_client_query, (DeviceBasicData_Adapter.device_client,))
                            _dataLink = rows_client[0] if rows_client else None
                            _ClientName = _dataLink.client_name if _dataLink else None
                            SingleBasic_Data = {
                                "device_name": DeviceBasicData_Adapter.device_name,
                                "simcard": SimcardNumber,
                                "simcard_uid": SimCard,
                                "car_make": DeviceBasicData_Adapter.device_car_make,
                                "car_model": DeviceBasicData_Adapter.device_car_model,
                                "vin_number": DeviceBasicData_Adapter.device_vin_number,
                                "car_type": DeviceBasicData_Adapter.device_car_type,
                                "events_attached": DeviceBasicData_Adapter.events_attached,
                                "billing_status": DeviceBasicData_Adapter.device_billing_status,
                                "device_imei": FoundIMEI,
                                "client_uid": DeviceBasicData_Adapter.device_client,
                                "client_name": _ClientName,
                                "hardware": Hardware,
                                "hardware_model": HardwareModel
                            }
                            devices_found.append(SingleBasic_Data)
                    return reply('success', 200, 'Found Devices', devices_found)
                else:
                    return reply('error', 400, 'No Devices Found', '')
            else:
                return reply('error', 400, 'No Devices Found', '')
        elif(ClientID == 'default_option') and (GroupID == 'default_option'):
            return reply("error", 400, "No Filter Parameter", "")
    except Exception as error:
        return reply("error", 500, str(error), "")


#get single configured device details
@devices_bp.route("/devices/configured/<device_imei>/details")
def single_configured_device(device_imei):
    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')
    try:
        if(len(str(device_imei)) > 4):
            _basic_data_query = _cassandra_session.prepare("SELECT device_name, device_simcard, device_car_make, device_car_model, device_vin_number, device_car_type, events_attached, device_billing_status, device_client FROM dll_device_basic_data WHERE device_imei = ?")
            rows = _cassandra_session.execute(_basic_data_query, (device_imei,))
            if rows:
                device_data_adapter = rows[0]
                SimCard = device_data_adapter.device_simcard
                # Using PostgreSQL for dll_telecom_assets query
                conn = get_postgres_connection()
                cur = conn.cursor()
                cur.execute("SELECT simcard_number FROM dll_telecom_assets WHERE asset_uid = %s", (SimCard,))
                rows_simcard = cur.fetchone()
                #conn.close()
                SimcardData = rows_simcard if rows_simcard else None
                SimcardNumber = SimcardData[0] if SimcardData else None

                cur.execute("SELECT subscription_status FROM dll_device_subscriptions WHERE device_imei_number = %s", (FoundIMEI,))
                subscription_record = cur.fetchone()
                expiry_date = subscription_record[0] if subscription_record else 'token_subscription_status_not_found'

                device_data = {
                    "device_name": device_data_adapter.device_name,
                    "simcard": SimcardNumber,
                    "simcard_uid": SimCard,
                    "car_make": device_data_adapter.device_car_make,
                    "car_model": device_data_adapter.device_car_model,
                    "vin_number": device_data_adapter.device_vin_number,
                    "car_type": device_data_adapter.device_car_type,
                    "events_attached": device_data_adapter.events_attached,
                    "billing_status": "running",
                    "client_uid": device_data_adapter.device_client,
                    "subscription_end_date": expiry_date,
                    "device_imei": device_imei
                }
                return reply('success', 200, 'Device Found Successful', device_data)
            else:
                return reply('error', 400, 'No Device Found', '')
        else:
            return reply('error', 400, 'Something Is Missing', '')
    except Exception as error:
        return reply('error', 500, str(error), '')

#search for device
@devices_bp.route("/devices/simcards/create", methods=["POST"])
def search_device():

    dbconnect = db_pool.connect()
    payload_data = request.get_json()

    try:
        if(len(str(payload_data['data']['telecom'])) > 2) and (len(str(payload_data['data']['simcard_number'])) > 2) and (len(str(payload_data['data']['simcard_owner'])) > 2):

            Telecom = str(payload_data['data']['telecom'])
            SimcardNumber = str(payload_data['data']['simcard_number'])
            SimcardOwner = str(payload_data['data']['simcard_owner'])
            SimcardOwner_Parent = str(payload_data['data']['simcard_owner_parent'])

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT * FROM dll_telecom_assets WHERE simcard_number=%s AND asset_telecom=%s;", (SimcardNumber, Telecom,))

                    if(cursor.rowcount == 0):

                        SimcardID = base64.b64encode(str(str(random.randint(45, 9040000))+str(random.randint(150, 1940101))+str(random.randint(670, 9111202)))[:17].encode()).decode()

                        cursor.execute("INSERT INTO dll_telecom_assets VALUES(%s, %s, %s, %s, %s, %s, %s)", (SimcardID, Telecom, SimcardNumber, datetime.datetime.now().date(), SimcardOwner, SimcardOwner_Parent, 'open',))

                        data_back = {
                            "simcard_uid": SimcardID
                        }
                        return reply('success', 200, 'Simcard registered', data_back)

                    elif(cursor.rowcount >= 1):
                        return reply('error', 400, 'Simcard number not available', '')
                    
                    else:
                        return reply('error', 400, 'Unable to complete request', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    

#get simcards
@devices_bp.route("/devices/simcards/all", methods=["GET"])
def get_simcards():

    dbconnect = db_pool.connect()

    try:

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("SELECT * FROM dll_telecom_assets")

                if(cursor.rowcount >= 1):

                    data_adapter = cursor.fetchall()
                    simcard_data = []

                    for row in data_adapter:

                        single_simcard = {
                            "simcard_number": row[2],
                            "simcard_uid": row[0],
                            "telecom": row[1],
                            "date_created": row[3],
                            "simcard_status": row[6]
                        }

                        simcard_data.append(single_simcard)

                    return reply('success', 200, 'Simcards Found', simcard_data)

                elif(cursor.rowcount == 0):
                    return reply('error', 400, 'No Simcards Found', '')
                
                else:
                    return reply('error', 400, 'Unable to complete request', '')

    except Exception as error:
        return reply('error', 500, str(error), '')


@devices_bp.route("/devices/simcards/<simcard_owner>/all", methods=["GET"])
def get_simcards_byOwner(simcard_owner):

    dbconnect = db_pool.connect()

    try:

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("SELECT * FROM dll_telecom_assets WHERE asset_owner=%s", (str(simcard_owner),))

                if(cursor.rowcount >= 1):

                    data_adapter = cursor.fetchall()
                    simcard_data = []

                    for row in data_adapter:

                        single_simcard = {
                            "simcard_number": row[2],
                            "simcard_uid": row[0],
                            "telecom": row[1],
                            "date_created": row[3],
                            "simcard_status": row[6]
                        }

                        simcard_data.append(single_simcard)

                    return reply('success', 200, 'Simcards Found', simcard_data)

                elif(cursor.rowcount == 0):
                    return reply('error', 400, 'No Simcards Found', '')
                
                else:
                    return reply('error', 400, 'Unable to complete request', '')

    except Exception as error:
        return reply('error', 500, str(error), '')

#update simcard
@devices_bp.route("/devices/simcards/update", methods=["PATCH"])
def update_simcard():

    try:

        dbconnect = db_pool.connect()
        payload_data = request.get_json()

        if(len(str(payload_data['data']['simcard_uid'])) > 2) and (len(str(payload_data['data']['simcard_number'])) > 2) and (len(str(payload_data['data']['telecom'])) > 2):

            SimcardUID = str(payload_data['data']['simcard_uid'])
            SimcardNumber = str(payload_data['data']['simcard_number'])
            Telecom = str(payload_data['data']['telecom'])

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT asset_uid FROM dll_telecom_assets WHERE asset_uid=%s;", (SimcardUID,))

                    if(cursor.rowcount == 1):

                        cursor.execute("UPDATE dll_telecom_assets SET asset_telecom=%s, simcard_number=%s WHERE asset_uid=%s;", (Telecom, SimcardNumber, SimcardUID,))

                        return reply('success', 200, 'Simcard Update SuccessFul', '')

                    elif(cursor.rowcount == 0):
                        return reply('error', 400, 'Simcard Unknown', '')
                    else:
                        return reply('error', 400, 'Unable to complete request', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    


#delete simcard
@devices_bp.route("/devices/simcards/<simcard_uid>/delete", methods=["DELETE"])
def delete_simcard(simcard_uid):

    try:
        dbconnect = db_pool.connect()

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("SELECT asset_uid FROM dll_telecom_assets WHERE asset_uid=%s;", (str(simcard_uid),))

                if(cursor.rowcount == 1):

                    cursor.execute("DELETE FROM dll_telecom_assets WHERE asset_uid=%s;", (str(simcard_uid),))

                    return reply('success', 200, 'Simcard deleted SuccessFul', '')

                elif(cursor.rowcount == 0):
                    return reply('error', 400, 'Simcard Unknown', '')
                else:
                    return reply('error', 400, 'Unable to complete request', '')


    except Exception as error:
        return reply('error', 500, str(error), '')



#Create New Event
def _geofence_value_error(condition, value):
    """Why a geofence rule's condition value cannot work, or None.

    The alert engine (alert_engine.load_rules) reads a geofence_breach
    rule's value as {"zones": [geozone_uid, ...], "breach_type":
    "enter" | "exit" | "both"} and silently skips anything else. The mobile
    app used to send a bare "enter" or "exit": the rule was saved, listed,
    and never fired. Refuse what can never be read, rather than store it.
    An empty zone list is allowed -- the console saves a rule first and
    picks its zones afterwards.
    """
    if condition != 'geofence_breach':
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        parsed = None
    if not isinstance(parsed, dict) or not isinstance(parsed.get('zones'), list):
        return ('A geofence rule needs the zones it watches: send '
                'event_condition_value as {"zones": [geozone_uid, ...], '
                '"breach_type": "enter" | "exit" | "both"}.')
    if parsed.get('breach_type', 'both') not in ('enter', 'exit', 'both'):
        return 'breach_type must be enter, exit or both.'
    return None


def _event_value_error(condition, value):
    """Why a rule cannot be checked by the alert engine as saved, or None.

    Geofence rules as above. For the rest, alert_conditions.parse_config is
    what the engine reads the value with, so a value it cannot read is
    refused here rather than saved as a rule that never fires.
    """
    from . import alert_conditions as conditions
    problem = _geofence_value_error(condition, value)
    if problem or condition == conditions.GEOFENCE:
        return problem
    condition = str(condition or '').strip().lower()
    if condition in conditions.UNSUPPORTED:
        return (f'This alert is not available yet: '
                f'{conditions.UNSUPPORTED[condition]}.')
    if condition not in conditions.SUPPORTED:
        return None
    config = conditions.parse_config(condition, value)
    if config is not None and condition == conditions.FUEL_FLAGGED and config['flags']:
        from .fuel_rules import FLAGS
        unknown = [c for c in config['flags']
                   if FLAGS.get(c, ('',))[0] != 'discrepancy']
        if unknown:
            return ('These are not fuel discrepancies: ' + ', '.join(unknown) + '.')
    if config is not None:
        return None
    if condition == conditions.SPEED:
        return (f'The speed limit must be a number of km/h between '
                f'{conditions.SPEED_LIMIT_MIN:g} and {conditions.SPEED_LIMIT_MAX:g}.')
    if condition == conditions.OFFLINE:
        return (f'The offline time must be a number of minutes, at least '
                f'{conditions.OFFLINE_MIN_MINUTES}.')
    if condition == conditions.FUEL_CONSUMPTION:
        return ('Send "profile" to use each vehicle\'s tolerance, or a '
                f'percentage between {conditions.CONSUMPTION_PCT_MIN} and '
                f'{conditions.CONSUMPTION_PCT_MAX}.')
    if condition == conditions.FUEL_FLAGGED:
        return 'Send "all", or the fuel flags to alert on.'
    if condition == conditions.DRIVER_PERMIT:
        return (f'Send the number of days before a permit expires to warn, '
                f'{conditions.PERMIT_DAYS_MIN} to {conditions.PERMIT_DAYS_MAX}.')
    if condition == conditions.DRIVER_UNAUTHORISED:
        return ('Send "all", or what to watch: '
                + ', '.join(conditions.UNAUTHORISED_CHECKS) + '.')
    return 'The trigger value cannot be read.'


# (field, shortest length) every event rule needs.
_EVENT_REQUIRED = (
    ('event_name', 3),
    ('event_description', 3),
    ('event_condition', 3),
    ('event_condition_value', 1),
)


def _text(value):
    """A body value as text; None (or a missing key) is empty, not 'None'."""
    return '' if value is None else str(value).strip()


def event_fields(payload, owner=None):
    """(fields, problem) for an event rule's create or update body.

    A missing field used to raise KeyError, and the reply was a 500 whose
    message was only the key name ("'event_condition_value'"). Now every field
    that is missing or too short is named in one 400.

    payload  the JSON body, {"data": {...}}
    owner    for create: the signed-in account, used when the body sends no
             event_owner_uid. None for update, which takes no owner.

    alert_email, alert_phone_numbers and alert_channels are optional: empty
    text and an empty list when left out.
    """
    data = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None, 'Send the rule as {"data": {...}}.'
    fields = {name: _text(data.get(name)) for name, _ in _EVENT_REQUIRED}
    missing = [name for name, least in _EVENT_REQUIRED if len(fields[name]) < least]
    if owner is not None:
        fields['event_owner_uid'] = _text(data.get('event_owner_uid')) or _text(owner)
        if len(fields['event_owner_uid']) < 3:
            missing.append('event_owner_uid')
    if missing:
        hint = ''
        if 'event_condition_value' in missing and _text(data.get('value')):
            hint = ' (the trigger value goes in event_condition_value, not value)'
        return None, 'Missing or too short: ' + ', '.join(missing) + hint + '.'
    channels = data.get('alert_channels')
    if channels in (None, ''):
        channels = []
    elif isinstance(channels, str):
        channels = [c.strip() for c in channels.split(',') if c.strip()]
    elif not isinstance(channels, list):
        return None, 'alert_channels must be a list, e.g. ["push", "email"].'
    fields['alert_email'] = _text(data.get('alert_email'))
    fields['alert_phone_numbers'] = _text(data.get('alert_phone_numbers'))
    fields['alert_channels'] = json.dumps(channels)
    return fields, None


def _signed_in_account():
    """The account_uid require_signed_in established, or '' for an internal
    caller (X-Service-Key), which must then name the owner itself."""
    user = getattr(g, 'current_user', None) or {}
    return str(user.get('account_uid') or '')


# Anonymous callers are refused whatever AUTH_GATE_MODE says. A customer's
# event_owner_uid (and the event_uid on update) is still checked against their
# own account by access_guard before the route runs.
@devices_bp.route("/events/create", methods=["POST"])
@require_team_can_change('alert rules')
@require_signed_in
def create_new_device_event():

    fields, problem = event_fields(request.get_json(silent=True),
                                   owner=_signed_in_account())
    if problem:
        return reply('error', 400, problem, '')

    problem = _event_value_error(fields['event_condition'], fields['event_condition_value'])
    if problem:
        return reply('error', 400, problem, '')

    try:
        dbconnect = db_pool.connect()
        EventID = str(uuid.uuid4())

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("INSERT INTO dll_device_events VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s);", (EventID, fields['event_name'], fields['event_description'], fields['event_condition'], fields['event_condition_value'], datetime.datetime.now().date(), fields['event_owner_uid'], '0', fields['alert_channels'], fields['alert_email'], fields['alert_phone_numbers'],))

        return reply('success', 200, 'Event Creation SuccessFul', EventID)

    except Exception as error:
        return reply('error',  500, str(error), '')


#update_event value and email

@devices_bp.route("/events/<string:event_uid>/update", methods=["POST"])
@require_team_can_change('alert rules')
@require_signed_in
def update_event(event_uid):

    fields, problem = event_fields(request.get_json(silent=True))
    if problem:
        return reply('error', 400, problem, '')

    problem = _event_value_error(fields['event_condition'], fields['event_condition_value'])
    if problem:
        return reply('error', 400, problem, '')

    try:
        dbconnect = db_pool.connect()

        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("UPDATE dll_device_events SET event_display_name=%s,event_description=%s,event_condition=%s,event_condition_value=%s,notification_alert_method=%s,notification_alert_channel=%s,notification_phone_numbers=%s WHERE event_local_uid=%s;", (fields['event_name'], fields['event_description'], fields['event_condition'], fields['event_condition_value'], fields['alert_channels'], fields['alert_email'], fields['alert_phone_numbers'], str(event_uid),))

                if cursor.rowcount == 0:
                    return reply('error', 400, 'Unable to Find Event', '')

        return reply('success', 200, 'Event Update SuccessFul', '')

    except Exception as error:
        return reply('error', 500, str(error), '')


#get all events of the account
@devices_bp.route("/events/getall", methods=["POST"])
def get_all_events():

    try:

        dbconnect = db_pool.connect()
        payload_data = request.get_json()

        if(len(str(payload_data['data']['load_level'])) > 2) and (len(str(payload_data['data']['owner_uid'])) > 2):

            Load_type = str(payload_data['data']['load_level'])
            Load_owner_uid = str(payload_data['data']['owner_uid'])

            if(Load_type == 'usri'):

                with dbconnect:
                    with dbconnect.cursor() as cursor:
                        _policy = resource_policy()
                        cursor.execute("SELECT * FROM dll_device_events WHERE owner_org_uid=%s OR event_local_uid = ANY(%s);", (Load_owner_uid, _policy.granted_uids('event_rule')))

                        if(cursor.rowcount >= 1):

                            data_adapter = cursor.fetchall()
                            events_data = []

                            for event in data_adapter:
                                single_event = {
                                    "event_uid": event[0],
                                    "event_name": event[1],
                                    "description": event[2],
                                    "condition": event[3],
                                    "condition_value": event[4],
                                    "date_created": event[5],
                                    "device_count": event[7],
                                    "alert_methods": event[8],
                                    "alert_email": event[9],
                                    "alert_phone_numbers": event[10]
                                }

                                events_data.append(single_event)
                            
                            cursor.close()
                            events_data = _policy.apply('event_rule', events_data, 'event_uid')
                            if not events_data:
                                return reply('error', 400, 'No Events Found', '')
                            return reply('success', 200, 'Events Found', events_data)

                        elif(cursor.rowcount == 0):
                            return reply('error', 400, 'No Events Found', '')
                        else:
                            return reply('error', 400, 'Unable to complete request', '')

            elif(Load_type == 'ussrx'):

                with dbconnect:
                    with dbconnect.cursor() as cursor:
                        cursor.execute("SELECT * FROM dll_device_events")

                        if(cursor.rowcount >= 1):

                            data_adapter = cursor.fetchall()
                            events_data = []

                            for event in data_adapter:
                                single_event = {
                                    "event_uid": event[0],
                                    "event_name": event[1],
                                    "description": event[2],
                                    "condition": event[3],
                                    "condition_value": event[4],
                                    "date_created": event[5],
                                    "device_count": event[7],
                                    "event_owner": event[6],
                                    "alert_methods": event[8],
                                    "alert_email": event[9],
                                    "alert_phone_numbers": event[10]
                                }

                                events_data.append(single_event)

                            cursor.close()
                            return reply('success', 200, 'Events Found', events_data)

                        elif(cursor.rowcount == 0):
                            return reply('error', 400, 'No Events Found', '')
                        else:
                            return reply('error', 400, 'Unable to complete request', '')
                        
                pass
            else:
                return reply('error', 400, 'Unknown load level', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    

@devices_bp.route("/events/<string:event_id>/details", methods=["GET"])
def GetEventDetails(event_id):

    try:

        dbconnect = db_pool.connect()

        if(len(str(event_id)) > 2):

                with dbconnect:
                    with dbconnect.cursor() as cursor:
                        cursor.execute("SELECT * FROM dll_device_events WHERE event_local_uid=%s;", (str(event_id),))

                        if(cursor.rowcount >= 1):

                            data_adapter = cursor.fetchone()
                            
                            single_event = {
                                    "event_uid": data_adapter[0],
                                    "event_name": data_adapter[1],
                                    "description": data_adapter[2],
                                    "condition": data_adapter[3],
                                    "condition_value": data_adapter[4],
                                    "date_created": data_adapter[5],
                                    "device_count": data_adapter[7],
                                    "alert_methods": data_adapter[8],
                                    "alert_email": data_adapter[9],
                                    "alert_phone_numbers": data_adapter[10]
                                }
                            
                            return reply('success', 200, 'Events Found', single_event)

                        elif(cursor.rowcount == 0):
                            return reply('error', 400, 'No Event Found', '')
                        else:
                            return reply('error', 400, 'Unable to complete request', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    
#delete event
@devices_bp.route("/events/<event_uid>/delete", methods=["DELETE"])
@require_team_can_change('alert rules')
def delete_event(event_uid):

    try:
        dbconnect = db_pool.connect()
        
        with dbconnect:
            with dbconnect.cursor() as cursor:
                cursor.execute("SELECT event_display_name FROM dll_device_events WHERE event_local_uid=%s;", (str(event_uid),))

                if(cursor.rowcount == 1):

                    cursor.execute("DELETE FROM dll_device_events WHERE event_local_uid=%s;", (str(event_uid),))

                    return reply('success', 200, 'Event Deleted SuccessFul', '')

                elif(cursor.rowcount == 0):
                    return reply('error', 400, 'Event Not Found', '')
                else:
                    return reply('error', 400, 'Unable to complete request', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    

#update device mileage
    
@devices_bp.route("/devices/properties/mileage/update", methods=["POST"])
def UpdateMileage():

    try:

        dbconnect = db_pool.connect()
        payload_data = request.get_json()

        if(len(str(payload_data['data']['device_imei'])) > 5) and (len(str(payload_data['data']['updated_mileage'])) > 0):

            DeviceImei = str(payload_data['data']['device_imei'])
            NewMileage = str(payload_data['data']['updated_mileage'])

            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT * FROM dll_mileage_logs WHERE device_imei=%s;", (DeviceImei,))

                    if(cursor.rowcount == 1):

                        cursor.execute("UPDATE dll_mileage_logs SET mileage_log=%s WHERE device_imei=%s;", (NewMileage, DeviceImei,))

                        return reply('success', 200, 'Mileage Update SuccessFul', '')

                    elif(cursor.rowcount == 0):
                        _saveNewEntry = cursor.execute("INSERT INTO dll_mileage_logs (device_imei, log_date, mileage_log) VALUES(%s, %s, %s)", (DeviceImei, str(datetime.datetime.now().date()), str(NewMileage),))
                        dbconnect.commit()
                        return reply('success', 200, 'Mileage Registration SuccessFul', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    

#update device basic properties

@devices_bp.route("/devices/update/properties", methods=['POST'])
def update_device():
    try:
        dbconnect = db_pool.connect()
        update_payload = request.get_json()
        _cassandra_session = get_cassandra_session()
        if not _cassandra_session:
            logging.warning('update_device: Cassandra session unavailable')
            return reply('error', 503, STORE_UNAVAILABLE, '')

        if (
            len(str(update_payload['data']['device_imei'])) > 4
            and len(str(update_payload['data']['device_name'])) > 1
            and len(str(update_payload['data']['simcard'])) > 4
            and len(str(update_payload['data']['car_make'])) > 2
            and len(str(update_payload['data']['car_model'])) > 2
            and len(str(update_payload['data']['client'])) > 4
            and len(str(update_payload['data']['vin_number'])) > 2
            and len(str(update_payload['data']['car_type'])) > 1
            and len(str(update_payload['data']['current_simcard'])) > 3
        ):

            UpdateImei = str(update_payload['data']['device_imei'])
            UpdateDeviceName = str(update_payload['data']['device_name'])
            UpdateSimcard = str(update_payload['data']['simcard'])
            UpdateCarMake = str(update_payload['data']['car_make'])
            UpdateCarModel = str(update_payload['data']['car_model'])
            UpdateClient = str(update_payload['data']['client'])
            UpdateVinNumber = str(update_payload['data']['vin_number'])
            UpdateCarType = str(update_payload['data']['car_type'])
            UpdateCurrentSimcard = str(update_payload['data']['current_simcard'])

            # Check for device existence in Cassandra instead of Postgres
            select_stmt = _cassandra_session.prepare(
                "SELECT device_hardware FROM dll_device_basic_data WHERE device_imei = ?"
            )
            result = _cassandra_session.execute(select_stmt, (UpdateImei,))
            device_exists = result.one()

            if device_exists:
                # Update device properties in Cassandra (not Postgres)
                update_stmt = _cassandra_session.prepare(
                    """
                    UPDATE dll_device_basic_data SET 
                        device_name = ?, 
                        device_simcard = ?, 
                        device_car_make = ?, 
                        device_car_model = ?, 
                        device_vin_number = ?, 
                        device_client = ?, 
                        device_car_type = ?
                    WHERE device_imei = ?
                    """
                )
                _cassandra_session.execute(
                    update_stmt,
                    (
                        UpdateDeviceName,
                        UpdateSimcard,
                        UpdateCarMake,
                        UpdateCarModel,
                        UpdateVinNumber,
                        UpdateClient,
                        UpdateCarType,
                        UpdateImei,
                    ),
                )

                # Update simcard usage_status in Postgres
                with dbconnect:
                    with dbconnect.cursor() as cursor:
                        cursor.execute(
                            "UPDATE dll_telecom_assets SET usage_status='open' WHERE simcard_number=%s;",
                            (UpdateCurrentSimcard,),
                        )
                        cursor.execute(
                            "UPDATE dll_telecom_assets SET usage_status='used' WHERE simcard_number=%s;",
                            (UpdateSimcard,),
                        )
                    dbconnect.commit()

                return reply('success', 200, 'device properties update successful', '')

            else:
                return reply('error', 400, 'Route Failed, device Not Found', '')

        else:
            return reply('error', 400, 'Something Is Missing', '')

    except Exception as error:
        return reply('error', 500, str(error), '')
    

# ── Rules attached to a unit ────────────────────────────────────────────────
# A unit's rules live in its registry row: Cassandra dll_device_basic_data
# .events_attached, a JSON list of rule uids. The alert engine, the vehicle
# lists and the console's rule editor all read them there.
#
# These three routes used to read and write the Postgres copy of that table,
# which is no longer kept current: a rule attached to a vehicle never reached
# the alert engine, and a vehicle missing from the copy was skipped while the
# reply said it was attached. The copy is still updated where it has the
# vehicle, for anything that reads it.

_RULES_OF = "SELECT events_attached FROM dll_device_basic_data WHERE device_imei = ?"
_SET_RULES = "UPDATE dll_device_basic_data SET events_attached = ? WHERE device_imei = ?"


def _rule_uids(raw):
    """events_attached as a list of rule uids: [] when empty or unreadable."""
    if isinstance(raw, (list, tuple, set)):
        return [str(e) for e in raw]
    try:
        value = json.loads(raw or '[]')
    except (TypeError, ValueError):
        return []
    return [str(e) for e in value] if isinstance(value, list) else []


def _registered_rules(session, statement, imei):
    """The unit's rule uids from the registry; None when it is not registered.
    (The UPDATE below would create a row for an unknown IMEI, so this is asked
    first.)"""
    row = session.execute(statement, (imei,)).one()
    return None if row is None else _rule_uids(row.events_attached)


def _save_rules(session, statement, cursor, imei, rules):
    """The unit's rules to the registry, and to the Postgres copy if it has
    the unit."""
    value = json.dumps(rules)
    session.execute(statement, (value, imei))
    cursor.execute("UPDATE dll_device_basic_data SET events_attached=%s WHERE device_imei=%s",
                   (value, imei))


def _add_to_device_count(cursor, event_uid, change):
    """dll_device_events.device_count, kept as it was: a count in text."""
    cursor.execute("SELECT device_count FROM dll_device_events WHERE event_local_uid=%s",
                   (str(event_uid),))
    row = cursor.fetchone()
    if row is None:
        return  # the rule was deleted: nothing to count against
    try:
        count = int(row[0] or 0)
    except (TypeError, ValueError):
        count = 0
    cursor.execute("UPDATE dll_device_events SET device_count=%s WHERE event_local_uid=%s",
                   (str(max(0, count + change)), str(event_uid)))


#Attach Device to Event
@devices_bp.route("/devices/events/<string:event_uid>/attach", methods=["POST"])
@require_team_can_change('alert rules')
def AttachDevice(event_uid):
    """Attach a rule to units. data says which units were attached, which
    already had the rule and which are not registered; when none could be
    attached for that last reason, it is an error."""
    try:
        payload = request.get_json(silent=True) or {}
        device_list = (payload.get('data') or {}).get('device_list') or []
        if len(str(event_uid)) <= 10 or not isinstance(device_list, list) or not device_list:
            return reply("error", 400, "Some data Is Missing", "")
        event_uid = str(event_uid)

        _cassandra_session = get_cassandra_session()
        if not _cassandra_session:
            return reply('error', 503, STORE_UNAVAILABLE, '')
        rules_of = _cassandra_session.prepare(_RULES_OF)
        set_rules = _cassandra_session.prepare(_SET_RULES)

        outcome = {'attached': [], 'already_attached': [], 'not_found': []}
        dbconnect = db_pool.connect()
        try:
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT device_count, event_condition FROM dll_device_events "
                                   "WHERE event_local_uid=%s", (event_uid,))
                    if cursor.rowcount != 1:
                        return reply('error', 400, "Event Route Not Found", "")
                    from . import alert_conditions
                    if str(cursor.fetchone()[1] or '').strip().lower() in alert_conditions.CLIENT_WIDE:
                        return reply('error', 400,
                                     'This rule covers all your drivers, so it is not '
                                     'attached to vehicles.', '')

                    for imei in dict.fromkeys(str(d) for d in device_list):
                        rules = _registered_rules(_cassandra_session, rules_of, imei)
                        if rules is None:
                            outcome['not_found'].append(imei)
                        elif event_uid in rules:
                            outcome['already_attached'].append(imei)
                        else:
                            _save_rules(_cassandra_session, set_rules, cursor, imei, rules + [event_uid])
                            outcome['attached'].append(imei)

                    if outcome['attached']:
                        _add_to_device_count(cursor, event_uid, len(outcome['attached']))
        finally:
            dbconnect.close()

        if not outcome['attached'] and not outcome['already_attached']:
            return reply("error", 400, "Device Not Found", outcome)
        return reply("success", 200, "Devices Attached SuccessFuly", outcome)

    except Exception as error:
        logging.exception('devices: attaching rule %s failed', event_uid)
        return reply('error', 500, str(error), "")


#remove Event from device

@devices_bp.route("/devices/<string:device_id>/events/<string:event_uid>/remove", methods=["PUT"])
@require_team_can_change('alert rules')
def RemoveEvent(device_id, event_uid):

    try:
        _EventID_Focus = str(event_uid)
        _Device_Focus = str(device_id)

        _cassandra_session = get_cassandra_session()
        if not _cassandra_session:
            return reply('error', 503, STORE_UNAVAILABLE, '')
        rules = _registered_rules(_cassandra_session, _cassandra_session.prepare(_RULES_OF), _Device_Focus)
        if rules is None:
            return reply('error', 400, "Device Not Found", "")
        if _EventID_Focus not in rules:
            return reply("error", 400, "Event Is Not Attached", "")

        rules = [r for r in rules if r != _EventID_Focus]
        dbconnect = db_pool.connect()
        try:
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    _save_rules(_cassandra_session, _cassandra_session.prepare(_SET_RULES),
                                cursor, _Device_Focus, rules)
                    _add_to_device_count(cursor, _EventID_Focus, -1)
        finally:
            dbconnect.close()
        return reply('success', 200, "Event Removed", rules)

    except Exception as error:
        logging.exception('devices: removing rule %s from %s failed', event_uid, device_id)
        return reply('error', 500, str(error), "")


@devices_bp.route("/devices/<string:device_imei>/events", methods=["GET"])
def GetDevice_Events(device_imei):
    """The rules attached to a unit, by name. A rule that has since been
    deleted is left out (it used to fail the whole request)."""
    try:
        _cassandra_session = get_cassandra_session()
        if not _cassandra_session:
            return reply('error', 503, STORE_UNAVAILABLE, '')
        rules = _registered_rules(_cassandra_session, _cassandra_session.prepare(_RULES_OF), str(device_imei))
        if rules is None:
            return reply("error", 400, "Device Not Found", "")
        if not rules:
            return reply("error", 400, "No Events Attached", "")

        dbconnect = db_pool.connect()
        try:
            with dbconnect:
                with dbconnect.cursor() as cursor:
                    cursor.execute("SELECT event_local_uid, event_display_name FROM dll_device_events "
                                   "WHERE event_local_uid = ANY(%s)", (rules,))
                    names = {str(uid): name for uid, name in cursor.fetchall()}
        finally:
            dbconnect.close()

        _AttachedEvents = [{"event_name": names[uid], "event_id": uid} for uid in rules if uid in names]
        _AttachedEvents = resource_policy().apply('event_rule', _AttachedEvents, 'event_id')
        if not _AttachedEvents:
            return reply("error", 400, "No Events Attached", "")
        return reply("success", 200, "Found Events", _AttachedEvents)

    except Exception as error:
        logging.exception('devices: listing rules of %s failed', device_imei)
        return reply("error", 500, str(error), "")


# ── Sync Cassandra device-client mappings into PostgreSQL ────────────────────
# Run once to backfill, then the insert/update hooks keep it current.
@devices_bp.route("/devices/sync-client-devices", methods=["POST"])
def sync_client_devices():
    """
    One-time sync: reads all (device_imei, device_client, device_name) from
    Cassandra dll_device_basic_data and upserts into PostgreSQL dll_client_devices.
    Safe to re-run (uses ON CONFLICT).
    """
    _cassandra_session = get_cassandra_session()
    if not _cassandra_session:
        return reply('error', 503, STORE_UNAVAILABLE, '')

    try:
        rows = _cassandra_session.execute(
            "SELECT device_imei, device_client, device_name FROM dll_device_basic_data"
        )

        conn = get_postgres_connection()
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS dll_client_devices (
                id          SERIAL PRIMARY KEY,
                client_uid  VARCHAR(255) NOT NULL,
                device_imei VARCHAR(50)  NOT NULL UNIQUE,
                device_name VARCHAR(255),
                created_at  TIMESTAMP DEFAULT NOW(),
                updated_at  TIMESTAMP DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_client_devices_client_uid
            ON dll_client_devices (client_uid)
        """)

        synced = 0
        skipped = 0
        for row in rows:
            imei = row.device_imei
            client = row.device_client
            name = getattr(row, 'device_name', None)

            if not imei or not client:
                skipped += 1
                continue

            cur.execute("""
                INSERT INTO dll_client_devices (client_uid, device_imei, device_name)
                VALUES (%s, %s, %s)
                ON CONFLICT (device_imei)
                DO UPDATE SET client_uid = EXCLUDED.client_uid,
                              device_name = EXCLUDED.device_name,
                              updated_at  = NOW()
            """, (client, imei, name))
            synced += 1

        conn.commit()
        cur.close()
        conn.close()

        return reply('success', 200, f'Synced {synced} devices, skipped {skipped}', {
            'synced': synced,
            'skipped': skipped
        })

    except Exception as error:
        return reply('error', 500, str(error), '')
