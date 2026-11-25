"""Coordinators that poll the Deco for its nodes and connected clients."""

from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
import ipaddress
import logging
from time import monotonic
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import TplinkDecoApi
from .api import normalize_name
from .const import DOMAIN
from .const import SIGNAL_CLIENT_ADDED
from .exceptions import LoginForbiddenException
from .exceptions import LoginInvalidException
from .exceptions import TimeoutException
from .exceptions import TransientConnectionException

_LOGGER: logging.Logger = logging.getLogger(__name__)
GLOBAL_FALLBACK_PROBE_INTERVAL_SECONDS = 300
CLIENT_BACKOFF_INITIAL_SECONDS = 30
CLIENT_BACKOFF_MAX_SECONDS = 300


def filter_invalid_ip(ip_address):
    try:
        # Check that it parsed to an IP address
        ipaddress.ip_address(ip_address)
        return ip_address
    except ValueError:
        return None


def snake_case_to_title_space(str):
    return " ".join([w.title() for w in str.split("_")])


async def async_call_and_propagate_config_error(func, *args, **kwargs):
    try:
        return await func(*args, **kwargs)
    except (LoginForbiddenException, LoginInvalidException) as err:
        raise ConfigEntryAuthFailed from err


class TpLinkDeco:
    """A Deco mesh node. Only used to know which nodes to query for clients."""

    def __init__(self, mac: str) -> None:
        self.mac = mac
        self.name = None
        self.master = None

    def update(self, data: dict[str, Any]) -> None:
        custom_nickname = data.get("custom_nickname")
        nickname = data.get("nickname")
        if custom_nickname:
            self.name = normalize_name(custom_nickname)
        elif nickname:
            self.name = normalize_name(snake_case_to_title_space(nickname))
        else:
            self.name = self.mac
        self.master = data.get("role") == "master"


class TpLinkDecoClient:
    """A client device seen by the Deco network."""

    def __init__(self, mac: str) -> None:
        self.mac = mac
        self.name = None
        self.ip_address = None
        self.online = False
        self.connection_type = None
        self.interface = None
        self.deco_mac = None
        self.last_activity = None

    def update(
        self,
        data: dict[str:Any],
        deco_mac: str,
        utc_point_in_time: datetime,
    ) -> None:
        self.deco_mac = deco_mac
        self.name = normalize_name(data.get("name"))
        self.ip_address = filter_invalid_ip(data.get("ip"))
        self.online = data.get("online")
        self.connection_type = data.get("connection_type")
        self.interface = data.get("interface")
        self.last_activity = utc_point_in_time


class TpLinkDecoData:
    """Class for coordinator data."""

    def __init__(
        self,
        master_deco: TpLinkDeco = None,
        decos: dict[str:TpLinkDeco] = None,
    ) -> None:
        self.master_deco = master_deco
        self.decos = {} if decos is None else decos


class TplinkDecoUpdateCoordinator(DataUpdateCoordinator):
    """Poll the Deco node list, which client polling iterates over."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: TplinkDecoApi,
        config_entry: ConfigEntry,
        update_interval: timedelta = None,
        data: TpLinkDecoData = None,
        device_list_interval_seconds: int = 30,
    ) -> None:
        """Initialize."""
        self.api = api
        self.device_list_interval_seconds = device_list_interval_seconds
        self._last_device_list_update: float | None = None

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}-decos",
            update_interval=update_interval,
        )
        # Must happen after super().__init__
        self.data = TpLinkDecoData() if data is None else data

    async def _async_update_data(self):
        """Refresh the node list when it is due."""
        if not self._device_list_refresh_due():
            return self.data

        new_decos = await async_call_and_propagate_config_error(
            self.api.async_list_devices
        )
        self._process_device_list(new_decos)
        self._last_device_list_update = monotonic()
        return self.data

    def _device_list_refresh_due(self) -> bool:
        """Return whether device_list should be refreshed this cycle."""
        if self._last_device_list_update is None:
            return True
        if self.device_list_interval_seconds == 0:
            return False
        return (
            monotonic() - self._last_device_list_update
            >= self.device_list_interval_seconds
        )

    def _process_device_list(self, new_decos: list[dict[str, Any]]) -> None:
        """Update cached Deco data from a device_list response."""
        old_decos = self.data.decos
        master_deco = None
        decos = {}
        for new_deco in new_decos:
            mac = new_deco["mac"]
            deco = old_decos.get(mac)
            if deco is None:
                deco = TpLinkDeco(mac)
                _LOGGER.debug("_async_update_data: Found new deco mac=%s", deco.mac)
            deco.update(new_deco)
            decos[mac] = deco
            if deco.master:
                master_deco = deco

        # Keep nodes the API stopped returning so their clients are still polled.
        for mac, old_deco in old_decos.items():
            decos.setdefault(mac, old_deco)

        self.data = TpLinkDecoData(master_deco, decos)


class TplinkDecoClientUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: TplinkDecoApi,
        config_entry: ConfigEntry,
        deco_update_coordinator: TplinkDecoUpdateCoordinator,
        consider_home_seconds: int,
        update_interval: timedelta = None,
        data: dict[str:TpLinkDecoClient] = None,
    ) -> None:
        """Initialize."""
        self.api = api
        self._deco_update_coordinator = deco_update_coordinator
        self._consider_home_seconds = consider_home_seconds
        self._on_close: list[Callable] = []

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}-clients",
            update_interval=update_interval,
        )
        # Must happen after super().__init__
        self.data = {} if data is None else data
        self._use_global_client_query = False
        self._next_per_node_probe = 0.0
        self._client_backoff_until = 0.0
        self._client_backoff_seconds = 0.0
        self._last_logged_500_error: str | None = None

    @property
    def is_backed_off(self) -> bool:
        """Return whether client polling is currently backed off."""
        return monotonic() < self._client_backoff_until

    @property
    def remaining_backoff_seconds(self) -> int:
        """Return the remaining backoff time in seconds."""
        remaining = self._client_backoff_until - monotonic()
        return max(0, int(round(remaining)))

    def _apply_client_backoff(self, err: Exception) -> None:
        """Apply capped exponential backoff on HTTP 500 response."""
        if self._client_backoff_seconds <= 0.0:
            self._client_backoff_seconds = float(CLIENT_BACKOFF_INITIAL_SECONDS)
        else:
            self._client_backoff_seconds = min(
                self._client_backoff_seconds * 2,
                float(CLIENT_BACKOFF_MAX_SECONDS),
            )
        self._client_backoff_until = monotonic() + self._client_backoff_seconds

        status = getattr(err, "status", 500)
        message = getattr(err, "message", "Internal Server Error")
        error_key = f"{status}_{message}"

        if self._last_logged_500_error != error_key:
            _LOGGER.warning(
                "Client list query returned HTTP %s (%s); backing off for %d seconds and preserving client states",
                status,
                message,
                int(self._client_backoff_seconds),
            )
            self._last_logged_500_error = error_key
        else:
            _LOGGER.debug(
                "Client list query returned HTTP %s (%s); backing off for %d seconds",
                status,
                message,
                int(self._client_backoff_seconds),
            )

    def _reset_client_backoff(self) -> None:
        """Reset exponential backoff after a successful response."""
        if self._client_backoff_seconds > 0.0:
            _LOGGER.info("Client list query recovered after HTTP 500 backoff")
        self._client_backoff_seconds = 0.0
        self._client_backoff_until = 0.0
        self._last_logged_500_error = None

    async def _async_list_clients_per_deco(self, deco_macs: list[str]):
        """List clients per Deco without failing the complete refresh."""
        responses = []
        failed_deco_macs = set()
        for deco_mac in deco_macs:
            try:
                response = await async_call_and_propagate_config_error(
                    self.api.async_list_clients,
                    deco_mac,
                    timeout_error_retries=0,
                )
            except aiohttp.ClientResponseError as err:
                if err.status < 500:
                    raise
                failed_deco_macs.add(deco_mac)
                _LOGGER.debug("Per-node client_list failed for %s: %s", deco_mac, err)
            except TimeoutException as err:
                failed_deco_macs.add(deco_mac)
                _LOGGER.debug(
                    "Per-node client_list timed out for %s: %s", deco_mac, err
                )
            except TransientConnectionException as err:
                failed_deco_macs.add(deco_mac)
                _LOGGER.debug(
                    "Per-node client_list connection failed for %s after retries: %s",
                    deco_mac,
                    err,
                )
            else:
                responses.append((deco_mac, response))

        return responses, failed_deco_macs

    async def _async_list_clients_global(self):
        """List all clients once without timeout retries."""
        master_deco = self._deco_update_coordinator.data.master_deco
        deco_macs = [master_deco.mac if master_deco is not None else "default"]
        responses = [
            await async_call_and_propagate_config_error(
                self.api.async_list_clients,
                timeout_error_retries=0,
            )
        ]
        return deco_macs, responses

    async def _async_update_data(self):
        """Update data via api."""
        if len(self._deco_update_coordinator.data.decos) == 0:
            return self.data

        if self.is_backed_off:
            _LOGGER.debug(
                "Client polling is backed off until %.1f (%ds remaining); preserving previous client states",
                self._client_backoff_until,
                self.remaining_backoff_seconds,
            )
            return self.data

        old_clients = self.data
        clients = {}
        client_added = False
        # List clients for all decos if _deco_update_coordinator is not provided
        deco_macs = list(self._deco_update_coordinator.data.decos)
        utc_point_in_time = dt_util.utcnow()

        failed_deco_macs = set()
        should_try_per_node = (
            not self._use_global_client_query
            or monotonic() >= self._next_per_node_probe
        )

        server_500_error = None
        if should_try_per_node:
            (
                deco_client_responses,
                failed_deco_macs,
            ) = await self._async_list_clients_per_deco(deco_macs)
            if deco_client_responses:
                if self._use_global_client_query:
                    _LOGGER.info(
                        "Per-node client_list recovered; leaving global fallback"
                    )
                self._use_global_client_query = False
            else:
                self._use_global_client_query = True
                self._next_per_node_probe = (
                    monotonic() + GLOBAL_FALLBACK_PROBE_INTERVAL_SECONDS
                )
                _LOGGER.debug(
                    "All per-node client_list queries failed; using global fallback"
                )
                try:
                    deco_macs, responses = await self._async_list_clients_global()
                    deco_client_responses = list(zip(deco_macs, responses))
                    failed_deco_macs.clear()
                except aiohttp.ClientResponseError as err:
                    if err.status < 500:
                        raise
                    server_500_error = err
                    deco_client_responses = []
        else:
            try:
                deco_macs, responses = await self._async_list_clients_global()
                deco_client_responses = list(zip(deco_macs, responses))
            except aiohttp.ClientResponseError as err:
                if err.status < 500:
                    raise
                server_500_error = err
                deco_client_responses = []

        if server_500_error is not None:
            self._apply_client_backoff(server_500_error)
            return self.data

        self._reset_client_backoff()

        if len(deco_client_responses) > 0:
            for deco_mac, deco_clients in deco_client_responses:
                for deco_client in deco_clients:
                    client_mac = deco_client["mac"]
                    client = old_clients.get(client_mac)
                    if client is None:
                        client_added = True
                        client = TpLinkDecoClient(client_mac)
                        _LOGGER.debug(
                            "_async_update_data: Found new client mac=%s", client.mac
                        )
                    client.update(deco_client, deco_mac, utc_point_in_time)
                    clients[client_mac] = client

        # Copy over clients no longer online
        for client in old_clients.values():
            mac = client.mac
            if mac not in clients:
                clients[mac] = client
                if client.deco_mac in failed_deco_macs:
                    continue
                if client.last_activity is None:
                    client.online = False
                else:
                    client.online = (
                        utc_point_in_time - client.last_activity
                    ).total_seconds() < self._consider_home_seconds

        if client_added:
            async_dispatcher_send(self.hass, SIGNAL_CLIENT_ADDED)

        return clients

    @callback
    def on_close(self, func: CALLBACK_TYPE) -> None:
        """Add a function to call when coordinator is closed."""
        self._on_close.append(func)

    async def async_close(self) -> None:
        """Call functions on close."""
        for func in self._on_close:
            try:
                func()
            except Exception as err:
                _LOGGER.error("Error calling on_close function %s: %s", func, err)
        self._on_close.clear()
