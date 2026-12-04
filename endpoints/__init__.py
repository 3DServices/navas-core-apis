from flask import Flask
from .users import users_bp
from .devices import devices_bp
from .clients import clients_bp
from .device_configs import device_config
from .data import data_stream
from .management import management_bp
from .geozones import geozones_bp
from .groups import groups_bp
from .data_handler import data_handler_bp
from .finance import finance_bp
from .invoice_requests import invoice_requests_bp
from .json_reports_data import _jsonReports_data_bp
from .tokens_billing import _token_billing
from .veba import _veba
from .statistics import _statistics
from .metrics import metrics_bp as api_metrics_bp, register_metrics_middleware
from .gateways import gateways_bp
from .system32 import _system32
from .server_metrics import metrics_bp as server_metrics_bp
from .system_hardware_apis import _system_hardware_apis
from .rbac import rbac_bp
from .audit import audit_bp
from .auth import auth_bp
from .products_billing import _products_billing
from .product_variant import _products_variant
from .marketplace import marketplace_bp
from .events import device_eventsbp
from .assistant import assistant_bp
from .waswa_data_api import waswa_data_bp
from .pause import pause_bp
from .team import team_bp
from .alert_engine import alerts_bp
from .resources import resources_bp
from .fleet import fleet_bp
from .tokens_usage_routes import token_usage_bp
from .referrals import referrals_bp
from .driver_registry import driver_registry_bp
from .drivers import driversbp
from .fuel_registry import fuel_registry_bp
from .stop_engine import stop_engine_bp
from .branding import branding_bp
from .staff_monitor import staff_monitor_bp
from .access_guard import register_access_guard

def Sentinel_Fleet():
    app = Flask(__name__)

    app.register_blueprint(users_bp)
    app.register_blueprint(devices_bp)
    app.register_blueprint(clients_bp)
    app.register_blueprint(device_config)
    app.register_blueprint(data_stream)
    app.register_blueprint(management_bp)
    app.register_blueprint(geozones_bp)
    app.register_blueprint(groups_bp)
    app.register_blueprint(data_handler_bp)
    app.register_blueprint(finance_bp)
    app.register_blueprint(invoice_requests_bp)
    app.register_blueprint(_jsonReports_data_bp)
    app.register_blueprint(_token_billing)
    app.register_blueprint(_veba)
    app.register_blueprint(_statistics)
    app.register_blueprint(api_metrics_bp)
    app.register_blueprint(gateways_bp)
    app.register_blueprint(_system32)
    app.register_blueprint(server_metrics_bp)
    app.register_blueprint(_system_hardware_apis)
    app.register_blueprint(rbac_bp)
    app.register_blueprint(audit_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(_products_billing)
    app.register_blueprint(_products_variant)
    app.register_blueprint(marketplace_bp)
    app.register_blueprint(device_eventsbp)
    app.register_blueprint(assistant_bp)
    app.register_blueprint(waswa_data_bp)
    app.register_blueprint(pause_bp)
    app.register_blueprint(team_bp)
    app.register_blueprint(alerts_bp)
    app.register_blueprint(resources_bp)
    app.register_blueprint(fleet_bp)
    app.register_blueprint(token_usage_bp)
    app.register_blueprint(referrals_bp)
    app.register_blueprint(driver_registry_bp)
    # Driver scoring rules and scorecards (drivers.py) -- written long ago,
    # never registered until now.
    app.register_blueprint(driversbp)
    app.register_blueprint(fuel_registry_bp)
    app.register_blueprint(stop_engine_bp)
    app.register_blueprint(branding_bp)
    app.register_blueprint(staff_monitor_bp)

    # Register metrics middleware
    register_metrics_middleware(app)

    # Sign-in and tenant checks in front of every route (see access_guard.py)
    register_access_guard(app)

    return app
