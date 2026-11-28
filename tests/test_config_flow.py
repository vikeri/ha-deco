"""Regression tests for serializable forms and device list intervals."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from homeassistant.components.device_tracker.const import CONF_SCAN_INTERVAL
from homeassistant.const import CONF_HOST
from homeassistant.const import CONF_PASSWORD
from homeassistant.const import CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.data_entry_flow import _BaseFlowManagerView
import aiohttp
import pytest
import voluptuous as vol

from custom_components.deco_presence import config_flow
from custom_components.deco_presence.const import CONF_CLIENT_POSTFIX
from custom_components.deco_presence.const import CONF_CLIENT_PREFIX
from custom_components.deco_presence.const import CONF_DEVICE_LIST_INTERVAL
from custom_components.deco_presence.const import CONF_ENABLE_NEW_CLIENT_TRACKERS
from custom_components.deco_presence.const import COORDINATOR_CLIENTS_KEY
from custom_components.deco_presence.const import COORDINATOR_DECOS_KEY
from custom_components.deco_presence.const import DOMAIN
from custom_components.deco_presence.exceptions import TimeoutException


def _data(interval=30):
    return {
        CONF_HOST: "http://192.0.2.1",
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "test-password",
        CONF_SCAN_INTERVAL: "30",
        CONF_DEVICE_LIST_INTERVAL: interval,
    }


def _flow(kind):
    entry = SimpleNamespace(entry_id="test-entry", data=_data())
    if kind == "user":
        flow = config_flow.DecoPresenceFlowHandler()
        flow.handler = DOMAIN
    else:
        flow = config_flow.DecoPresenceOptionsFlowHandler(entry)
        flow.handler = entry.entry_id
    flow.flow_id = "test-flow"
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    return flow, entry


async def _step(flow, kind, data=None):
    if kind == "user":
        return await flow.async_step_user(data)
    return await flow.async_step_init(data)


def _serialize(schema):
    # Exercise HA's actual HTTP conversion, including its version-specific serializer.
    view = _BaseFlowManagerView(MagicMock())
    result = view._prepare_result_json(
        {"type": FlowResultType.FORM, "data_schema": schema}
    )
    json.dumps(result)
    return result["data_schema"]


@pytest.mark.parametrize("interval", [0, 5, 10, 11, 30, 3600])
def test_full_schema_is_serializable(interval):
    schema = vol.Schema(config_flow._get_schema(_data(interval)))

    fields = _serialize(schema)

    field = next(item for item in fields if item["name"] == CONF_DEVICE_LIST_INTERVAL)
    assert field["default"] == interval


def test_old_disjoint_interval_schema_reproduces_serialization_error():
    legacy_serializer = pytest.importorskip(
        "voluptuous_serialize",
        reason="Only older HA versions use the legacy serializer",
    )
    schema = vol.Schema(
        {
            vol.Required(CONF_DEVICE_LIST_INTERVAL): vol.All(
                vol.Coerce(int), vol.Any(0, vol.Range(min=10))
            )
        }
    )

    with pytest.raises(ValueError, match="Unable to convert schema"):
        legacy_serializer.convert(schema)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "options"])
async def test_initial_flow_form_is_serializable(kind):
    flow, _entry = _flow(kind)

    result = await _step(flow, kind)

    assert result["type"] == "form"
    assert not result["errors"]
    _serialize(result["data_schema"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "options"])
async def test_enable_new_client_trackers_defaults_off_and_can_be_saved(kind):
    flow, _entry = _flow(kind)
    schema = (await _step(flow, kind))["data_schema"]
    assert schema(_data())[CONF_ENABLE_NEW_CLIENT_TRACKERS] is False
    submitted = schema(_data() | {CONF_ENABLE_NEW_CLIENT_TRACKERS: True})

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ):
        result = await _step(flow, kind, submitted)

    assert result["type"] == "create_entry"
    save = (
        flow.async_create_entry
        if kind == "user"
        else flow.hass.config_entries.async_update_entry
    )
    saved = save.call_args.kwargs["data"]
    assert saved[CONF_ENABLE_NEW_CLIENT_TRACKERS] is True
    assert (
        vol.Schema(config_flow._get_schema(saved))(_data())[
            CONF_ENABLE_NEW_CLIENT_TRACKERS
        ]
        is True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "options"])
@pytest.mark.parametrize("interval", range(1, 10))
async def test_short_interval_returns_field_error_without_router_access(kind, interval):
    flow, entry = _flow(kind)
    submitted = vol.Schema(config_flow._get_schema({}))(_data(interval))

    with patch.object(config_flow, "_async_test_credentials", AsyncMock()) as check:
        result = await _step(flow, kind, submitted)

    assert result["type"] == "form"
    assert result["errors"] == {
        CONF_DEVICE_LIST_INTERVAL: "invalid_device_list_interval"
    }
    check.assert_not_awaited()
    flow.async_create_entry.assert_not_called()
    flow.hass.config_entries.async_update_entry.assert_not_called()
    assert entry.data[CONF_DEVICE_LIST_INTERVAL] == 30
    fields = _serialize(result["data_schema"])
    field = next(item for item in fields if item["name"] == CONF_DEVICE_LIST_INTERVAL)
    assert field["default"] == interval


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "options"])
@pytest.mark.parametrize("interval", [0, 10, 11, 30, 60, 120, 3600, "0", "10", "33"])
async def test_valid_intervals_are_saved_without_clamping(kind, interval):
    flow, _entry = _flow(kind)
    submitted = vol.Schema(config_flow._get_schema({}))(_data(interval))

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ):
        result = await _step(flow, kind, submitted)

    assert result["type"] == "create_entry"
    if kind == "user":
        saved = flow.async_create_entry.call_args.kwargs["data"]
    else:
        saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved[CONF_DEVICE_LIST_INTERVAL] == int(interval)
    assert isinstance(saved[CONF_DEVICE_LIST_INTERVAL], int)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "options"])
async def test_correcting_invalid_interval_finishes_flow(kind):
    flow, _entry = _flow(kind)

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ) as check:
        invalid = await _step(flow, kind, _data(5))
        check.assert_not_awaited()
        valid = await _step(flow, kind, _data(10))

    assert invalid["type"] == "form"
    assert valid["type"] == "create_entry"


@pytest.mark.asyncio
async def test_reauth_keeps_name_settings():
    flow, entry = _flow("user")
    entry.data.update(
        {
            CONF_CLIENT_PREFIX: "Wi-Fi",
            CONF_CLIENT_POSTFIX: "Client",
        }
    )
    expected = entry.data | {CONF_PASSWORD: "new-password"}
    flow.reauth_entry = entry
    flow.hass.config_entries.async_reload = AsyncMock()
    flow.async_abort = MagicMock(return_value={"type": "abort"})

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ) as check:
        result = await flow.async_step_reauth_confirm(
            {CONF_USERNAME: "admin", CONF_PASSWORD: "new-password"}
        )

    assert result == {"type": "abort"}
    check.assert_awaited_once_with(flow.hass, expected)
    flow.hass.config_entries.async_update_entry.assert_called_once_with(
        entry, data=expected
    )
    flow.hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


def test_schema_rejects_negative_interval():
    schema = vol.Schema(config_flow._get_schema({}))

    with pytest.raises(vol.Invalid):
        schema(_data(-1))


@pytest.mark.parametrize(
    "data,scan_interval,device_list_interval",
    [
        ({CONF_SCAN_INTERVAL: "bad"}, "30", 30),
        ({CONF_SCAN_INTERVAL: None}, "30", 30),
        ({CONF_SCAN_INTERVAL: 45}, "30", 30),
        ({CONF_SCAN_INTERVAL: 60}, "60", 60),
        ({CONF_SCAN_INTERVAL: 60, CONF_DEVICE_LIST_INTERVAL: "bad"}, "60", 60),
        ({CONF_SCAN_INTERVAL: 60, CONF_DEVICE_LIST_INTERVAL: -5}, "60", 60),
        ({CONF_SCAN_INTERVAL: 60, CONF_DEVICE_LIST_INTERVAL: 0}, "60", 0),
    ],
)
def test_schema_defaults_fall_back_for_invalid_stored_intervals(
    data, scan_interval, device_list_interval
):
    fields = {
        item["name"]: item
        for item in _serialize(vol.Schema(config_flow._get_schema(data)))
    }

    assert fields[CONF_SCAN_INTERVAL]["default"] == scan_interval
    assert fields[CONF_DEVICE_LIST_INTERVAL]["default"] == device_list_interval


@pytest.mark.asyncio
async def test_credentials_check_shuts_down_coordinators_on_success():
    decos = MagicMock(async_shutdown=AsyncMock())
    decos.api.async_logout = AsyncMock()
    decos.api.async_close_session = AsyncMock()
    clients = MagicMock(async_shutdown=AsyncMock())
    hass = MagicMock()

    with patch.object(
        config_flow,
        "async_create_and_refresh_coordinators",
        AsyncMock(
            return_value={
                COORDINATOR_DECOS_KEY: decos,
                COORDINATOR_CLIENTS_KEY: clients,
            }
        ),
    ) as create:
        assert await config_flow._async_test_credentials(hass, _data()) == ({}, {})

    create.assert_awaited_once_with(hass, _data())
    decos.async_shutdown.assert_awaited_once_with()
    clients.async_shutdown.assert_awaited_once_with()
    # The probe session is logged out and its dedicated HTTP session closed.
    decos.api.async_logout.assert_awaited_once_with()
    decos.api.async_close_session.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,expected,detail",
    [
        (TimeoutException(), "timeout_connect", None),
        (ConfigEntryAuthFailed(), "invalid_auth", None),
        (ConfigEntryNotReady("down"), "cannot_connect", "ConfigEntryNotReady: down"),
        (
            aiohttp.InvalidURL("192.168.68.1/cgi-bin/luci/;stok=abc123/login"),
            "cannot_connect",
            "InvalidURL: 192.168.68.1/cgi-bin/luci/;stok=<redacted>/login",
        ),
        (RuntimeError("boom"), "unknown", "RuntimeError: boom"),
    ],
)
async def test_credentials_check_maps_errors(error, expected, detail):
    with patch.object(
        config_flow,
        "async_create_and_refresh_coordinators",
        AsyncMock(side_effect=error),
    ):
        errors, placeholders = await config_flow._async_test_credentials(
            MagicMock(), _data()
        )
    assert errors == {"base": expected}
    assert placeholders == ({} if detail is None else {"error": detail})


@pytest.mark.parametrize(
    "host,expected",
    [
        ("192.168.68.1", "http://192.168.68.1"),
        (" 192.168.68.1/ ", "http://192.168.68.1"),
        ("https://192.168.68.1", "https://192.168.68.1"),
        ("http://deco.lan/", "http://deco.lan"),
    ],
)
def test_host_without_scheme_defaults_to_http(host, expected):
    data = {config_flow.CONF_HOST: host}
    config_flow._normalize_host(data)
    assert data[config_flow.CONF_HOST] == expected


@pytest.mark.asyncio
async def test_user_flow_shows_unexpected_error_detail():
    flow, _entry = _flow("user")
    submitted = vol.Schema(config_flow._get_schema({}))(_data())
    with patch.object(
        config_flow,
        "_async_test_credentials",
        AsyncMock(return_value=({"base": "unknown"}, {"error": "KeyError: 'stok'"})),
    ):
        result = await flow.async_step_user(dict(submitted))
    assert result["errors"] == {"base": "unknown"}
    assert result["description_placeholders"] == {"error": "KeyError: 'stok'"}


@pytest.mark.asyncio
async def test_user_flow_shows_credential_errors_and_persists_optionals():
    flow, _entry = _flow("user")
    submitted = vol.Schema(config_flow._get_schema({}))(_data())

    with patch.object(
        config_flow,
        "_async_test_credentials",
        AsyncMock(return_value=({"base": "invalid_auth"}, {})),
    ):
        result = await flow.async_step_user(dict(submitted))

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
    flow.async_create_entry.assert_not_called()

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ):
        await flow.async_step_user(dict(submitted))

    saved = flow.async_create_entry.call_args.kwargs["data"]
    assert flow.async_create_entry.call_args.kwargs["title"] == _data()[CONF_HOST]
    assert saved[CONF_CLIENT_PREFIX] == ""
    assert saved[CONF_CLIENT_POSTFIX] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes,checked",
    [
        ({CONF_CLIENT_PREFIX: "Wi-Fi"}, False),
        ({CONF_HOST: "http://192.0.2.2"}, True),
        ({CONF_PASSWORD: "other-password"}, True),
    ],
)
async def test_options_flow_only_checks_credentials_for_connection_changes(
    changes, checked
):
    flow, entry = _flow("options")

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ) as check:
        result = await flow.async_step_init(_data() | changes)

    assert result["type"] == "create_entry"
    assert check.await_count == int(checked)
    update = flow.hass.config_entries.async_update_entry.call_args.kwargs
    assert update["entry"] is entry
    assert update["title"] == update["data"][CONF_HOST]
    assert update["options"] == {}
    expected_prefix = changes.get(CONF_CLIENT_PREFIX, "")
    assert update["data"][CONF_CLIENT_PREFIX] == expected_prefix


@pytest.mark.asyncio
async def test_options_flow_can_clear_client_prefix():
    flow, entry = _flow("options")
    entry.data[CONF_CLIENT_PREFIX] = "Wi-Fi"
    flow._original_data = dict(entry.data)

    with patch.object(
        config_flow, "_async_test_credentials", AsyncMock(return_value=({}, {}))
    ):
        await flow.async_step_init(_data())

    saved = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert saved[CONF_CLIENT_PREFIX] == ""


@pytest.mark.asyncio
async def test_options_flow_shows_credential_errors():
    flow, _entry = _flow("options")

    with patch.object(
        config_flow,
        "_async_test_credentials",
        AsyncMock(return_value=({"base": "invalid_host"}, {})),
    ):
        result = await flow.async_step_init(_data() | {CONF_HOST: "http://bad"})

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_host"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_reauth_shows_confirm_form_and_reports_errors():
    flow, entry = _flow("user")
    entry.title = entry.data[CONF_HOST]
    flow.context = {"source": "reauth", "entry_id": entry.entry_id}
    flow.hass.config_entries.async_get_entry.return_value = entry

    result = await flow.async_step_reauth({})

    flow.hass.config_entries.async_get_entry.assert_called_once_with(entry.entry_id)
    assert flow.reauth_entry is entry
    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert vol.Schema(result["data_schema"].schema)({}) == {
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "test-password",
    }

    with patch.object(
        config_flow,
        "_async_test_credentials",
        AsyncMock(return_value=({"base": "invalid_auth"}, {})),
    ):
        result = await flow.async_step_reauth_confirm(
            {CONF_USERNAME: "admin", CONF_PASSWORD: "wrong"}
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "invalid_auth"}
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_options_flow_handler_is_registered():
    entry = SimpleNamespace(data=_data())

    handler = config_flow.DecoPresenceFlowHandler.async_get_options_flow(entry)

    assert isinstance(handler, config_flow.DecoPresenceOptionsFlowHandler)
    assert handler._original_data == _data()
