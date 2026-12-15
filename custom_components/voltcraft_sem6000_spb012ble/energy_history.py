"""Stitch plug history buffers, persist baseline, and estimate the incomplete hour.

Approximation (documented for the Energy dashboard):
- Daily and monthly slots cannot be split into hours. Each is imported as a single
  statistic sample at the period start (midnight for days, month start for months).
- The newest slot of each buffer is treated as potentially incomplete and is excluded
  from imports. Live entity state may add a MEASURE-based estimate for the current hour
  only; that estimate is never written into statistics.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

try:
    from homeassistant.helpers.storage import Store
    from homeassistant.util import dt as dt_util
except ImportError:  # pragma: no cover - unit tests without Home Assistant installed
    Store = object  # type: ignore[misc, assignment]

    class dt_util:  # type: ignore[no-redef]
        @staticmethod
        def now() -> datetime:
            return datetime.now().astimezone()

        @staticmethod
        def as_local(value: datetime) -> datetime:
            return value.astimezone()

        @staticmethod
        def as_utc(value: datetime) -> datetime:
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        @staticmethod
        def parse_datetime(value: str) -> datetime | None:
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return None


from .protocol import (
    HISTORY_DAY_SLOT_COUNT,
    HISTORY_HOUR_SLOT_COUNT,
    HISTORY_MONTH_SLOT_COUNT,
    HistoryKind,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = "voltcraft_sem6000_spb012ble_energy"

PeriodKind = Literal["hour", "day", "month"]


@dataclass(frozen=True)
class HistoryPeriod:
    """One consumption period in Wh with an aligned start timestamp (local→UTC aware)."""

    start: datetime
    wh: int
    kind: PeriodKind


@dataclass
class EnergyBaseline:
    """Persisted energy bookkeeping for one plug."""

    cumulative_wh: float = 0.0
    last_imported_start: str | None = None  # ISO datetime of last imported period start
    last_hour_poll: str | None = None
    last_day_poll: str | None = None
    last_month_poll: str | None = None
    clock_skew_warned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "cumulative_wh": self.cumulative_wh,
            "last_imported_start": self.last_imported_start,
            "last_hour_poll": self.last_hour_poll,
            "last_day_poll": self.last_day_poll,
            "last_month_poll": self.last_month_poll,
            "clock_skew_warned": self.clock_skew_warned,
        }

    @staticmethod
    def from_dict(data: dict[str, Any] | None) -> EnergyBaseline:
        if not data:
            return EnergyBaseline()
        return EnergyBaseline(
            cumulative_wh=float(data.get("cumulative_wh") or 0.0),
            last_imported_start=data.get("last_imported_start"),
            last_hour_poll=data.get("last_hour_poll"),
            last_day_poll=data.get("last_day_poll"),
            last_month_poll=data.get("last_month_poll"),
            clock_skew_warned=bool(data.get("clock_skew_warned") or False),
        )


@dataclass
class CurrentHourEstimate:
    """Integrate MEASURE power for the incomplete current hour (entity state only)."""

    hour_start: datetime | None = None
    watt_seconds: float = 0.0
    last_power_w: float | None = None
    last_sample_at: datetime | None = None

    @property
    def wh(self) -> float:
        return self.watt_seconds / 3600.0

    def reset_for_hour(self, hour_start: datetime) -> None:
        self.hour_start = hour_start
        self.watt_seconds = 0.0
        self.last_power_w = None
        self.last_sample_at = None

    def add_sample(self, power_w: float, when: datetime) -> None:
        hour_start = when.replace(minute=0, second=0, microsecond=0)
        if self.hour_start is None or hour_start != self.hour_start:
            self.reset_for_hour(hour_start)

        if self.last_sample_at is not None and self.last_power_w is not None:
            delta = (when - self.last_sample_at).total_seconds()
            if 0 < delta < 3600:
                # Trapezoid with previous power sample.
                self.watt_seconds += self.last_power_w * delta

        self.last_power_w = power_w
        self.last_sample_at = when


@dataclass
class EnergyTracker:
    """In-memory + Store-backed tracker for one plug."""

    baseline: EnergyBaseline = field(default_factory=EnergyBaseline)
    estimate: CurrentHourEstimate = field(default_factory=CurrentHourEstimate)
    last_raw_frames: dict[str, str] = field(default_factory=dict)
    last_parsed: dict[str, list[int]] = field(default_factory=dict)
    last_import_range: dict[str, str | None] = field(default_factory=lambda: {"from": None, "to": None, "periods": 0})

    @property
    def total_kwh(self) -> float:
        return (self.baseline.cumulative_wh + self.estimate.wh) / 1000.0

    def apply_non_decreasing(self, candidate_wh: float) -> float:
        if candidate_wh + 1e-6 < self.baseline.cumulative_wh:
            _LOGGER.warning(
                "History total %.3f Wh is below stored baseline %.3f Wh; keeping baseline",
                candidate_wh,
                self.baseline.cumulative_wh,
            )
            return self.baseline.cumulative_wh
        return candidate_wh


def energy_store(hass: Any, mac: str) -> Store:
    safe = mac.replace(":", "").lower()
    return Store(hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}_{safe}")


def align_hour(when: datetime) -> datetime:
    local = dt_util.as_local(when)
    return local.replace(minute=0, second=0, microsecond=0)


def align_day(when: datetime) -> datetime:
    local = dt_util.as_local(when)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def align_month(when: datetime) -> datetime:
    local = dt_util.as_local(when)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def periods_from_history(
    kind: HistoryKind,
    values_wh: tuple[int, ...],
    *,
    now: datetime | None = None,
    drop_newest: bool = True,
) -> list[HistoryPeriod]:
    """Map raw history slots to timestamped periods (oldest-first).

    When ``drop_newest`` is True (default), the newest slot is excluded because it may be
    the incomplete current hour/day/month (Heckie labels include "current"; moormaster
    claims day/month omit today/current month — unverified).
    """
    now = dt_util.as_local(now or dt_util.now())
    values = list(values_wh)
    if drop_newest and values:
        values = values[:-1]

    periods: list[HistoryPeriod] = []
    if kind is HistoryKind.HOUR:
        # values[0] is oldest among remaining = now_hour - len(values)
        end = align_hour(now)
        start = end - timedelta(hours=len(values))
        for index, wh in enumerate(values):
            periods.append(HistoryPeriod(start + timedelta(hours=index), wh, "hour"))
        return periods

    if kind is HistoryKind.DAY:
        end = align_day(now)
        start = end - timedelta(days=len(values))
        for index, wh in enumerate(values):
            periods.append(HistoryPeriod(start + timedelta(days=index), wh, "day"))
        return periods

    # MONTH — after dropping newest, values[0] is oldest remaining month.
    cursor = align_month(now)
    for _ in range(len(values)):
        cursor = _add_months(cursor, -1)
    for index, wh in enumerate(values):
        periods.append(HistoryPeriod(_add_months(cursor, index), wh, "month"))
    return periods


def _add_months(start: datetime, months: int) -> datetime:
    idx = start.year * 12 + (start.month - 1) + months
    year, month0 = divmod(idx, 12)
    return start.replace(year=year, month=month0 + 1, day=1, hour=0, minute=0, second=0, microsecond=0)


def stitch_history(
    hourly: tuple[int, ...] | None,
    daily: tuple[int, ...] | None,
    monthly: tuple[int, ...] | None,
    *,
    now: datetime | None = None,
) -> list[HistoryPeriod]:
    """Merge the three resolutions without double-counting.

    Coverage:
    - last ~23 h from hourly (newest incomplete slot dropped)
    - older days up to ~29 days from daily
    - older months from monthly
    """
    now = dt_util.as_local(now or dt_util.now())
    hourly_periods = periods_from_history(HistoryKind.HOUR, hourly or (), now=now) if hourly else []
    daily_periods = periods_from_history(HistoryKind.DAY, daily or (), now=now) if daily else []
    monthly_periods = periods_from_history(HistoryKind.MONTH, monthly or (), now=now) if monthly else []

    hour_start = hourly_periods[0].start if hourly_periods else None
    # Daily periods that start before the hourly window.
    if hour_start is not None:
        daily_periods = [p for p in daily_periods if p.start + timedelta(days=1) <= hour_start]
        day_window_start = daily_periods[0].start if daily_periods else hour_start
    else:
        day_window_start = daily_periods[0].start if daily_periods else None

    if day_window_start is not None:
        monthly_periods = [p for p in monthly_periods if _add_months(p.start, 1) <= day_window_start]

    merged = monthly_periods + daily_periods + hourly_periods
    merged.sort(key=lambda p: p.start)
    return merged


def cumulative_samples(periods: list[HistoryPeriod]) -> list[tuple[datetime, float, float]]:
    """Build (start, state_kwh, sum_kwh) samples with a continuous cumulative sum."""
    samples: list[tuple[datetime, float, float]] = []
    total_wh = 0.0
    for period in periods:
        total_wh += period.wh
        kwh = total_wh / 1000.0
        samples.append((dt_util.as_utc(period.start), kwh, kwh))
    return samples


def filter_new_periods(
    periods: list[HistoryPeriod],
    last_imported_start: str | None,
) -> list[HistoryPeriod]:
    if not last_imported_start:
        return periods
    last = dt_util.parse_datetime(last_imported_start)
    if last is None:
        return periods
    last = dt_util.as_utc(last)
    return [p for p in periods if dt_util.as_utc(p.start) > last]


def expected_slot_count(kind: HistoryKind) -> int:
    if kind is HistoryKind.HOUR:
        return HISTORY_HOUR_SLOT_COUNT
    if kind is HistoryKind.DAY:
        return HISTORY_DAY_SLOT_COUNT
    return HISTORY_MONTH_SLOT_COUNT
