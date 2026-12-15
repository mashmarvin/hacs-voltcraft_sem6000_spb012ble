"""Stitch plug history buffers, persist baseline, and estimate the incomplete hour.

Approximation (documented for the Energy dashboard):
- Daily and monthly slots cannot be split into hours. Each is imported as a single
  statistic sample at the period start (midnight for days, month start for months).
- The newest hourly slot is the in-progress hour and is excluded from imports. Live
  entity state adds a MEASURE-based estimate for the current hour, plus any finished
  hours still waiting for a 0x0A import (``pending_wh``). Estimates are never written
  into statistics.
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
    """Persisted energy bookkeeping for one plug (device-imported totals only)."""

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


def hour_key(when: datetime) -> str:
    """Stable Store key for a local hour start."""
    return align_hour(when).isoformat()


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

    def add_sample(self, power_w: float, when: datetime) -> list[tuple[datetime, float]]:
        """Integrate power; return finished ``(hour_start, wh)`` segments.

        If the interval from the previous sample crosses one or more hour boundaries,
        energy is split proportionally by time — nothing in the interval is dropped.
        """
        finished: list[tuple[datetime, float]] = []
        when_hour = when.replace(minute=0, second=0, microsecond=0)

        if self.last_sample_at is None or self.last_power_w is None:
            self.hour_start = when_hour
            self.watt_seconds = 0.0
            self.last_power_w = power_w
            self.last_sample_at = when
            return finished

        cursor = self.last_sample_at
        prev_power = self.last_power_w

        while cursor < when:
            cur_hour = cursor.replace(minute=0, second=0, microsecond=0)
            if self.hour_start is None:
                self.hour_start = cur_hour
            elif self.hour_start != cur_hour:
                # Sample jumped into a later hour without a boundary flush (e.g. clock skew).
                finished.append((self.hour_start, self.watt_seconds / 3600.0))
                self.hour_start = cur_hour
                self.watt_seconds = 0.0

            boundary = cur_hour + timedelta(hours=1)
            segment_end = min(when, boundary)
            dt = (segment_end - cursor).total_seconds()
            if dt > 0:
                self.watt_seconds += prev_power * dt

            if segment_end >= boundary:
                finished.append((cur_hour, self.watt_seconds / 3600.0))
                self.hour_start = boundary
                self.watt_seconds = 0.0
                cursor = boundary
            else:
                cursor = segment_end

        self.last_power_w = power_w
        self.last_sample_at = when
        if self.hour_start is None:
            self.hour_start = when_hour
        return finished


@dataclass
class EnergyTracker:
    """In-memory + Store-backed tracker for one plug."""

    baseline: EnergyBaseline = field(default_factory=EnergyBaseline)
    estimate: CurrentHourEstimate = field(default_factory=CurrentHourEstimate)
    # Finished hours awaiting 0x0A import — keyed by hour_start ISO. Never overlaps baseline.
    pending_wh: dict[str, float] = field(default_factory=dict)
    last_published_kwh: float | None = None
    last_raw_frames: dict[str, str] = field(default_factory=dict)
    last_parsed: dict[str, list[int]] = field(default_factory=dict)
    last_import_range: dict[str, str | None] = field(
        default_factory=lambda: {"from": None, "to": None, "periods": 0}
    )

    @property
    def pending_total_wh(self) -> float:
        return float(sum(self.pending_wh.values()))

    @property
    def total_wh(self) -> float:
        return self.baseline.cumulative_wh + self.pending_total_wh + self.estimate.wh

    @property
    def total_kwh(self) -> float:
        return self.total_wh / 1000.0

    def add_power_sample(self, power_w: float, when: datetime) -> list[tuple[datetime, float]]:
        """Feed MEASURE power; move finished-hour estimates into ``pending_wh``."""
        finished = self.estimate.add_sample(power_w, when)
        for hour_start, wh in finished:
            key = hour_key(hour_start)
            self.pending_wh[key] = self.pending_wh.get(key, 0.0) + wh
        return finished

    def clear_pending_for_periods(self, periods: list[HistoryPeriod]) -> list[str]:
        """Drop pending hours that an import has now folded into ``baseline.cumulative_wh``."""
        imported_hours = {
            dt_util.as_utc(period.start) for period in periods if period.kind == "hour"
        }
        if not imported_hours:
            return []

        cleared: list[str] = []
        remaining: dict[str, float] = {}
        for key, wh in self.pending_wh.items():
            start = dt_util.parse_datetime(key)
            if start is not None and dt_util.as_utc(start) in imported_hours:
                cleared.append(key)
                continue
            remaining[key] = wh
        self.pending_wh = remaining
        return cleared

    def publish_kwh(self) -> float:
        """Return a non-decreasing published Total Energy value (kWh)."""
        raw = self.total_kwh
        if self.last_published_kwh is not None and raw + 1e-9 < self.last_published_kwh:
            _LOGGER.warning(
                "Total Energy would drop %.6f → %.6f kWh (baseline=%.3f pending=%.3f "
                "estimate=%.3f Wh); keeping last published",
                self.last_published_kwh,
                raw,
                self.baseline.cumulative_wh,
                self.pending_total_wh,
                self.estimate.wh,
            )
            return self.last_published_kwh
        self.last_published_kwh = raw
        return raw

    def apply_non_decreasing(self, candidate_wh: float) -> float:
        if candidate_wh + 1e-6 < self.baseline.cumulative_wh:
            _LOGGER.warning(
                "History total %.3f Wh is below stored baseline %.3f Wh; keeping baseline",
                candidate_wh,
                self.baseline.cumulative_wh,
            )
            return self.baseline.cumulative_wh
        return candidate_wh

    def debug_snapshot(self, label: str, *, prefix: str = "") -> None:
        _LOGGER.debug(
            "%s%s: baseline=%.3f Wh pending=%.3f Wh estimate=%.3f Wh published=%.6f kWh "
            "pending_keys=%s",
            prefix,
            label,
            self.baseline.cumulative_wh,
            self.pending_total_wh,
            self.estimate.wh,
            self.last_published_kwh if self.last_published_kwh is not None else self.total_kwh,
            sorted(self.pending_wh),
        )

    def to_dict(self) -> dict[str, Any]:
        data = self.baseline.to_dict()
        data["pending_wh"] = {key: float(wh) for key, wh in self.pending_wh.items()}
        if self.last_published_kwh is not None:
            data["last_published_kwh"] = self.last_published_kwh
        return data

    def load_dict(self, data: dict[str, Any] | None) -> None:
        self.baseline = EnergyBaseline.from_dict(data)
        self.pending_wh = {}
        self.last_published_kwh = None
        if not data:
            return
        pending = data.get("pending_wh") or {}
        if isinstance(pending, dict):
            self.pending_wh = {str(key): float(wh) for key, wh in pending.items()}
        if data.get("last_published_kwh") is not None:
            self.last_published_kwh = float(data["last_published_kwh"])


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

    When ``drop_newest`` is True (default), the newest slot is excluded because it is
    the incomplete current hour/day/month (see Heckie; confirmed for hours by live
    MEASURE comparison).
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
