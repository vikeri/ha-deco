"""Presence trackers for clients connected to a TP-Link Deco mesh."""

import logging
from typing import Any

from homeassistant.components.device_tracker import ScannerEntity
from homeassistant.components.device_tracker.const import ATTR_IP
from homeassistant.components.device_tracker.const import ATTR_MAC
from homeassistant.components.device_tracker.const import SourceType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ATTR_CONNECTION_TYPE
from .const import ATTR_DECO_DEVICE
from .const import ATTR_DECO_MAC
from .const import ATTR_INTERFACE
from .const import ATTR_UI_DEVICE_NAME
from .const import CONF_CLIENT_POSTFIX
from .const import CONF_CLIENT_PREFIX
from .const import CONF_ENABLE_NEW_CLIENT_TRACKERS
from .const import CONF_LINK_CLIENT_DEVICES
from .const import COORDINATOR_CLIENTS_KEY
from .const import COORDINATOR_DECOS_KEY
from .const import DEFAULT_ENABLE_NEW_CLIENT_TRACKERS
from .const import DEFAULT_LINK_CLIENT_DEVICES
from .const import DOMAIN
from .const import SIGNAL_CLIENT_ADDED
from .coordinator import TpLinkDecoClient
from .coordinator import TplinkDecoClientUpdateCoordinator
from .coordinator import TplinkDecoUpdateCoordinator

_LOGGER: logging.Logger = logging.getLogger(__name__)


def _generate_name(name: str, prefix: str, postfix: str):
    parts = [name]
    if prefix:
        parts.insert(0, prefix)
    if postfix:
        parts.append(postfix)
    return " ".join(parts)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities
):
    """Set up the device tracker platform."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator_decos = data[COORDINATOR_DECOS_KEY]
    coordinator_clients = data[COORDINATOR_CLIENTS_KEY]
    client_prefix = entry.data.get(CONF_CLIENT_PREFIX, "")
    client_postfix = entry.data.get(CONF_CLIENT_POSTFIX, "")
    link_client_devices = entry.data.get(
        CONF_LINK_CLIENT_DEVICES, DEFAULT_LINK_CLIENT_DEVICES
    )
    enable_new_client_trackers = entry.data.get(
        CONF_ENABLE_NEW_CLIENT_TRACKERS, DEFAULT_ENABLE_NEW_CLIENT_TRACKERS
    )
    tracked_clients = set()

    @callback
    def add_untracked_clients():
        """Add new tracker entities for clients."""
        new_entities = []

        for mac, client in coordinator_clients.data.items():
            if mac in tracked_clients:
                continue

            _LOGGER.debug("add_untracked_clients: Adding client mac=%s", client.mac)
            new_entities.append(
                DecoClientDeviceTracker(
                    coordinator_decos,
                    coordinator_clients,
                    client,
                    client_prefix,
                    client_postfix,
                    link_client_devices,
                    enabled_by_default=enable_new_client_trackers,
                )
            )
            tracked_clients.add(mac)

        if new_entities:
            async_add_entities(new_entities)

    add_untracked_clients()
    coordinator_clients.on_close(
        coordinator_clients.async_add_listener(add_untracked_clients)
    )
    coordinator_clients.on_close(
        async_dispatcher_connect(hass, SIGNAL_CLIENT_ADDED, add_untracked_clients)
    )


class DecoClientDeviceTracker(CoordinatorEntity, RestoreEntity, ScannerEntity):
    """Home/away tracker for one client on the Deco network."""

    def __init__(
        self,
        coordinator_decos: TplinkDecoUpdateCoordinator,
        coordinator_clients: TplinkDecoClientUpdateCoordinator,
        client: TpLinkDecoClient,
        client_prefix: str,
        client_postfix: str,
        link_client_devices: bool,
        *,
        enabled_by_default: bool,
    ) -> None:
        """Initialize the tracker."""
        self._attr_connection_type = None
        self._attr_deco_mac = None
        self._enable_new_client_tracker = enabled_by_default
        self._attr_interface = None
        self._attr_ip_address = None
        self._attr_name = None
        self._client = client
        self._client_postfix = client_postfix
        self._client_prefix = client_prefix
        self._coordinator_decos = coordinator_decos
        self._link_client_devices = link_client_devices
        self._mac_address = client.mac
        self._update_from_client()
        super().__init__(coordinator_clients)

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Enable new trackers on opt-in, or when HA already knows the MAC.

        Spelled out rather than inherited: Home Assistant's own rule changed
        between versions (older versions enable any tracker with device info).
        """
        if self._enable_new_client_tracker:
            return True
        if not self._link_client_devices or self.hass is None:
            return False
        device = dr.async_get(self.hass).async_get_device(
            connections={(CONNECTION_NETWORK_MAC, self._mac_address)}
        )
        # Home Assistant creates our own device (from device_info) before it
        # asks this, so only a device another integration knows counts.
        own_entry = getattr(getattr(self.platform, "config_entry", None), "entry_id", None)
        return device is not None and bool(device.config_entries - {own_entry})

    async def async_added_to_hass(self):
        """Run when entity about to be added."""
        await super().async_added_to_hass()

        # Restore old state
        old_state = await self.async_get_last_state()
        if old_state is not None:
            if self._attr_connection_type is None:
                self._attr_connection_type = old_state.attributes.get(
                    ATTR_CONNECTION_TYPE
                )
            if self._attr_deco_mac is None:
                self._attr_deco_mac = old_state.attributes.get(ATTR_DECO_MAC)
            if self._attr_interface is None:
                self._attr_interface = old_state.attributes.get(ATTR_INTERFACE)
            if self._attr_ip_address is None:
                self._attr_ip_address = old_state.attributes.get(ATTR_IP)
            self.async_write_ha_state()

    @property
    def mac_address(self) -> str | None:
        """Return the MAC when Home Assistant should link this client."""
        return self._mac_address if self._link_client_devices else None

    @property
    def device_info(self) -> DeviceInfo | None:
        """Describe the tracked client by MAC, as Home Assistant 2027.11 requires.

        Without MAC linking the tracker has no device, so no device info.
        """
        if not self._link_client_devices:
            return None
        info = DeviceInfo(connections={(CONNECTION_NETWORK_MAC, self._mac_address)})
        if self._attr_name:
            info["name"] = self._attr_name
        return info

    @property
    def unique_id(self) -> str:
        """Return the stable client MAC as unique ID."""
        return self._mac_address

    @property
    def ip_address(self) -> str:
        """Return the primary ip address of the device."""
        return self._attr_ip_address

    @property
    def hostname(self) -> str | None:
        """Return the hostname of the device.

        Home Assistant names the device it creates for a tracked MAC after the
        hostname, falling back to the MAC address.
        """
        return self._attr_name

    @property
    def source_type(self) -> str:
        """Return the source type."""
        return SourceType.ROUTER

    @property
    def icon(self) -> str:
        """Return device icon."""
        return "mdi:lan-connect" if self.is_connected else "mdi:lan-disconnect"

    @property
    def is_connected(self) -> bool:
        """Return true if the device is connected to the router."""
        return self._client.online

    @property
    def extra_state_attributes(self) -> dict[str:Any]:
        """Return extra state attributes."""
        deco = self._coordinator_decos.data.decos.get(self._attr_deco_mac)
        attributes = {
            ATTR_CONNECTION_TYPE: self._attr_connection_type,
            ATTR_INTERFACE: self._attr_interface,
            ATTR_DECO_DEVICE: None if deco is None else deco.name,
            ATTR_DECO_MAC: self._attr_deco_mac,
            ATTR_UI_DEVICE_NAME: self._attr_name,
        }
        if not self._link_client_devices:
            attributes[ATTR_MAC] = self._mac_address
        return attributes

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        if self._update_from_client():
            self.async_write_ha_state()

    def _update_from_client(self) -> bool:
        """Update data from client."""
        changed = False
        if self._client.connection_type is not None:
            self._attr_connection_type = self._client.connection_type
            changed = True
        if self._client.deco_mac is not None:
            self._attr_deco_mac = self._client.deco_mac
            changed = True
        if self._client.interface is not None:
            self._attr_interface = self._client.interface
            changed = True
        if self._client.ip_address is not None:
            self._attr_ip_address = self._client.ip_address
            changed = True
        if self._client.name is not None:
            self._attr_name = _generate_name(
                self._client.name, self._client_prefix, self._client_postfix
            )
            changed = True
        return changed
