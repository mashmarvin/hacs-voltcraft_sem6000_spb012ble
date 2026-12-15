"""Diagnostics for Voltcraft SEM6000 / SPB012BLE energy history."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import VoltcraftDataUpdateCoordinator
from .energy_statistics import energy_statistic_id

TO_REDACT: set[str] = set()


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator: VoltcraftDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    tracker = coordinator.energy_tracker
    data = {
        "mac": coordinator.mac,
        "energy_statistic_id": energy_statistic_id(coordinator.mac),
        "baseline": tracker.baseline.to_dict(),
        "pending_wh": dict(tracker.pending_wh),
        "pending_total_wh": tracker.pending_total_wh,
        "current_hour_estimate_wh": tracker.estimate.wh,
        "last_published_kwh": tracker.last_published_kwh,
        "total_kwh": tracker.total_kwh,
        "last_raw_history_frames": tracker.last_raw_frames,
        "last_parsed_history": tracker.last_parsed,
        "last_import_range": tracker.last_import_range,
        "latest_measure": None
        if coordinator.data is None
        else {
            "is_on": coordinator.data.is_on,
            "power_w": coordinator.data.power,
            "voltage_v": coordinator.data.voltage,
            "current_a": coordinator.data.current,
            "frequency_hz": coordinator.data.frequency,
            "consumed_energy_kwh": coordinator.data.consumed_energy,
        },
    }
    return async_redact_data(data, TO_REDACT)
