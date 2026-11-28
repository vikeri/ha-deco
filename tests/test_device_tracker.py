"""Tests for Deco client presence trackers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

from homeassistant.components.device_tracker.const import ATTR_IP
from homeassistant.components.device_tracker.const import ATTR_MAC
from homeassistant.components.device_tracker.const import SourceType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import pytest

from custom_components.deco_presence import device_tracker
from custom_components.deco_presence.const import ATTR_CONNECTION_TYPE
from custom_components.deco_presence.const import ATTR_DECO_DEVICE
from custom_components.deco_presence.const import ATTR_DECO_MAC
from custom_components.deco_presence.const import ATTR_INTERFACE
from custom_components.deco_presence.const import ATTR_UI_DEVICE_NAME
from custom_components.deco_presence.const import CONF_CLIENT_POSTFIX
from custom_components.deco_presence.const import CONF_CLIENT_PREFIX
from custom_components.deco_presence.const import CONF_ENABLE_NEW_CLIENT_TRACKERS
from custom_components.deco_presence.const import CONF_LINK_CLIENT_DEVICES
from custom_components.deco_presence.const import COORDINATOR_CLIENTS_KEY
from custom_components.deco_presence.const import COORDINATOR_DECOS_KEY
from custom_components.deco_presence.const import DOMAIN
from custom_components.deco_presence.const import SIGNAL_CLIENT_ADDED
from custom_components.deco_presence.coordinator import TpLinkDeco
from custom_components.deco_presence.coordinator import TpLinkDecoClient
from custom_components.deco_presence.coordinator import TpLinkDecoData

CLIENT_MAC = "AA:BB:CC:DD:EE:01"
DECO_MAC = "02:00:00:00:00:01"


def _decos():
    deco = TpLinkDeco(DECO_MAC)
    deco.update({"custom_nickname": "Lounge", "role": "master"})
    return MagicMock(data=TpLinkDecoData(deco, {deco.mac: deco}))


def _online_client():
    client = TpLinkDecoClient(CLIENT_MAC)
    client.update(
        {
            "name": "Phone",
            "ip": "192.168.0.50",
            "online": True,
            "connection_type": "band5",
            "interface": "main",
        },
        DECO_MAC,
        None,
    )
    return client


def _tracker(client, *, prefix="", postfix="", link=True, enabled=False):
    return device_tracker.DecoClientDeviceTracker(
        _decos(),
        MagicMock(),
        client,
        prefix,
        postfix,
        link,
        enabled_by_default=enabled,
    )


@pytest.mark.parametrize(
    "prefix,postfix,expected",
    [
        ("", "", "Phone"),
        ("Wi-Fi", "", "Wi-Fi Phone"),
        ("", "Client", "Phone Client"),
        ("Wi-Fi", "Client", "Wi-Fi Phone Client"),
    ],
)
def test_client_tracker_name_uses_prefix_and_postfix(prefix, postfix, expected):
    tracker = _tracker(_online_client(), prefix=prefix, postfix=postfix)

    assert tracker.hostname == expected
    assert tracker.extra_state_attributes[ATTR_UI_DEVICE_NAME] == expected


def test_client_tracker_reports_connection_details():
    tracker = _tracker(_online_client())

    assert tracker.unique_id == CLIENT_MAC
    assert tracker.mac_address == CLIENT_MAC
    assert tracker.ip_address == "192.168.0.50"
    assert tracker.source_type == SourceType.ROUTER
    assert tracker.is_connected is True
    assert tracker.icon == "mdi:lan-connect"
    assert tracker.extra_state_attributes == {
        ATTR_CONNECTION_TYPE: "band5",
        ATTR_INTERFACE: "main",
        ATTR_DECO_DEVICE: "Lounge",
        ATTR_DECO_MAC: DECO_MAC,
        ATTR_UI_DEVICE_NAME: "Phone",
    }


def test_unlinked_client_tracker_exposes_mac_as_attribute():
    tracker = _tracker(_online_client(), link=False)

    # Without a MAC, Home Assistant does not link the tracker to a device.
    assert tracker.mac_address is None
    assert tracker.unique_id == CLIENT_MAC
    assert tracker.extra_state_attributes[ATTR_MAC] == CLIENT_MAC


def test_restored_client_tracker_without_details_is_away():
    client = TpLinkDecoClient(CLIENT_MAC)
    tracker = _tracker(client)

    assert tracker.is_connected is False
    assert tracker.icon == "mdi:lan-disconnect"
    assert tracker.hostname is None
    assert tracker.extra_state_attributes == {
        ATTR_CONNECTION_TYPE: None,
        ATTR_INTERFACE: None,
        ATTR_DECO_DEVICE: None,
        ATTR_DECO_MAC: None,
        ATTR_UI_DEVICE_NAME: None,
    }


def test_coordinator_update_writes_state_only_when_client_has_details():
    client = TpLinkDecoClient(CLIENT_MAC)
    tracker = _tracker(client)
    tracker.async_write_ha_state = MagicMock()

    tracker._handle_coordinator_update()
    tracker.async_write_ha_state.assert_not_called()

    client.update({"name": "Laptop", "ip": "192.168.0.51"}, DECO_MAC, None)
    tracker._handle_coordinator_update()

    tracker.async_write_ha_state.assert_called_once_with()
    assert tracker.hostname == "Laptop"
    assert tracker.ip_address == "192.168.0.51"
    assert tracker.extra_state_attributes[ATTR_DECO_DEVICE] == "Lounge"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_last_state", [False, True])
@pytest.mark.parametrize(
    "live_connection_type,expected_connection_type",
    [(None, "band2_4"), ("wired", "wired")],
)
async def test_restore_fills_only_missing_attributes(
    monkeypatch, has_last_state, live_connection_type, expected_connection_type
):
    monkeypatch.setattr(CoordinatorEntity, "async_added_to_hass", AsyncMock())
    client = TpLinkDecoClient(CLIENT_MAC)
    client.connection_type = live_connection_type
    tracker = _tracker(client)
    last_state = SimpleNamespace(
        attributes={
            ATTR_CONNECTION_TYPE: "band2_4",
            ATTR_DECO_MAC: DECO_MAC,
            ATTR_INTERFACE: "guest",
            ATTR_IP: "192.168.0.60",
        }
    )
    tracker.async_get_last_state = AsyncMock(
        return_value=last_state if has_last_state else None
    )
    tracker.async_write_ha_state = MagicMock()

    await tracker.async_added_to_hass()

    if not has_last_state:
        tracker.async_write_ha_state.assert_not_called()
        assert tracker.ip_address is None
        return
    tracker.async_write_ha_state.assert_called_once_with()
    attributes = tracker.extra_state_attributes
    # Live client data wins over the restored state.
    assert attributes[ATTR_CONNECTION_TYPE] == expected_connection_type
    assert attributes[ATTR_INTERFACE] == "guest"
    assert attributes[ATTR_DECO_MAC] == DECO_MAC
    assert attributes[ATTR_DECO_DEVICE] == "Lounge"
    assert tracker.ip_address == "192.168.0.60"


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, False, True])
@pytest.mark.parametrize("known_device", [False, True])
async def test_tracker_default_applies_to_initial_and_later_discovery(
    setting, known_device
):
    """Enabled on opt-in, or when HA already has a device with that MAC."""
    registry = MagicMock()
    registry.async_get_device.return_value = (
        SimpleNamespace(config_entries={"another-integration"}) if known_device else None
    )
    expected = setting is True or known_device
    first = TpLinkDecoClient("AA:BB:CC:DD:EE:01")
    second = TpLinkDecoClient("AA:BB:CC:DD:EE:02")
    clients = MagicMock()
    clients.data = {first.mac: first}
    decos = MagicMock()
    entry_data = {
        CONF_CLIENT_PREFIX: "",
        CONF_CLIENT_POSTFIX: "",
    }
    if setting is not None:
        entry_data[CONF_ENABLE_NEW_CLIENT_TRACKERS] = setting
    entry = SimpleNamespace(entry_id="deco-entry", data=entry_data)
    hass = SimpleNamespace(
        data={
            DOMAIN: {
                entry.entry_id: {
                    COORDINATOR_CLIENTS_KEY: clients,
                    COORDINATOR_DECOS_KEY: decos,
                }
            }
        }
    )
    add_entities = MagicMock()

    with patch.object(device_tracker, "async_dispatcher_connect") as connect:
        await device_tracker.async_setup_entry(hass, entry, add_entities)

    (initial,) = add_entities.call_args.args[0]
    initial.hass = MagicMock()
    with patch.object(device_tracker.dr, "async_get", return_value=registry):
        assert initial.entity_registry_enabled_default is expected
    (on_update,) = clients.async_add_listener.call_args.args
    connect.assert_called_once_with(hass, SIGNAL_CLIENT_ADDED, on_update)
    # Both subscriptions are released when the clients coordinator closes.
    assert [call.args[0] for call in clients.on_close.call_args_list] == [
        clients.async_add_listener.return_value,
        connect.return_value,
    ]

    # Known clients are not added again.
    on_update()
    assert add_entities.call_count == 1

    clients.data[second.mac] = second
    on_update()

    assert add_entities.call_count == 2
    (discovered,) = add_entities.call_args.args[0]
    assert discovered.unique_id == second.mac
    discovered.hass = MagicMock()
    with patch.object(device_tracker.dr, "async_get", return_value=registry):
        assert discovered.entity_registry_enabled_default is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, False, True])
async def test_setup_passes_naming_and_link_settings_to_trackers(setting):
    client = _online_client()
    clients = MagicMock(data={client.mac: client})
    entry_data = {CONF_CLIENT_PREFIX: "Wi-Fi", CONF_CLIENT_POSTFIX: "Client"}
    if setting is not None:
        entry_data[CONF_LINK_CLIENT_DEVICES] = setting
    entry = SimpleNamespace(entry_id="deco-entry", data=entry_data)
    hass = SimpleNamespace(
        data={
            DOMAIN: {
                entry.entry_id: {
                    COORDINATOR_CLIENTS_KEY: clients,
                    COORDINATOR_DECOS_KEY: _decos(),
                }
            }
        }
    )
    add_entities = MagicMock()

    with patch.object(device_tracker, "async_dispatcher_connect"):
        await device_tracker.async_setup_entry(hass, entry, add_entities)

    (tracker,) = add_entities.call_args.args[0]
    assert tracker.hostname == "Wi-Fi Phone Client"
    # Linking to Home Assistant devices is on by default.
    expected_mac = None if setting is False else CLIENT_MAC
    assert tracker.mac_address == expected_mac
    assert tracker.extra_state_attributes[ATTR_DECO_DEVICE] == "Lounge"


def test_linked_tracker_describes_its_device_by_mac():
    """HA 2027.11 drops the fallback; trackers must provide MAC device info."""
    from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC

    client = _online_client()
    info = _tracker(client, prefix="Deco").device_info
    assert info["connections"] == {(CONNECTION_NETWORK_MAC, client.mac)}
    assert info["name"] == f"Deco {client.name}"


def test_unlinked_tracker_has_no_device_info():
    assert _tracker(_online_client(), link=False).device_info is None


def test_linked_tracker_without_name_omits_device_name():
    client = _online_client()
    client.name = None
    assert "name" not in _tracker(client).device_info


def test_unlinked_or_unattached_tracker_is_disabled_without_opt_in():
    tracker = _tracker(_online_client(), link=False)
    assert tracker.entity_registry_enabled_default is False
    linked = _tracker(_online_client())
    linked.hass = None
    assert linked.entity_registry_enabled_default is False


def test_tracker_is_disabled_when_only_its_own_device_exists():
    tracker = _tracker(_online_client())
    tracker.hass = MagicMock()
    tracker.platform = SimpleNamespace(config_entry=SimpleNamespace(entry_id="ours"))
    registry = MagicMock()
    registry.async_get_device.return_value = SimpleNamespace(config_entries={"ours"})
    with patch.object(device_tracker.dr, "async_get", return_value=registry):
        assert tracker.entity_registry_enabled_default is False
