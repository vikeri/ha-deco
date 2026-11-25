"""Tests for restoring disconnected Deco client trackers."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from homeassistant.components.device_tracker.const import CONF_CONSIDER_HOME
from homeassistant.components.device_tracker.const import CONF_SCAN_INTERVAL
import pytest

from custom_components.deco_presence import async_create_and_refresh_coordinators
from custom_components.deco_presence import async_create_config_data
from custom_components.deco_presence.const import CONF_DEVICE_LIST_INTERVAL
from custom_components.deco_presence.const import COORDINATOR_CLIENTS_KEY
from custom_components.deco_presence.const import COORDINATOR_DECOS_KEY
from custom_components.deco_presence.const import DEFAULT_SCAN_INTERVAL


def _entry(
    unique_id: str,
    *,
    domain: str = "device_tracker",
    disabled_by=None,
):
    return SimpleNamespace(
        domain=domain,
        disabled_by=disabled_by,
        entity_id=f"{domain}.{unique_id.lower().replace(':', '_')}",
        unique_id=unique_id,
        original_name=f"  {unique_id}  ",
    )


def _stored_state():
    return SimpleNamespace(state=SimpleNamespace(attributes={}))


def _capture_coordinator_data(coordinator_data):
    async def capture_coordinators(
        hass,
        config_data,
        config_entry,
        consider_home_seconds,
        update_interval,
        client_data,
    ):
        coordinator_data.update(
            consider_home_seconds=consider_home_seconds,
            update_interval=update_interval,
            client_data=client_data,
        )
        return {}

    return capture_coordinators


async def _create_config_data(entries, restore_data, coordinator_data, data=None):
    with (
        patch(
            "custom_components.deco_presence.entity_registry.async_entries_for_config_entry",
            return_value=entries,
        ),
        patch("custom_components.deco_presence.entity_registry.async_get"),
        patch(
            "custom_components.deco_presence.restore_state.async_get",
            return_value=restore_data,
        ),
        patch(
            "custom_components.deco_presence.async_create_and_refresh_coordinators",
            new=AsyncMock(side_effect=_capture_coordinator_data(coordinator_data)),
        ),
    ):
        config_entry = MagicMock()
        config_entry.entry_id = "entry"
        config_entry.data = {} if data is None else data
        await async_create_config_data(MagicMock(), config_entry)


@pytest.mark.asyncio
async def test_restore_seeds_unavailable_tracker():
    entry = _entry("AA:BB:CC:DD:EE:01")
    coordinator_data = {}
    restore_data = SimpleNamespace(
        async_get_stored_state=lambda entity_id: _stored_state()
    )

    await _create_config_data([entry], restore_data, coordinator_data)

    assert list(coordinator_data["client_data"]) == [entry.unique_id]
    assert coordinator_data["client_data"][entry.unique_id].name == entry.original_name
    assert coordinator_data["update_interval"] == timedelta(
        seconds=DEFAULT_SCAN_INTERVAL
    )


@pytest.mark.asyncio
async def test_restore_falls_back_to_last_states_on_older_home_assistant():
    entry = _entry("AA:BB:CC:DD:EE:01")
    other = _entry("AA:BB:CC:DD:EE:02")
    coordinator_data = {}
    # Older restore_state data has no async_get_stored_state helper.
    restore_data = SimpleNamespace(last_states={entry.entity_id: _stored_state()})

    await _create_config_data(
        [entry, other],
        restore_data,
        coordinator_data,
        {CONF_CONSIDER_HOME: 60, CONF_SCAN_INTERVAL: 10},
    )

    assert list(coordinator_data["client_data"]) == [entry.unique_id]
    assert coordinator_data["consider_home_seconds"] == 60
    assert coordinator_data["update_interval"] == timedelta(seconds=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry,state",
    [
        (_entry("AA:BB:CC:DD:EE:03", disabled_by="user"), _stored_state()),
        (_entry("AA:BB:CC:DD:EE:04", domain="sensor"), _stored_state()),
        (_entry("AA:BB:CC:DD:EE:05"), None),
    ],
)
async def test_restore_skips_ineligible_registry_entries(entry, state):
    coordinator_data = {}
    restore_data = SimpleNamespace(async_get_stored_state=lambda entity_id: state)

    await _create_config_data([entry], restore_data, coordinator_data)

    assert coordinator_data["client_data"] == {}


def _patch_coordinators(deco_macs):
    deco_coordinator = MagicMock()
    deco_coordinator.data.decos = {mac: MagicMock() for mac in deco_macs}
    deco_coordinator._async_update_data = AsyncMock()
    deco_coordinator.async_config_entry_first_refresh = AsyncMock()
    deco_class = MagicMock(return_value=deco_coordinator)
    clients_class = MagicMock()
    return (
        deco_coordinator,
        deco_class,
        clients_class,
        (
            patch("custom_components.deco_presence.async_get_clientsession"),
            patch("custom_components.deco_presence.TplinkDecoApi"),
            patch(
                "custom_components.deco_presence.TplinkDecoUpdateCoordinator",
                deco_class,
            ),
            patch(
                "custom_components.deco_presence.TplinkDecoClientUpdateCoordinator",
                clients_class,
            ),
        ),
    )


@pytest.mark.asyncio
async def test_discovered_decos_are_removed_from_restored_clients():
    deco_coordinator, deco_class, clients_class, patches = _patch_coordinators(
        ["AA:BB:CC:DD:EE:01"]
    )
    client_data = {
        "AA:BB:CC:DD:EE:01": MagicMock(),
        "AA:BB:CC:DD:EE:02": MagicMock(),
    }
    config_entry = MagicMock()

    with patches[0], patches[1], patches[2], patches[3]:
        result = await async_create_and_refresh_coordinators(
            MagicMock(),
            {CONF_DEVICE_LIST_INTERVAL: "120"},
            config_entry,
            180,
            timedelta(seconds=30),
            client_data,
        )

    assert list(client_data) == ["AA:BB:CC:DD:EE:02"]
    deco_coordinator.async_config_entry_first_refresh.assert_awaited_once_with()
    deco_coordinator._async_update_data.assert_not_awaited()
    assert deco_class.call_args.kwargs["device_list_interval_seconds"] == 120
    assert clients_class.call_args.args[-1] is client_data
    assert result == {
        COORDINATOR_DECOS_KEY: deco_coordinator,
        COORDINATOR_CLIENTS_KEY: clients_class.return_value,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update_interval,expected",
    [(None, DEFAULT_SCAN_INTERVAL), (timedelta(seconds=60), 60)],
)
async def test_device_list_interval_defaults_to_scan_interval(update_interval, expected):
    deco_coordinator, deco_class, _clients_class, patches = _patch_coordinators([])

    with patches[0], patches[1], patches[2], patches[3]:
        await async_create_and_refresh_coordinators(
            MagicMock(), {}, update_interval=update_interval
        )

    # Without a config entry (config flow credential check) refresh directly.
    deco_coordinator._async_update_data.assert_awaited_once_with()
    deco_coordinator.async_config_entry_first_refresh.assert_not_awaited()
    assert deco_class.call_args.kwargs["device_list_interval_seconds"] == expected
