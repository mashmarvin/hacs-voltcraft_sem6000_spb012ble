from __future__ import annotations

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_MAC, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DOMAIN
from .coordinator import VoltcraftDataUpdateCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.SWITCH]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    mac_address = entry.data[CONF_MAC]
    # Bluetooth advertisement history is keyed with uppercase addresses.
    ble_device = bluetooth.async_ble_device_from_address(hass, mac_address.upper(), connectable=True)
    if not ble_device:
        raise ConfigEntryNotReady(f"Device {mac_address} not found")

    coord = VoltcraftDataUpdateCoordinator(
        hass,
        mac_address,
        ble_device.name,
        ble_device,
    )

    # Connect lazily on first refresh (and reconnect on later polls as needed).
    # Register advertisement callbacks only after a successful first refresh so a
    # ConfigEntryNotReady path does not leave a dangling BLE subscription.
    await coord.async_config_entry_first_refresh()
    await coord.async_setup()

    # Store coordinator in hass.data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coord

    # Forward to platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coord: VoltcraftDataUpdateCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coord.async_shutdown()

    return unload_ok
