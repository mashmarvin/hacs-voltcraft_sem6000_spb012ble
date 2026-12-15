"""Protocol parsers for MEASURE (real log fixtures) and history (synthetic)."""

from __future__ import annotations

from custom_components.voltcraft_sem6000_spb012ble.protocol import (
    HISTORY_REQUEST_PARAMS,
    Command,
    ConsumptionHistoryNotifyPayload,
    HistoryKind,
    MeasureNotifyPayload,
    NotifyPayload,
)

# Real MEASURE captures from docs/home-assistant_voltcraft_*_2026-12-15T16-29-31 log.
# Each line was verified with bytes.fromhex() (all even-length).
REAL_MEASURE_02BB = bytes.fromhex("0f0f04000101c35ce102553201000039a09b05")
REAL_MEASURE_144E = bytes.fromhex("0f0f040001035668e1042d3201000023cef7f4")
REAL_MEASURE_1E3B = bytes.fromhex("0f0f040001001ecde10086320100000870fafd")


def test_real_measure_02bb_frozen_energy() -> None:
    payload = NotifyPayload.from_payload(bytearray(REAL_MEASURE_02BB))
    assert isinstance(payload, MeasureNotifyPayload)
    assert payload.is_on is True
    assert payload.power == 0x01C35C
    assert payload.consumed_energy == 0x0039  # 57 Wh, frozen in live field
    # Trailing/footer bytes vary on hw v3 (not always ffff) — logged, not interpreted.
    assert isinstance(payload.trailing_hex, str)


def test_real_measure_144e_and_1e3b() -> None:
    p1 = NotifyPayload.from_payload(bytearray(REAL_MEASURE_144E))
    p2 = NotifyPayload.from_payload(bytearray(REAL_MEASURE_1E3B))
    assert isinstance(p1, MeasureNotifyPayload)
    assert isinstance(p2, MeasureNotifyPayload)
    assert p1.consumed_energy == 0x0023
    assert p2.consumed_energy == 0x0008


def test_history_request_params_constant() -> None:
    # Heckie75 + moormaster + PR #9 agree on [0x00, 0x00].
    assert HISTORY_REQUEST_PARAMS == bytearray([0x00, 0x00])
    frame = Command.CONSUMPTION_HOUR.build_payload(bytearray(HISTORY_REQUEST_PARAMS))
    assert frame[:4] == bytearray([0x0F, 0x05, 0x0A, 0x00])


def test_synthetic_hour_all_zero() -> None:
    # synthetic: 24 × 2-byte zeros after cmd/status already stripped by from_hour
    data = bytearray(48)
    parsed = ConsumptionHistoryNotifyPayload.from_hour(data, raw_hex="synthetic")
    assert parsed is not None
    assert parsed.kind is HistoryKind.HOUR
    assert parsed.values_wh == tuple([0] * 24)


def test_synthetic_hour_max_values() -> None:
    data = bytearray()
    for _ in range(24):
        data.extend((0xFF, 0xFF))
    parsed = ConsumptionHistoryNotifyPayload.from_hour(data, raw_hex="synthetic")
    assert parsed is not None
    assert parsed.values_wh == tuple([0xFFFF] * 24)


def test_synthetic_day_and_month_layout() -> None:
    day = bytearray()
    for i in range(30):
        day.extend(int(i).to_bytes(3, "big") + b"\x00")
    parsed_day = ConsumptionHistoryNotifyPayload.from_day(day, raw_hex="synthetic")
    assert parsed_day is not None
    assert parsed_day.values_wh[0] == 0
    assert parsed_day.values_wh[-1] == 29

    month = bytearray()
    for i in range(12):
        month.extend(int(100 + i).to_bytes(3, "big") + b"\x00")
    parsed_month = ConsumptionHistoryNotifyPayload.from_month(month, raw_hex="synthetic")
    assert parsed_month is not None
    assert parsed_month.values_wh == tuple(range(100, 112))


def test_parser_never_raises_on_garbage() -> None:
    assert NotifyPayload.from_payload(bytearray(b"\x00\x01\x02")) is None
    assert NotifyPayload.from_payload(bytearray(b"\x0f\x02\x04")) is None
    assert ConsumptionHistoryNotifyPayload.from_hour(bytearray(b"\x01"), raw_hex="bad") is None
