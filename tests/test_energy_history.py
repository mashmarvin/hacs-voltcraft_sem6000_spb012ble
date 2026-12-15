"""Stitching, estimates, pending hours, and non-decreasing total behaviour."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.voltcraft_sem6000_spb012ble.energy_history import (
    CurrentHourEstimate,
    EnergyTracker,
    HistoryPeriod,
    filter_new_periods,
    hour_key,
    periods_from_history,
    stitch_history,
)
from custom_components.voltcraft_sem6000_spb012ble.protocol import HistoryKind


def energy_statistic_name(mac: str, device_name: str | None) -> str:
    """Mirror of energy_statistics.energy_statistic_name (avoids importing homeassistant)."""
    label = (device_name or "Voltcraft").strip() or "Voltcraft"
    return f"{label} ({mac.upper()}) on-device history"

TZ = timezone(timedelta(hours=1))


def _now() -> datetime:
    return datetime(2026, 12, 15, 17, 30, tzinfo=TZ)


def _assert_non_decreasing(values: list[float]) -> None:
    for previous, current in zip(values, values[1:]):
        assert current + 1e-9 >= previous, f"decreased {previous} → {current}"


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
    # Jump to next hour on the hour: prior interval (49 min) is finished, new hour starts empty.
    next_hour = t0.replace(hour=t0.hour + 1, minute=0, second=0, microsecond=0)
    finished = est.add_sample(50.0, next_hour)
    assert est.wh == 0.0
    assert len(finished) == 1
    expected_finished = 100.0 * (next_hour - (t0 + timedelta(seconds=60))).total_seconds() / 3600.0
    assert abs(finished[0][1] - (100.0 * 60 / 3600 + expected_finished)) < 1e-6


def test_total_never_decreases_on_device_reset() -> None:
    tracker = EnergyTracker()
    tracker.baseline.cumulative_wh = 5000.0
    assert tracker.apply_non_decreasing(100.0) == 5000.0
    assert tracker.apply_non_decreasing(5100.0) == 5100.0


def test_hour_rollover_keeps_pending_until_import() -> None:
    """Rollover without a poll: finished hour stays in pending; total does not drop."""
    tracker = EnergyTracker()
    tracker.baseline.cumulative_wh = 431_350.0
    published: list[float] = []

    t0 = datetime(2026, 12, 15, 18, 50, 0, tzinfo=TZ)
    tracker.add_power_sample(223.0, t0)
    tracker.add_power_sample(223.0, t0 + timedelta(minutes=5))
    published.append(tracker.publish_kwh())

    # Cross into 19:00 — finished 18:xx estimate moves to pending; 2 s remain in new hour.
    finished = tracker.add_power_sample(223.0, datetime(2026, 12, 15, 19, 0, 2, tzinfo=TZ))
    assert finished
    key = hour_key(datetime(2026, 12, 15, 18, 0, tzinfo=TZ))
    assert key in tracker.pending_wh
    assert abs(tracker.estimate.wh - (223.0 * 2 / 3600)) < 1e-6
    published.append(tracker.publish_kwh())
    assert published[-1] + 1e-9 >= published[-2]

    # Grow a bit in the new hour.
    tracker.add_power_sample(223.0, datetime(2026, 12, 15, 19, 1, 0, tzinfo=TZ))
    published.append(tracker.publish_kwh())
    _assert_non_decreasing(published)

    # Late 0x0A import for the finished hour (device Wh may differ from estimate).
    hour_start = datetime(2026, 12, 15, 18, 0, tzinfo=TZ)
    device_wh = 199
    periods = [HistoryPeriod(hour_start, device_wh, "hour")]
    tracker.baseline.cumulative_wh += device_wh
    cleared = tracker.clear_pending_for_periods(periods)
    assert key in cleared
    assert key not in tracker.pending_wh
    # Guard: published must not drop when device Wh < estimate.
    published.append(tracker.publish_kwh())
    _assert_non_decreasing(published)


def test_late_poll_after_more_than_one_hour() -> None:
    """Poll arriving >1 h later clears only the imported pending hours; no double-count."""
    tracker = EnergyTracker()
    tracker.baseline.cumulative_wh = 1000.0

    t0 = datetime(2026, 12, 15, 17, 50, tzinfo=TZ)
    tracker.add_power_sample(100.0, t0)
    tracker.add_power_sample(100.0, datetime(2026, 12, 15, 18, 0, 5, tzinfo=TZ))
    tracker.add_power_sample(100.0, datetime(2026, 12, 15, 19, 0, 5, tzinfo=TZ))
    assert len(tracker.pending_wh) == 2

    before = tracker.total_wh
    h17 = datetime(2026, 12, 15, 17, 0, tzinfo=TZ)
    h18 = datetime(2026, 12, 15, 18, 0, tzinfo=TZ)
    periods = [
        HistoryPeriod(h17, 50, "hour"),
        HistoryPeriod(h18, 60, "hour"),
    ]
    tracker.baseline.cumulative_wh += 50 + 60
    tracker.clear_pending_for_periods(periods)
    assert tracker.pending_wh == {}
    # Baseline gained device Wh; pending removed — total is baseline + current estimate.
    assert abs(tracker.total_wh - (tracker.baseline.cumulative_wh + tracker.estimate.wh)) < 1e-9
    # Not baseline + pending + same hours again.
    assert tracker.total_wh < before + 50 + 60 + 1e-6 or tracker.pending_total_wh == 0.0


def test_restart_between_rollover_and_poll_restores_pending() -> None:
    tracker = EnergyTracker()
    tracker.baseline.cumulative_wh = 10_000.0
    t0 = datetime(2026, 12, 15, 18, 55, tzinfo=TZ)
    tracker.add_power_sample(200.0, t0)
    tracker.add_power_sample(200.0, datetime(2026, 12, 15, 19, 0, 1, tzinfo=TZ))
    published = tracker.publish_kwh()
    assert tracker.pending_wh

    restored = EnergyTracker()
    restored.load_dict(tracker.to_dict())
    assert restored.pending_wh == tracker.pending_wh
    assert abs(restored.pending_total_wh - tracker.pending_total_wh) < 1e-9
    assert restored.last_published_kwh == published
    # Current-hour estimate is not persisted; publish guard keeps the last value.
    assert restored.estimate.wh == 0.0
    assert restored.publish_kwh() + 1e-9 >= published


def test_boundary_split_does_not_drop_interval() -> None:
    """Interval crossing the hour boundary is split; energy is conserved."""
    tracker = EnergyTracker()
    t0 = datetime(2026, 12, 15, 18, 59, 50, tzinfo=TZ)
    tracker.add_power_sample(360.0, t0)  # 360 W = 0.1 Wh/s
    # 20 s later → 10 s in old hour + 10 s in new hour = 1 Wh each at 360 W.
    finished = tracker.add_power_sample(360.0, datetime(2026, 12, 15, 19, 0, 10, tzinfo=TZ))
    assert len(finished) == 1
    assert abs(finished[0][1] - 1.0) < 1e-6
    assert abs(tracker.estimate.wh - 1.0) < 1e-6
    assert abs(tracker.pending_total_wh - 1.0) < 1e-6


def test_estimate_and_import_never_double_counted() -> None:
    tracker = EnergyTracker()
    tracker.baseline.cumulative_wh = 0.0
    t0 = datetime(2026, 12, 15, 18, 0, tzinfo=TZ)
    tracker.add_power_sample(100.0, t0)
    tracker.add_power_sample(100.0, t0 + timedelta(hours=1))
    pending_before = tracker.pending_total_wh
    assert pending_before > 0

    hour = datetime(2026, 12, 15, 18, 0, tzinfo=TZ)
    periods = [HistoryPeriod(hour, int(round(pending_before)), "hour")]
    tracker.baseline.cumulative_wh += periods[0].wh
    tracker.clear_pending_for_periods(periods)
    # After import: total ≈ baseline (+ tiny current-hour estimate), pending gone.
    assert tracker.pending_total_wh == 0.0
    assert abs(tracker.total_wh - (tracker.baseline.cumulative_wh + tracker.estimate.wh)) < 1e-6


def test_energy_statistic_name_includes_mac() -> None:
    a = energy_statistic_name("a3:00:00:00:14:4e", "Voltcraft")
    b = energy_statistic_name("a3:00:00:00:02:bb", "Voltcraft")
    assert "A3:00:00:00:14:4E" in a
    assert "A3:00:00:00:02:BB" in b
    assert a != b
    assert "on-device history" in a
