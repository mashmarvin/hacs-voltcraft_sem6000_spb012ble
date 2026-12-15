"""Import stitched plug history into Home Assistant statistics.

We use ``async_add_external_statistics`` with a stable statistic_id
``{DOMAIN}:total_energy_{mac}`` so backfilled history does not fight the entity's
own short-term recorder statistics. The Energy dashboard should use this external
statistic for correct backfill; the sensor entity still exposes TOTAL_INCREASING
state for Lovelace and as a live reading.

Imports are idempotent: re-importing the same period starts produces the same
``sum`` / ``state`` values (absolute cumulative Wh from the device timeline).
"""

from __future__ import annotations

import logging
from datetime import datetime

from homeassistant.components.recorder.statistics import (
    StatisticData,
    StatisticMetaData,
    async_add_external_statistics,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .energy_history import HistoryPeriod, cumulative_samples

_LOGGER = logging.getLogger(__name__)


def energy_statistic_id(mac: str) -> str:
    return f"{DOMAIN}:total_energy_{mac.replace(':', '').lower()}"


async def async_import_energy_periods(
    hass: HomeAssistant,
    *,
    mac: str,
    name: str,
    periods: list[HistoryPeriod],
) -> tuple[datetime | None, datetime | None, float]:
    """Import periods as external statistics. Returns (first_start, last_start, final_sum_wh)."""
    if not periods:
        return None, None, 0.0

    samples = cumulative_samples(periods)
    statistic_id = energy_statistic_id(mac)
    metadata = StatisticMetaData(
        has_mean=False,
        has_sum=True,
        name=f"{name} Total Energy",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )
    stats = [
        StatisticData(
            start=start,
            state=state_kwh,
            sum=sum_kwh,
        )
        for start, state_kwh, sum_kwh in samples
    ]
    async_add_external_statistics(hass, metadata, stats)
    _LOGGER.debug(
        "%s: imported %s statistics samples into %s (%s → %s)",
        mac,
        len(stats),
        statistic_id,
        dt_util.as_utc(samples[0][0]).isoformat(),
        dt_util.as_utc(samples[-1][0]).isoformat(),
    )
    final_wh = samples[-1][2] * 1000.0
    return samples[0][0], samples[-1][0], final_wh
