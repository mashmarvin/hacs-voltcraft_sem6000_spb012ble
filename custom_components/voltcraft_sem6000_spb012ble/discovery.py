"""Helpers for identifying Voltcraft SEM6000 / SPB012BLE advertisements."""

from __future__ import annotations

import re

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak

from .const import SERVICE_UUID

# Default advertised names. Some SE units misspell it as "Volcraft".
_DEFAULT_NAME_RE = re.compile(r"^Voltc?raft", re.IGNORECASE)

# Advertisements use Bluetooth company ID 0 with the MAC bytes reversed.
_MANUFACTURER_ID = 0


def is_supported_device(discovery_info: BluetoothServiceInfoBleak) -> bool:
    """Return True if the advertisement looks like a Voltcraft SEM6000 / SPB012BLE.

    The FFF0 service UUID alone is too common among cheap BLE gadgets. Real plugs
    advertise a Voltcraft/Volcraft local name and/or manufacturer data company ID 0
    whose first 6 bytes are the BLE address reversed.
    """
    if SERVICE_UUID not in discovery_info.service_uuids:
        return False

    if not discovery_info.connectable:
        return False

    if discovery_info.name and _DEFAULT_NAME_RE.match(discovery_info.name):
        return True

    manufacturer_data = discovery_info.manufacturer_data.get(_MANUFACTURER_ID)
    if manufacturer_data is None or len(manufacturer_data) < 6:
        return False

    try:
        address_bytes = bytes.fromhex(discovery_info.address.replace(":", ""))
    except ValueError:
        return False

    return manufacturer_data[:6] == address_bytes[::-1]
