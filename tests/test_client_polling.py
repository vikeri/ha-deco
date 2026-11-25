"""Tests for client polling, error backoff, and recovery."""

from datetime import timedelta
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util import dt as dt_util
import pytest

from custom_components.deco_presence.const import SIGNAL_CLIENT_ADDED
from custom_components.deco_presence.coordinator import CLIENT_BACKOFF_INITIAL_SECONDS
from custom_components.deco_presence.coordinator import CLIENT_BACKOFF_MAX_SECONDS
from custom_components.deco_presence.coordinator import (
    GLOBAL_FALLBACK_PROBE_INTERVAL_SECONDS,
)
from custom_components.deco_presence.coordinator import TpLinkDecoClient
from custom_components.deco_presence.coordinator import TplinkDecoClientUpdateCoordinator
from custom_components.deco_presence.coordinator import TplinkDecoUpdateCoordinator
from custom_components.deco_presence.exceptions import LoginForbiddenException
from custom_components.deco_presence.exceptions import TimeoutException
from custom_components.deco_presence.exceptions import TransientConnectionException


def _client_response_error(
    status: int = 500,
    message: str = "Internal Server Error",
    url: str = "https://192.168.0.1/cgi-bin/luci/;stok=SECRET_STOK_99999/admin/client?form=client_list",
):
    request_info = MagicMock()
    request_info.real_url = url
    request_info.url = url
    return aiohttp.ClientResponseError(
        request_info=request_info,
        history=(),
        status=status,
        message=message,
    )


def _client_coordinator() -> TplinkDecoClientUpdateCoordinator:
    coordinator = object.__new__(TplinkDecoClientUpdateCoordinator)
    coordinator.api = MagicMock()
    coordinator.api.clear_auth = MagicMock()
    deco_coord = MagicMock()
    deco_coord.data.decos = {"DE:CO:01:00:00:01": MagicMock()}
    deco_coord.data.master_deco = MagicMock(mac="DE:CO:01:00:00:01")
    coordinator._deco_update_coordinator = deco_coord
    coordinator._consider_home_seconds = 180

    initial_client = TpLinkDecoClient("AA:BB:CC:DD:EE:01")
    initial_client.online = True
    initial_client.deco_mac = "DE:CO:01:00:00:01"
    initial_client.last_activity = dt_util.utcnow()

    coordinator.data = {"AA:BB:CC:DD:EE:01": initial_client}
    coordinator._use_global_client_query = False
    coordinator._next_per_node_probe = 0.0
    coordinator._client_backoff_until = 0.0
    coordinator._client_backoff_seconds = 0.0
    coordinator._last_logged_500_error = None
    coordinator.hass = MagicMock()
    return coordinator


@pytest.mark.asyncio
async def test_client_500_triggers_backoff_and_preserves_client_state():
    """Test that HTTP 500 response initiates backoff and preserves client states."""
    coordinator = _client_coordinator()
    err_500 = _client_response_error(500)
    coordinator.api.async_list_clients = AsyncMock(side_effect=err_500)

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data()

    # Preserves existing client state and returns data
    assert "AA:BB:CC:DD:EE:01" in data
    assert data["AA:BB:CC:DD:EE:01"].online is True

    # Applied initial backoff
    assert coordinator._client_backoff_seconds == float(CLIENT_BACKOFF_INITIAL_SECONDS)
    assert coordinator._client_backoff_until == 1000.0 + float(
        CLIENT_BACKOFF_INITIAL_SECONDS
    )

    # Auth session was NOT cleared
    coordinator.api.clear_auth.assert_not_called()


@pytest.mark.asyncio
async def test_client_polling_skipped_during_backoff():
    """Test that client polling queries are skipped while backoff window is active."""
    coordinator = _client_coordinator()
    coordinator._client_backoff_until = 1100.0
    coordinator._client_backoff_seconds = 30.0
    coordinator.api.async_list_clients = AsyncMock()

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1050.0
    ):
        data = await coordinator._async_update_data()

    # Polling query was skipped entirely
    coordinator.api.async_list_clients.assert_not_called()
    assert "AA:BB:CC:DD:EE:01" in data
    assert data["AA:BB:CC:DD:EE:01"].online is True


@pytest.mark.asyncio
async def test_repeated_500_doubles_backoff_capped():
    """Test that repeated HTTP 500 errors double backoff duration up to cap."""
    coordinator = _client_coordinator()
    err_500 = _client_response_error(500)
    coordinator.api.async_list_clients = AsyncMock(side_effect=err_500)

    # First 500 error at t=1000
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        await coordinator._async_update_data()
    assert coordinator._client_backoff_seconds == 30.0
    assert coordinator._client_backoff_until == 1030.0

    # Second 500 error after backoff expires at t=1031
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1031.0
    ):
        await coordinator._async_update_data()
    assert coordinator._client_backoff_seconds == 60.0
    assert coordinator._client_backoff_until == 1031.0 + 60.0

    # Third 500 error after backoff expires at t=1100
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1100.0
    ):
        await coordinator._async_update_data()
    assert coordinator._client_backoff_seconds == 120.0

    # Fourth 500 error after backoff expires at t=1230
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1230.0
    ):
        await coordinator._async_update_data()
    assert coordinator._client_backoff_seconds == 240.0

    # Fifth 500 error caps at CLIENT_BACKOFF_MAX_SECONDS (300)
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1500.0
    ):
        await coordinator._async_update_data()
    assert coordinator._client_backoff_seconds == float(CLIENT_BACKOFF_MAX_SECONDS)


@pytest.mark.asyncio
async def test_recovery_resets_backoff():
    """Test that a successful client query resets backoff state."""
    coordinator = _client_coordinator()
    coordinator._client_backoff_seconds = 120.0
    coordinator._client_backoff_until = 1000.0
    coordinator._last_logged_500_error = "500 Internal Server Error"

    success_clients = [
        {
            "mac": "AA:BB:CC:DD:EE:01",
            "name": "Test Client",
            "ip": "192.168.0.50",
            "online": True,
        }
    ]
    coordinator.api.async_list_clients = AsyncMock(return_value=success_clients)

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1001.0
    ):
        data = await coordinator._async_update_data()

    # Backoff reset to 0
    assert coordinator._client_backoff_seconds == 0.0
    assert coordinator._client_backoff_until == 0.0
    assert coordinator._last_logged_500_error is None

    # Client data successfully updated
    assert "AA:BB:CC:DD:EE:01" in data
    assert data["AA:BB:CC:DD:EE:01"].online is True


@pytest.mark.asyncio
async def test_client_500_sanitized_logging(caplog):
    """Test that HTTP 500 error logs sanitize out URL and sensitive tokens."""
    coordinator = _client_coordinator()
    err_500 = _client_response_error(
        500,
        message="Internal Server Error",
        url="https://192.168.0.1/cgi-bin/luci/;stok=SECRET_STOK_99999/admin/client?form=client_list",
    )
    coordinator.api.async_list_clients = AsyncMock(side_effect=err_500)

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        await coordinator._async_update_data()

    # Verify secret token is NOT leaked in log records
    assert "SECRET_STOK_99999" not in caplog.text
    assert ";stok=" not in caplog.text
    # Verify sanitized status and message are present
    assert "HTTP 500 (Internal Server Error)" in caplog.text


@pytest.mark.asyncio
async def test_backoff_properties_count_down():
    """Test that backoff state is exposed and counts down until it expires."""
    coordinator = _client_coordinator()
    err_500 = _client_response_error(500)
    coordinator.api.async_list_clients = AsyncMock(side_effect=err_500)

    # Initial failure triggers backoff
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        await coordinator._async_update_data()
        assert coordinator.is_backed_off is True
        assert coordinator.remaining_backoff_seconds == 30

    # Subsequent update while backoff is active (t=1010)
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1010.0
    ):
        await coordinator._async_update_data()
        assert coordinator.is_backed_off is True
        assert coordinator.remaining_backoff_seconds == 20

    # Backoff expired
    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1031.0
    ):
        assert coordinator.is_backed_off is False
        assert coordinator.remaining_backoff_seconds == 0


@pytest.mark.asyncio
async def test_partial_per_node_success_preserves_failed_node_and_avoids_backoff():
    """Test that partial per-node failure preserves offline state and does not trigger backoff."""
    coordinator = _client_coordinator()
    # Configure 2 deco nodes
    coordinator._deco_update_coordinator.data.decos = {
        "DE:CO:01:00:00:01": MagicMock(),
        "DE:CO:02:00:00:02": MagicMock(),
    }
    client_node_1 = TpLinkDecoClient("AA:BB:CC:DD:EE:01")
    client_node_1.online = True
    client_node_1.deco_mac = "DE:CO:01:00:00:01"
    client_node_1.last_activity = dt_util.utcnow()
    coordinator.data = {"AA:BB:CC:DD:EE:01": client_node_1}

    async def list_clients(mac=None, timeout_error_retries=None):
        if mac == "DE:CO:01:00:00:01":
            raise _client_response_error(500)
        return [
            {
                "mac": "AA:BB:CC:DD:EE:02",
                "name": "Node 2 Client",
                "ip": "192.168.0.52",
                "online": True,
            }
        ]

    coordinator.api.async_list_clients = AsyncMock(side_effect=list_clients)

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data()

    # Node 1 client is preserved (not marked offline)
    assert "AA:BB:CC:DD:EE:01" in data
    assert data["AA:BB:CC:DD:EE:01"].online is True
    # Node 2 client is updated
    assert "AA:BB:CC:DD:EE:02" in data
    assert data["AA:BB:CC:DD:EE:02"].online is True

    # Backoff is NOT triggered because partial data was successfully obtained
    assert coordinator.is_backed_off is False
    assert coordinator._client_backoff_seconds == 0.0


def _client(mac, name="Client", ip="192.168.0.50", online=True):
    return {"mac": mac, "name": name, "ip": ip, "online": online}


@pytest.mark.asyncio
async def test_no_decos_skips_client_polling():
    coordinator = _client_coordinator()
    coordinator._deco_update_coordinator.data.decos = {}
    coordinator.api.async_list_clients = AsyncMock()
    data = coordinator.data

    assert await coordinator._async_update_data() is data
    coordinator.api.async_list_clients.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        TimeoutException(),
        TransientConnectionException(),
        _client_response_error(503),
    ],
)
async def test_all_per_node_failures_fall_back_to_global_query(error):
    """Test that per-node failures switch to the global client_list query."""
    coordinator = _client_coordinator()
    calls = []

    async def list_clients(deco_mac=None, timeout_error_retries=None):
        calls.append((deco_mac, timeout_error_retries))
        if deco_mac is not None:
            raise error
        return [_client("AA:BB:CC:DD:EE:01", ip="not-an-ip")]

    coordinator.api.async_list_clients = AsyncMock(side_effect=list_clients)

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data()

    assert calls == [("DE:CO:01:00:00:01", 0), (None, 0)]
    assert coordinator._use_global_client_query is True
    assert coordinator._next_per_node_probe == 1000.0 + float(
        GLOBAL_FALLBACK_PROBE_INTERVAL_SECONDS
    )
    client = data["AA:BB:CC:DD:EE:01"]
    # Global results are attributed to the master Deco.
    assert client.deco_mac == "DE:CO:01:00:00:01"
    assert client.ip_address is None
    assert coordinator.is_backed_off is False


@pytest.mark.asyncio
async def test_global_fallback_without_master_uses_default_deco_mac():
    coordinator = _client_coordinator()
    coordinator._use_global_client_query = True
    coordinator._next_per_node_probe = 2000.0
    coordinator._deco_update_coordinator.data.master_deco = None
    coordinator.api.async_list_clients = AsyncMock(
        return_value=[_client("AA:BB:CC:DD:EE:01")]
    )

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data()

    # Per-node probe is not due yet, so only the global query runs.
    coordinator.api.async_list_clients.assert_awaited_once_with(
        timeout_error_retries=0
    )
    assert data["AA:BB:CC:DD:EE:01"].deco_mac == "default"


@pytest.mark.asyncio
async def test_global_mode_500_triggers_backoff():
    coordinator = _client_coordinator()
    coordinator._use_global_client_query = True
    coordinator._next_per_node_probe = 2000.0
    coordinator.api.async_list_clients = AsyncMock(
        side_effect=_client_response_error(500)
    )

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        data = await coordinator._async_update_data()

    assert data["AA:BB:CC:DD:EE:01"].online is True
    assert coordinator._client_backoff_until == 1000.0 + float(
        CLIENT_BACKOFF_INITIAL_SECONDS
    )


@pytest.mark.asyncio
async def test_per_node_probe_recovers_from_global_fallback():
    coordinator = _client_coordinator()
    coordinator._use_global_client_query = True
    coordinator._next_per_node_probe = 900.0
    coordinator.api.async_list_clients = AsyncMock(
        return_value=[_client("AA:BB:CC:DD:EE:01")]
    )

    with patch(
        "custom_components.deco_presence.coordinator.monotonic", return_value=1000.0
    ):
        await coordinator._async_update_data()

    coordinator.api.async_list_clients.assert_awaited_once_with(
        "DE:CO:01:00:00:01", timeout_error_retries=0
    )
    assert coordinator._use_global_client_query is False


@pytest.mark.asyncio
@pytest.mark.parametrize("global_mode", [False, True])
async def test_client_errors_below_500_are_raised(global_mode):
    coordinator = _client_coordinator()
    coordinator._use_global_client_query = global_mode
    coordinator._next_per_node_probe = 2000.0
    err = _client_response_error(403, "Forbidden")
    coordinator.api.async_list_clients = AsyncMock(side_effect=err)

    with (
        patch(
            "custom_components.deco_presence.coordinator.monotonic",
            return_value=1000.0,
        ),
        pytest.raises(aiohttp.ClientResponseError),
    ):
        await coordinator._async_update_data()

    assert coordinator.is_backed_off is False


@pytest.mark.asyncio
async def test_global_fallback_error_below_500_is_raised():
    coordinator = _client_coordinator()

    async def list_clients(deco_mac=None, timeout_error_retries=None):
        if deco_mac is not None:
            raise TimeoutException()
        raise _client_response_error(401, "Unauthorized")

    coordinator.api.async_list_clients = AsyncMock(side_effect=list_clients)

    with pytest.raises(aiohttp.ClientResponseError):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_login_error_raises_config_entry_auth_failed():
    coordinator = _client_coordinator()
    coordinator.api.async_list_clients = AsyncMock(
        side_effect=LoginForbiddenException()
    )

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_missing_clients_stay_home_until_consider_home_expires():
    coordinator = _client_coordinator()
    now = dt_util.utcnow()
    recent = TpLinkDecoClient("AA:BB:CC:DD:EE:01")
    recent.online = True
    recent.deco_mac = "DE:CO:01:00:00:01"
    recent.last_activity = now - timedelta(seconds=179)
    stale = TpLinkDecoClient("AA:BB:CC:DD:EE:02")
    stale.online = True
    stale.deco_mac = "DE:CO:01:00:00:01"
    stale.last_activity = now - timedelta(seconds=181)
    restored = TpLinkDecoClient("AA:BB:CC:DD:EE:03")
    restored.online = True
    coordinator.data = {client.mac: client for client in (recent, stale, restored)}
    coordinator.api.async_list_clients = AsyncMock(return_value=[])

    with patch(
        "custom_components.deco_presence.coordinator.dt_util.utcnow", return_value=now
    ):
        data = await coordinator._async_update_data()

    assert data["AA:BB:CC:DD:EE:01"].online is True
    assert data["AA:BB:CC:DD:EE:02"].online is False
    # A client restored from the registry without activity is away.
    assert data["AA:BB:CC:DD:EE:03"].online is False


@pytest.mark.asyncio
async def test_new_client_sends_added_signal_after_existing_one_is_updated():
    coordinator = _client_coordinator()
    existing = coordinator.data["AA:BB:CC:DD:EE:01"]
    coordinator.api.async_list_clients = AsyncMock(
        return_value=[
            _client("AA:BB:CC:DD:EE:01", name="<Error Decoding Phone>", online=False),
            _client("AA:BB:CC:DD:EE:02"),
        ]
    )

    with patch(
        "custom_components.deco_presence.coordinator.async_dispatcher_send"
    ) as send:
        data = await coordinator._async_update_data()

    send.assert_called_once_with(coordinator.hass, SIGNAL_CLIENT_ADDED)
    assert data["AA:BB:CC:DD:EE:01"] is existing
    assert existing.name == "Phone"
    assert existing.online is False
    assert set(data) == {"AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"}


@pytest.mark.asyncio
async def test_async_close_calls_callbacks_and_survives_errors(caplog):
    coordinator = _client_coordinator()
    coordinator._on_close = []
    first = MagicMock(side_effect=RuntimeError("boom"))
    second = MagicMock()
    coordinator.on_close(first)
    coordinator.on_close(second)

    await coordinator.async_close()
    await coordinator.async_close()

    first.assert_called_once_with()
    second.assert_called_once_with()
    assert "boom" in caplog.text


def test_coordinators_initialize_default_state():
    hass = MagicMock()
    api = MagicMock()
    decos = TplinkDecoUpdateCoordinator(
        hass, api, None, timedelta(seconds=30), device_list_interval_seconds=60
    )
    clients = TplinkDecoClientUpdateCoordinator(
        hass, api, None, decos, 180, timedelta(seconds=30)
    )

    assert decos.api is api
    assert decos.device_list_interval_seconds == 60
    assert decos.data.decos == {}
    assert decos.data.master_deco is None
    assert clients.api is api
    assert clients.data == {}
    assert clients.is_backed_off is False
    assert clients.remaining_backoff_seconds == 0
