"""Import stitched plug history into Home Assistant statistics.

We use ``async_add_external_statistics`` with a stable statistic_id
``{DOMAIN}:total_energy_{mac}`` so backfilled history does not fight the entity's
own short-term recorder statistics. The Energy dashboard should use this external
statistic for correct backfill; the sensor entity still exposes TOTAL_INCREASING
state for Lovelace and as a live reading.

Imports are idempotent: re-importing the same period starts produces the same
``sum`` / ``state`` values (absolute cumulative Wh from the device timeline).

Note: ``StatisticData`` / ``StatisticMetaData`` are TypedDicts (plain dicts).
Never use attribute access (``.start``); always use ``["start"]``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.components.recorder.statistics import (
    StatisticData,
    StatisticMetaData,
    async_add_external_statistics,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .energy_history import HistoryPeriod

_LOGGER = logging.getLogger(__name__)


def energy_statistic_id(mac: str) -> str:
    return f"{DOMAIN}:total_energy_{mac.replace(':', '').lower()}"


def energy_statistic_name(mac: str, device_name: str | None) -> str:
    """Human-readable label for the Energy dashboard source picker.

    External statistics cannot be attached to a device registry entry, so the
    ``name`` must uniquely identify the plug (BLE name alone is often identical).
    """
    label = (device_name or "Voltcraft").strip() or "Voltcraft"
    return f"{label} ({mac.upper()}) on-device history"


def _energy_metadata(statistic_id: str, name: str) -> StatisticMetaData:
    """Build StatisticMetaData compatible with older and newer HA recorder APIs."""
    metadata: dict[str, Any] = {
        "has_mean": False,
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": statistic_id,
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }
    # HA 2024.12+ / 2025.x prefer these; safe to omit on older cores.
    try:
        from homeassistant.components.recorder.models import StatisticMeanType

        metadata["mean_type"] = StatisticMeanType.NONE
        metadata["unit_class"] = "energy"
    except ImportError:  # pragma: no cover - older Home Assistant
        pass
    return metadata  # type: ignore[return-value]


async def async_import_energy_periods(
    hass: HomeAssistant,
    *,
    mac: str,
    name: str,
    periods: list[HistoryPeriod],
) -> tuple[datetime | None, datetime | None, float]:
    """Import periods as external statistics. Returns (first_start, last_start, final_sum_wh)."""
    return await async_import_energy_periods_with_base(
        hass, mac=mac, name=name, periods=periods, base_wh=0.0
    )


async def async_import_energy_periods_with_base(
    hass: HomeAssistant,
    *,
    mac: str,
    name: str,
    periods: list[HistoryPeriod],
    base_wh: float,
) -> tuple[datetime | None, datetime | None, float]:
    """Import periods with an absolute cumulative sum starting at ``base_wh``.

    Returns ``(first_start, last_start, final_sum_wh)``.
    """
    if not periods:
        return None, None, base_wh

    running = base_wh
    stats: list[StatisticData] = []
    for period in periods:
        running += period.wh
        kwh = running / 1000.0
        stats.append(
            StatisticData(
                start=dt_util.as_utc(period.start),
                state=kwh,
                sum=kwh,
            )
        )

    statistic_id = energy_statistic_id(mac)
    display_name = energy_statistic_name(mac, name)
    async_add_external_statistics(hass, _energy_metadata(statistic_id, display_name), stats)

    first = stats[0]["start"]
    last = stats[-1]["start"]
    _LOGGER.info(
        "%s: imported %s statistics samples into %s (%r) (%.3f → %.3f kWh, %s → %s)",
        mac,
        len(stats),
        statistic_id,
        display_name,
        base_wh / 1000.0,
        running / 1000.0,
        dt_util.as_utc(first).isoformat(),
        dt_util.as_utc(last).isoformat(),
    )
    return first, last, running
