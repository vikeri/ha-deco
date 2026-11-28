"""
Presence-only Home Assistant integration for TP-Link Deco mesh routers.

Stripped-down fork of https://github.com/dkwolf1/ha-deco that only exposes
device_tracker entities telling whether each client is connected (home).
"""

import asyncio
from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.device_tracker.const import (
    DOMAIN as DEVICE_TRACKER_DOMAIN,
)
from homeassistant.components.device_tracker.const import CONF_CONSIDER_HOME
from homeassistant.components.device_tracker.const import CONF_SCAN_INTERVAL
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.const import CONF_PASSWORD
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.helpers import restore_state
import homeassistant.helpers.config_validation as cv
import aiohttp

from .api import TplinkDecoApi
from .api import normalize_name
from .const import CONF_DEVICE_LIST_INTERVAL
from .const import CONF_TIMEOUT_ERROR_RETRIES
from .const import CONF_TIMEOUT_SECONDS
from .const import CONF_VERIFY_SSL
from .const import COORDINATOR_CLIENTS_KEY
from .const import COORDINATOR_DECOS_KEY
from .const import DEFAULT_CONSIDER_HOME
from .const import DEFAULT_SCAN_INTERVAL
from .const import DOMAIN
from .const import PLATFORMS
from .coordinator import TpLinkDecoClient
from .coordinator import TplinkDecoClientUpdateCoordinator
from .coordinator import TplinkDecoUpdateCoordinator

_LOGGER: logging.Logger = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_create_and_refresh_coordinators(
    hass: HomeAssistant,
    config_data: dict[str:Any],
    config_entry: ConfigEntry = None,
    consider_home_seconds=1,
    update_interval: timedelta = None,
    client_data: dict[str:TpLinkDecoClient] = None,
):
    device_list_interval_seconds = config_data.get(CONF_DEVICE_LIST_INTERVAL)
    if device_list_interval_seconds is None:
        device_list_interval_seconds = (
            int(update_interval.total_seconds())
            if update_interval is not None
            else DEFAULT_SCAN_INTERVAL
        )
    else:
        device_list_interval_seconds = int(device_list_interval_seconds)

    # A dedicated session: the integration manages the Deco's login cookie
    # itself, so it must not share Home Assistant's cookie jar or pooled
    # connections with other integrations.
    session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    api = TplinkDecoApi(
        session,
        config_data.get(CONF_HOST),
        config_data.get(CONF_USERNAME),
        config_data.get(CONF_PASSWORD),
        config_data.get(CONF_VERIFY_SSL),
        config_data.get(CONF_TIMEOUT_ERROR_RETRIES),
        config_data.get(CONF_TIMEOUT_SECONDS),
    )
    deco_coordinator = TplinkDecoUpdateCoordinator(
        hass,
        api,
        config_entry,
        update_interval,
        device_list_interval_seconds=device_list_interval_seconds,
    )
    try:
        if config_entry is None:
            await deco_coordinator._async_update_data()
        else:
            await deco_coordinator.async_config_entry_first_refresh()
    except BaseException:
        await session.close()
        raise

    # The node list can include the Decos themselves; they are not clients.
    if client_data:
        for deco_mac in deco_coordinator.data.decos:
            client_data.pop(deco_mac, None)

    clients_coordinator = TplinkDecoClientUpdateCoordinator(
        hass,
        api,
        config_entry,
        deco_coordinator,
        consider_home_seconds,
        update_interval,
        client_data,
    )
    return {
        COORDINATOR_DECOS_KEY: deco_coordinator,
        COORDINATOR_CLIENTS_KEY: clients_coordinator,
    }


async def async_create_config_data(hass: HomeAssistant, config_entry: ConfigEntry):
    consider_home_seconds = config_entry.data.get(
        CONF_CONSIDER_HOME, DEFAULT_CONSIDER_HOME
    )
    scan_interval_seconds = config_entry.data.get(
        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
    )
    update_interval = timedelta(seconds=scan_interval_seconds)

    # The Deco only lists connected clients. Seed the client list from the
    # entity registry so trackers for absent clients survive a restart.
    existing_entries = entity_registry.async_entries_for_config_entry(
        entity_registry.async_get(hass),
        config_entry.entry_id,
    )
    restore_state_data = restore_state.async_get(hass)
    # async_get_stored_state is available starting with Home Assistant 2026.11.
    get_stored_state = getattr(restore_state_data, "async_get_stored_state", None)
    if get_stored_state is None:
        get_stored_state = restore_state_data.last_states.get
    client_data = {}
    for entry in existing_entries:
        if entry.domain != DEVICE_TRACKER_DOMAIN or entry.disabled_by is not None:
            continue
        if get_stored_state(entry.entity_id) is None:
            continue
        client = TpLinkDecoClient(entry.unique_id)
        client.name = normalize_name(entry.original_name)
        client_data[entry.unique_id] = client

    return await async_create_and_refresh_coordinators(
        hass,
        config_entry.data,
        config_entry,
        consider_home_seconds,
        update_interval,
        client_data,
    )


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    """Set up this integration using UI."""
    _LOGGER.debug("async_setup_entry: Config entry %s", config_entry.entry_id)
    hass.data.setdefault(DOMAIN, {})

    data = await async_create_config_data(hass, config_entry)
    hass.data[DOMAIN][config_entry.entry_id] = data

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    config_entry.async_create_background_task(
        hass,
        data[COORDINATOR_CLIENTS_KEY].async_refresh(),
        name=f"{DOMAIN} initial client refresh",
    )
    config_entry.async_on_unload(config_entry.add_update_listener(update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Handle removal of an entry."""
    _LOGGER.debug("async_unload_entry: Config entry %s", config_entry.entry_id)

    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if data is None:
        return True

    if not await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS):
        return False

    deco_coordinator = data[COORDINATOR_DECOS_KEY]
    clients_coordinator = data[COORDINATOR_CLIENTS_KEY]
    await asyncio.gather(
        deco_coordinator.async_shutdown(), clients_coordinator.async_shutdown()
    )
    await clients_coordinator.async_close()
    await deco_coordinator.api.async_logout()
    await deco_coordinator.api.async_close_session()

    hass.data[DOMAIN].pop(config_entry.entry_id, None)
    return True


async def update_listener(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Reload the entry after its options change."""
    await hass.config_entries.async_reload(config_entry.entry_id)
