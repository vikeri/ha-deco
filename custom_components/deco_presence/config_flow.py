"""Config flow for Deco Presence."""

import asyncio
import logging
import re
from typing import Any

from homeassistant import config_entries
from homeassistant.components.device_tracker.const import CONF_CONSIDER_HOME
from homeassistant.components.device_tracker.const import CONF_SCAN_INTERVAL
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.const import CONF_PASSWORD
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import selector
import aiohttp
import voluptuous as vol

from .__init__ import async_create_and_refresh_coordinators
from .const import CONF_CLIENT_POSTFIX
from .const import CONF_CLIENT_PREFIX
from .const import CONF_DEVICE_LIST_INTERVAL
from .const import CONF_ENABLE_NEW_CLIENT_TRACKERS
from .const import CONF_LINK_CLIENT_DEVICES
from .const import CONF_TIMEOUT_ERROR_RETRIES
from .const import CONF_TIMEOUT_SECONDS
from .const import CONF_VERIFY_SSL
from .const import COORDINATOR_CLIENTS_KEY
from .const import COORDINATOR_DECOS_KEY
from .const import DEFAULT_CONSIDER_HOME
from .const import DEFAULT_ENABLE_NEW_CLIENT_TRACKERS
from .const import DEFAULT_LINK_CLIENT_DEVICES
from .const import DEFAULT_SCAN_INTERVAL
from .const import DEFAULT_TIMEOUT_ERROR_RETRIES
from .const import DEFAULT_TIMEOUT_SECONDS
from .const import DOMAIN
from .exceptions import TimeoutException

_LOGGER: logging.Logger = logging.getLogger(__name__)
SCAN_INTERVAL_OPTIONS = [10, 30, 60, 120]
SCAN_INTERVAL_SELECTOR_OPTIONS = [str(value) for value in SCAN_INTERVAL_OPTIONS]
CONNECTION_SETTINGS = (
    CONF_HOST,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_VERIFY_SSL,
)


def _get_scan_interval(data: dict[str:Any]) -> str:
    scan_interval = data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    try:
        scan_interval = int(scan_interval)
    except (TypeError, ValueError):
        scan_interval = DEFAULT_SCAN_INTERVAL

    if scan_interval not in SCAN_INTERVAL_OPTIONS:
        scan_interval = DEFAULT_SCAN_INTERVAL

    return str(scan_interval)


def _normalize_host(data: dict[str:Any]) -> None:
    """Accept a bare IP/hostname by defaulting to http://."""
    host = data.get(CONF_HOST)
    if isinstance(host, str):
        host = host.strip().rstrip("/")
        if host and "://" not in host:
            host = f"http://{host}"
        data[CONF_HOST] = host


def _error_detail(err: Exception) -> str:
    """Describe an error for the form without leaking the session token."""
    text = re.sub(r"stok=[^/?&'\"\s]*", "stok=<redacted>", str(err))
    return f"{type(err).__name__}: {text}"[:300]


def _normalize_intervals(data: dict[str:Any]) -> None:
    if CONF_SCAN_INTERVAL in data:
        data[CONF_SCAN_INTERVAL] = int(data[CONF_SCAN_INTERVAL])
    if CONF_DEVICE_LIST_INTERVAL in data:
        data[CONF_DEVICE_LIST_INTERVAL] = int(data[CONF_DEVICE_LIST_INTERVAL])


def _validate_intervals(data: dict[str:Any]) -> dict[str, str]:
    """Keep the disjoint interval constraint out of the serialized schema."""
    interval = data.get(CONF_DEVICE_LIST_INTERVAL)
    if interval is not None and interval != 0 and interval < 10:
        return {CONF_DEVICE_LIST_INTERVAL: "invalid_device_list_interval"}
    return {}


def _get_auth_schema(data: dict[str:Any]):
    if data is None:
        data = {}
    return {
        vol.Required(CONF_USERNAME, default=data.get(CONF_USERNAME, "admin")): str,
        vol.Required(CONF_PASSWORD, default=data.get(CONF_PASSWORD, "")): str,
    }


def _get_schema(data: dict[str:Any]):
    if data is None:
        data = {}
    schema = _get_auth_schema(data)
    scan_interval = _get_scan_interval(data)
    device_list_interval = data.get(CONF_DEVICE_LIST_INTERVAL, scan_interval)
    try:
        device_list_interval = int(device_list_interval)
    except (TypeError, ValueError):
        device_list_interval = int(scan_interval)
    if device_list_interval < 0:
        device_list_interval = int(scan_interval)

    schema.update(
        {
            vol.Required(
                CONF_HOST, default=data.get(CONF_HOST, "http://192.168.0.1")
            ): str,
            vol.Required(
                CONF_SCAN_INTERVAL,
                default=scan_interval,
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=SCAN_INTERVAL_SELECTOR_OPTIONS,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Required(
                CONF_DEVICE_LIST_INTERVAL,
                default=device_list_interval,
            ): vol.All(vol.Coerce(int), vol.Range(min=0)),
            vol.Required(
                CONF_CONSIDER_HOME,
                default=data.get(CONF_CONSIDER_HOME, DEFAULT_CONSIDER_HOME),
            ): vol.All(vol.Coerce(int), vol.Range(min=0)),
            vol.Required(
                CONF_TIMEOUT_ERROR_RETRIES,
                default=data.get(
                    CONF_TIMEOUT_ERROR_RETRIES, DEFAULT_TIMEOUT_ERROR_RETRIES
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=0)),
            vol.Required(
                CONF_TIMEOUT_SECONDS,
                default=data.get(CONF_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS),
            ): vol.All(vol.Coerce(int), vol.Range(min=5)),
            vol.Required(
                CONF_VERIFY_SSL,
                default=data.get(CONF_VERIFY_SSL, True),
            ): bool,
            vol.Required(
                CONF_LINK_CLIENT_DEVICES,
                default=data.get(CONF_LINK_CLIENT_DEVICES, DEFAULT_LINK_CLIENT_DEVICES),
            ): bool,
            vol.Required(
                CONF_ENABLE_NEW_CLIENT_TRACKERS,
                default=data.get(
                    CONF_ENABLE_NEW_CLIENT_TRACKERS, DEFAULT_ENABLE_NEW_CLIENT_TRACKERS
                ),
            ): bool,
            vol.Optional(
                CONF_CLIENT_PREFIX,
                description={"suggested_value": data.get(CONF_CLIENT_PREFIX, "")},
            ): str,
            vol.Optional(
                CONF_CLIENT_POSTFIX,
                description={"suggested_value": data.get(CONF_CLIENT_POSTFIX, "")},
            ): str,
        }
    )
    return schema


# Optional keys must be present so clearing them in the options flow persists.
def _ensure_user_input_optionals(data: dict[str:Any]) -> None:
    for key in (CONF_CLIENT_PREFIX, CONF_CLIENT_POSTFIX):
        data.setdefault(key, "")


async def _async_test_credentials(
    hass: HomeAssistant, data: dict[str:Any]
) -> tuple[dict[str, str], dict[str, str]]:
    """Return (form errors, description placeholders); no errors means success."""
    try:
        coordinators = await async_create_and_refresh_coordinators(hass, data)
        await asyncio.gather(
            coordinators[COORDINATOR_DECOS_KEY].async_shutdown(),
            coordinators[COORDINATOR_CLIENTS_KEY].async_shutdown(),
        )
        api = coordinators[COORDINATOR_DECOS_KEY].api
        await api.async_logout()
        await api.async_close_session()
        return {}, {}
    except TimeoutException:
        return {"base": "timeout_connect"}, {}
    except ConfigEntryAuthFailed as err:
        _LOGGER.error("Error authenticating credentials: %s", err)
        return {"base": "invalid_auth"}, {}
    except (ConfigEntryNotReady, aiohttp.ClientConnectorError, aiohttp.InvalidURL) as err:
        _LOGGER.error("Error connecting to host: %s", err)
        return {"base": "cannot_connect"}, {"error": _error_detail(err)}
    except Exception as err:
        _LOGGER.exception("Error testing credentials")
        return {"base": "unknown"}, {"error": _error_detail(err)}


class DecoPresenceFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for deco_presence."""

    VERSION = 1
    reauth_entry: ConfigEntry = None

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""
        errors = {}
        placeholders = {"error": ""}

        if user_input is not None:
            _normalize_host(user_input)
            _normalize_intervals(user_input)
            errors = _validate_intervals(user_input)
            if not errors:
                errors, detail = await _async_test_credentials(self.hass, user_input)
                placeholders.update(detail)
            if not errors:
                _ensure_user_input_optionals(user_input)
                return self.async_create_entry(
                    title=user_input[CONF_HOST], data=user_input
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_get_schema(user_input)),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reauth(self, user_input=None):
        """Perform reauth upon an API authentication error."""
        self.reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Dialog that informs the user that reauth is required."""
        errors = {}
        placeholders = {"error": ""}

        if user_input is not None:
            data = {**self.reauth_entry.data, **user_input}
            errors, detail = await _async_test_credentials(self.hass, data)
            placeholders.update(detail)
            if not errors:
                self.hass.config_entries.async_update_entry(
                    self.reauth_entry, data=data
                )
                await self.hass.config_entries.async_reload(self.reauth_entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(_get_auth_schema(self.reauth_entry.data)),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry):
        return DecoPresenceOptionsFlowHandler(config_entry)


class DecoPresenceOptionsFlowHandler(config_entries.OptionsFlow):
    """Options flow for deco_presence; settings are stored in entry data."""

    def __init__(self, config_entry: ConfigEntry):
        """Initialize options flow."""
        self._original_data = dict(config_entry.data)

    async def async_step_init(self, user_input: dict[str:Any] = None):
        """Handle a flow initialized by the user."""
        errors = {}
        placeholders = {"error": ""}
        data = self._original_data

        if user_input is not None:
            _ensure_user_input_optionals(user_input)
            _normalize_host(user_input)
            _normalize_intervals(user_input)
            data = {**self._original_data, **user_input}
            connection_settings_changed = any(
                data.get(key) != self._original_data.get(key)
                for key in CONNECTION_SETTINGS
            )
            errors = _validate_intervals(data)
            if connection_settings_changed and not errors:
                errors, detail = await _async_test_credentials(self.hass, data)
                placeholders.update(detail)
            if not errors:
                self.hass.config_entries.async_update_entry(
                    entry=self.config_entry,
                    title=data[CONF_HOST],
                    data=data,
                    options={},
                )
                return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(_get_schema(data)),
            errors=errors,
            description_placeholders=placeholders,
        )
