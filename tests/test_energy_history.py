"""Stitching, estimates, and non-decreasing total behaviour."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.voltcraft_sem6000_spb012ble.energy_history import (
    CurrentHourEstimate,
    EnergyTracker,
    filter_new_periods,
    periods_from_history,
    stitch_history,
)
from custom_components.voltcraft_sem6000_spb012ble.protocol import HistoryKind

TZ = timezone(timedelta(hours=1))


def _now() -> datetime:
    return datetime(2026, 12, 15, 17, 30, tzinfo=TZ)


def test_stitch_prefers_hourly_over_daily_overlap() -> None:
    # synthetic: 24 hourly slots (newest dropped → 23), 30 daily (newest dropped → 29)
    hourly = tuple(range(1, 25))
    daily = tuple([100] * 30)
    monthly = tuple([1000] * 12)
    periods = stitch_history(hourly, daily, monthly, now=_now())
    kinds = {p.kind for p in periods}
    assert "hour" in kinds
    # No daily period should cover the hourly window.
    hour_start = min(p.start for p in periods if p.kind == "hour")
    for p in periods:
        if p.kind == "day":
            assert p.start + timedelta(days=1) <= hour_start


def test_stitch_gap_over_23h_uses_daily() -> None:
    daily = tuple(range(30))
    periods = stitch_history(None, daily, None, now=_now())
    assert all(p.kind == "day" for p in periods)
    assert len(periods) == 29  # newest dropped


def test_stitch_gap_over_30_days_uses_monthly() -> None:
    monthly = tuple(range(12))
    periods = stitch_history(None, None, monthly, now=_now())
    assert all(p.kind == "month" for p in periods)
    assert len(periods) == 11


def test_filter_new_periods_idempotent() -> None:
    hourly = tuple(range(1, 25))
    periods = periods_from_history(HistoryKind.HOUR, hourly, now=_now())
    mid = periods[10].start.isoformat()
    newer = filter_new_periods(periods, mid)
    assert all(p.start.isoformat() > mid for p in newer)
    assert filter_new_periods(newer, newer[-1].start.isoformat()) == []


def test_estimate_not_in_baseline_and_resets_on_hour() -> None:
    est = CurrentHourEstimate()
    t0 = _now().replace(minute=10, second=0, microsecond=0)
    est.add_sample(100.0, t0)
    est.add_sample(100.0, t0 + timedelta(seconds=60))
    assert abs(est.wh - (100.0 * 60 / 3600)) < 1e-6
    # Next hour resets estimate (entity-only; never written to statistics).
    est.add_sample(50.0, t0.replace(hour=t0.hour + 1, minute=0))
    assert est.wh == 0.0


def test_total_never_decreases_on_device_reset() -> None:
    tracker = EnergyTracker()
    tracker.baseline.cumulative_wh = 5000.0
    assert tracker.apply_non_decreasing(100.0) == 5000.0
    assert tracker.apply_non_decreasing(5100.0) == 5100.0
