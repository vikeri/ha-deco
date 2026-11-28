"""Constants for Deco Presence."""

from homeassistant.components.device_tracker.const import (
    DEFAULT_CONSIDER_HOME as DEFAULT_CONSIDER_HOME_SPAN,
)

DOMAIN = "deco_presence"

# The Deco signs requests with md5("admin" + owner password); its own web UI
# hardcodes "admin" and has no username field, so neither do we.
DECO_USERNAME = "admin"

COORDINATOR_CLIENTS_KEY = "clients"
COORDINATOR_DECOS_KEY = "decos"

DEFAULT_CONSIDER_HOME = DEFAULT_CONSIDER_HOME_SPAN.total_seconds()
DEFAULT_ENABLE_NEW_CLIENT_TRACKERS = False
DEFAULT_LINK_CLIENT_DEVICES = True
DEFAULT_SCAN_INTERVAL = 30
DEFAULT_TIMEOUT_ERROR_RETRIES = 1
DEFAULT_TIMEOUT_SECONDS = 30

# Attributes
ATTR_CONNECTION_TYPE = "connection_type"
ATTR_DECO_DEVICE = "deco_device"
ATTR_DECO_MAC = "deco_mac"
ATTR_INTERFACE = "interface"
ATTR_UI_DEVICE_NAME = "ui_device_name"

# Config
CONF_CLIENT_PREFIX = "client_prefix"
CONF_CLIENT_POSTFIX = "client_postfix"
CONF_DEVICE_LIST_INTERVAL = "device_list_interval"
CONF_ENABLE_NEW_CLIENT_TRACKERS = "enable_new_client_trackers"
CONF_LINK_CLIENT_DEVICES = "link_client_devices"
CONF_TIMEOUT_ERROR_RETRIES = "timeout_error_retries"
CONF_TIMEOUT_SECONDS = "timeout_seconds"
CONF_VERIFY_SSL = "verify_ssl"

# Signals
SIGNAL_CLIENT_ADDED = f"{DOMAIN}-client-added"

PLATFORMS = ["device_tracker"]
