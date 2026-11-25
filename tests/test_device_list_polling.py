from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from homeassistant.exceptions import ConfigEntryAuthFailed
import pytest

from custom_components.deco_presence.coordinator import TpLinkDecoData
from custom_components.deco_presence.coordinator import TplinkDecoUpdateCoordinator
from custom_components.deco_presence.exceptions import LoginInvalidException


def _coordinator(interval: int) -> TplinkDecoUpdateCoordinator:
    coordinator = object.__new__(TplinkDecoUpdateCoordinator)
    coordinator.api = MagicMock()
    coordinator.api.async_list_devices = AsyncMock(return_value=[])
    coordinator.data = TpLinkDecoData()
    coordinator.hass = MagicMock()
    coordinator.device_list_interval_seconds = interval
    coordinator._last_device_list_update = None
    return coordinator


@pytest.mark.asyncio
async def test_first_update_always_refreshes_device_list():
    coordinator = _coordinator(0)

    await coordinator._async_update_data()

    coordinator.api.async_list_devices.assert_awaited_once()
    assert coordinator._last_device_list_update is not None


@pytest.mark.asyncio
async def test_disabled_device_list_is_not_refreshed_after_first_update():
    coordinator = _coordinator(0)
    coordinator._last_device_list_update = 100
    data = coordinator.data

    assert await coordinator._async_update_data() is data

    coordinator.api.async_list_devices.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_errors_raise_config_entry_auth_failed():
    coordinator = _coordinator(30)
    coordinator.api.async_list_devices = AsyncMock(
        side_effect=LoginInvalidException(3)
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


def test_device_list_refresh_uses_independent_interval():
    coordinator = _coordinator(300)
    coordinator._last_device_list_update = 100

    with patch("custom_components.deco_presence.coordinator.monotonic", return_value=399):
        assert coordinator._device_list_refresh_due() is False

    with patch("custom_components.deco_presence.coordinator.monotonic", return_value=400):
        assert coordinator._device_list_refresh_due() is True


def test_process_device_list_names_nodes_and_keeps_missing_ones():
    coordinator = _coordinator(30)
    master = "AA:BB:CC:DD:EE:FF"
    satellite = "AA:BB:CC:DD:EE:01"
    unnamed = "AA:BB:CC:DD:EE:02"

    coordinator._process_device_list(
        [
            {"mac": master, "nickname": "living_room", "role": "master"},
            {"mac": satellite, "custom_nickname": "Study", "role": "slave"},
            {"mac": unnamed},
        ]
    )

    decos = coordinator.data.decos
    assert coordinator.data.master_deco is decos[master]
    assert decos[master].name == "Living Room"
    assert decos[satellite].name == "Study"
    assert decos[satellite].master is False
    assert decos[unnamed].name == unnamed
    satellite_deco = decos[satellite]

    # A node missing from the next response is kept so its clients are polled.
    coordinator._process_device_list([{"mac": master, "role": "master"}])

    assert set(coordinator.data.decos) == {master, satellite, unnamed}
    assert coordinator.data.decos[satellite] is satellite_deco
    assert coordinator.data.decos[master].name == master
