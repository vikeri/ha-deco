"""Tests for entry setup, initial background refreshes, and reloads."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from custom_components.deco_presence import async_setup_entry
from custom_components.deco_presence import update_listener
from custom_components.deco_presence.const import COORDINATOR_CLIENTS_KEY
from custom_components.deco_presence.const import COORDINATOR_DECOS_KEY
from custom_components.deco_presence.const import DOMAIN
from custom_components.deco_presence.const import PLATFORMS


@pytest.mark.asyncio
async def test_initial_client_refresh_remains_background_task():
    """Ensure the initial refresh does not create a foreground debouncer task."""
    deco_coordinator = MagicMock()
    clients_coordinator = MagicMock()
    clients_coordinator.async_refresh = AsyncMock()
    clients_coordinator.async_request_refresh = AsyncMock()
    coordinator_data = {
        COORDINATOR_DECOS_KEY: deco_coordinator,
        COORDINATOR_CLIENTS_KEY: clients_coordinator,
    }

    scheduled_names = []

    def capture_background_task(_hass, target, name):
        scheduled_names.append(name)
        target.close()

    config_entry = MagicMock()
    config_entry.entry_id = "entry"
    config_entry.data = {}
    config_entry.async_create_background_task.side_effect = capture_background_task
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock()),
    )

    with patch(
        "custom_components.deco_presence.async_create_config_data",
        new=AsyncMock(return_value=coordinator_data),
    ):
        assert await async_setup_entry(hass, config_entry) is True

    assert hass.data[DOMAIN][config_entry.entry_id] is coordinator_data
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
        config_entry, PLATFORMS
    )
    clients_coordinator.async_refresh.assert_called_once_with()
    clients_coordinator.async_request_refresh.assert_not_called()
    assert scheduled_names == ["deco_presence initial client refresh"]
    config_entry.async_on_unload.assert_called_once()


@pytest.mark.asyncio
async def test_update_listener_reloads_entry():
    hass = MagicMock()
    hass.config_entries.async_reload = AsyncMock()
    config_entry = SimpleNamespace(entry_id="entry")

    await update_listener(hass, config_entry)

    hass.config_entries.async_reload.assert_awaited_once_with("entry")
