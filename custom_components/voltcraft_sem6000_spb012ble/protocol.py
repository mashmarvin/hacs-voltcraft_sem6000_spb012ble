"""
Protocol definitions for Voltcraft SEM6000 / SPB012BLE devices.
Reverse engineered by monitoring communication with an Android app using nRF Connect.

Payload structure:
- 0x0f * 1          : Header
- 0xXX * 1          : Length
- 0xXX * 1          : Command
- 0x00 * 1          : Static zero
- 0xXX * (length-3) : Params
- 0xXX * 1          : Checksum (device checksums are unreliable — not validated)
- trailing bytes   : Often 0xFF 0xFF, but hw v3 MEASURE may end with other bytes.
                     Parsers must ignore trailing footer bytes and never validate them.

MEASURE notification (hw v3, 12 data bytes after cmd/status):
  Byte 0       : is_on
  Bytes 1-3    : power (mW, big-endian)
  Byte 4       : voltage (V)
  Bytes 5-6    : current (mA, big-endian)
  Byte 7       : frequency (Hz)
  Bytes 8-9    : unknown padding
  Bytes 10-11  : consumed_energy (Wh) — FROZEN on hw v3; do not use for Total Energy

History commands (params confirmed by Heckie75, moormaster, and PR #9):
- 0x0A hourly (last 23 complete hours + optional current slot)
- 0x0B daily (last 30 days)
- 0x0C monthly (last 12 months)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, IntEnum

from .frame_buffer import expected_frame_length

_LOGGER = logging.getLogger(__name__)

# Request params for 0x0A / 0x0B / 0x0C. Heckie75, moormaster and upstream PR #9 all
# encode these commands as ``cmd 0x00 0x00 0x00`` (static zero + two zero params).
HISTORY_REQUEST_PARAMS = bytearray([0x00, 0x00])

HISTORY_HOUR_SLOT_COUNT = 24
HISTORY_DAY_SLOT_COUNT = 30
HISTORY_MONTH_SLOT_COUNT = 12


class Command(IntEnum):
    SET_DATETIME = 0x01
    SWITCH = 0x03
    MEASURE = 0x04
    CONSUMPTION_HOUR = 0x0A
    CONSUMPTION_DAY = 0x0B
    CONSUMPTION_MONTH = 0x0C

    def build_payload(self, params: bytearray | None = None) -> bytearray:
        if params is None:
            params = bytearray()

        length = len(params) + 3
        checksum = (1 + sum(list(params)) + self) % 256
        return bytearray([0x0F, length, self, 0x00]) + params + bytearray([checksum, 0xFF, 0xFF])


class SwitchModes(IntEnum):
    ON = 0x01
    OFF = 0x00

    def build_payload(self) -> bytearray:
        return Command.SWITCH.build_payload(bytearray([self]))


class HistoryKind(Enum):
    HOUR = "hour"
    DAY = "day"
    MONTH = "month"


class NotifyPayload:
    @staticmethod
    def from_payload(payload: bytearray) -> ParsedNotifyPayload | None:
        """Parse a complete frame. Never raises — returns None on odd data."""
        if len(payload) < 4 or payload[0] != 0x0F:
            _LOGGER.debug("Rejecting frame (bad header): %s", payload.hex())
            return None

        expected = expected_frame_length(payload)
        if expected is None or len(payload) < expected:
            _LOGGER.debug("Rejecting frame (incomplete): %s", payload.hex())
            return None

        length = payload[1]
        body = payload[2 : length + 2]
        if len(body) < 2:
            _LOGGER.debug("Rejecting frame (short body): %s", payload.hex())
            return None

        # body = command | status | data... | checksum  (footer may sit in trailing bytes)
        params = body[:-1]
        if len(params) < 2:
            _LOGGER.debug("Rejecting frame (short params): %s", payload.hex())
            return None

        command = params[0]
        status = params[1]
        arguments = params[2:]

        if status not in (0x00, 0x01) and command in (
            Command.CONSUMPTION_HOUR,
            Command.CONSUMPTION_DAY,
            Command.CONSUMPTION_MONTH,
        ):
            _LOGGER.warning(
                "History response status=0x%02x for cmd=0x%02x, raw=%s",
                status,
                command,
                payload.hex(),
            )

        if command == Command.SWITCH:
            return SwitchNotifyPayload.from_data(arguments)
        if command == Command.MEASURE:
            return MeasureNotifyPayload.from_data(arguments, raw_hex=payload.hex())
        if command == Command.CONSUMPTION_HOUR:
            return ConsumptionHistoryNotifyPayload.from_hour(arguments, raw_hex=payload.hex())
        if command == Command.CONSUMPTION_DAY:
            return ConsumptionHistoryNotifyPayload.from_day(arguments, raw_hex=payload.hex())
        if command == Command.CONSUMPTION_MONTH:
            return ConsumptionHistoryNotifyPayload.from_month(arguments, raw_hex=payload.hex())
        if command == Command.SET_DATETIME:
            return DateTimeNotifyPayload.from_data(arguments, raw_hex=payload.hex())

        _LOGGER.warning("Unknown payload received: %s", payload.hex())
        return None


@dataclass(frozen=True)
class MeasureNotifyPayload(NotifyPayload):
    is_on: bool
    power: int
    voltage: int
    current: int
    frequency: int
    consumed_energy: int | None
    trailing_hex: str

    @staticmethod
    def from_data(data: bytearray, *, raw_hex: str = "") -> MeasureNotifyPayload | None:
        if len(data) < 8:
            _LOGGER.warning("MEASURE too short (%s bytes): %s", len(data), raw_hex or data.hex())
            return None

        # Trailing footer / unknown bytes after the documented fields — log, do not interpret.
        trailing = data[12:].hex() if len(data) > 12 else data[8:].hex()
        if trailing:
            _LOGGER.debug("MEASURE trailing bytes (ignored): %s", trailing)

        consumed: int | None
        if len(data) >= 14:
            consumed = int.from_bytes(data[10:14], byteorder="big")
        elif len(data) >= 12:
            # hw v3: 2-byte field is present but frozen — expose for diagnostics only.
            consumed = int.from_bytes(data[10:12], byteorder="big")
        else:
            consumed = None

        return MeasureNotifyPayload(
            is_on=bool(data[0]),
            power=int.from_bytes(data[1:4], byteorder="big"),
            voltage=int(data[4]),
            current=int.from_bytes(data[5:7], byteorder="big"),
            frequency=int(data[7]),
            consumed_energy=consumed,
            trailing_hex=trailing,
        )


@dataclass(frozen=True)
class ConsumptionHistoryNotifyPayload(NotifyPayload):
    """Parsed history values, oldest-first.

    The newest slot may be the incomplete current period (unverified — see energy docs).
    Callers that import statistics should drop the newest slot and treat it as incomplete.
    """

    kind: HistoryKind
    values_wh: tuple[int, ...]
    raw_hex: str

    @staticmethod
    def from_hour(data: bytearray, *, raw_hex: str = "") -> ConsumptionHistoryNotifyPayload | None:
        # Wire order is oldest→newest when reading pairs left-to-right per Heckie.
        # moormaster reverses while encoding; we keep chronological oldest-first.
        values = _parse_fixed_width(data, width=2, value_bytes=2, expected=HISTORY_HOUR_SLOT_COUNT)
        if values is None:
            _LOGGER.warning("Failed to parse hourly history: %s", raw_hex or data.hex())
            return None
        return ConsumptionHistoryNotifyPayload(HistoryKind.HOUR, tuple(values), raw_hex or data.hex())

    @staticmethod
    def from_day(data: bytearray, *, raw_hex: str = "") -> ConsumptionHistoryNotifyPayload | None:
        values = _parse_fixed_width(data, width=4, value_bytes=3, expected=HISTORY_DAY_SLOT_COUNT)
        if values is None:
            _LOGGER.warning("Failed to parse daily history: %s", raw_hex or data.hex())
            return None
        return ConsumptionHistoryNotifyPayload(HistoryKind.DAY, tuple(values), raw_hex or data.hex())

    @staticmethod
    def from_month(data: bytearray, *, raw_hex: str = "") -> ConsumptionHistoryNotifyPayload | None:
        values = _parse_fixed_width(data, width=4, value_bytes=3, expected=HISTORY_MONTH_SLOT_COUNT)
        if values is None:
            _LOGGER.warning("Failed to parse monthly history: %s", raw_hex or data.hex())
            return None
        return ConsumptionHistoryNotifyPayload(HistoryKind.MONTH, tuple(values), raw_hex or data.hex())


@dataclass(frozen=True)
class DateTimeNotifyPayload(NotifyPayload):
    success: bool

    @staticmethod
    def from_data(data: bytearray, *, raw_hex: str = "") -> DateTimeNotifyPayload | None:
        if not data:
            _LOGGER.warning("Empty datetime response: %s", raw_hex)
            return None
        return DateTimeNotifyPayload(success=data[0] == 0x00)


@dataclass(frozen=True)
class SwitchNotifyPayload(NotifyPayload):
    @staticmethod
    def from_data(data: bytearray) -> SwitchNotifyPayload:
        return SwitchNotifyPayload()


def _parse_fixed_width(
    data: bytearray,
    *,
    width: int,
    value_bytes: int,
    expected: int,
) -> list[int] | None:
    """Parse fixed-width history slots oldest-first. Returns None if layout is wrong."""
    if width <= 0 or value_bytes <= 0 or value_bytes > width:
        return None
    if len(data) < expected * width:
        # Allow longer payloads (trailing junk) but not shorter.
        if len(data) % width != 0 or len(data) // width == 0:
            return None
        slot_count = len(data) // width
    else:
        slot_count = expected

    usable = data[: slot_count * width]
    if len(usable) % width != 0:
        return None

    values: list[int] = []
    for offset in range(0, len(usable), width):
        chunk = usable[offset : offset + width]
        values.append(int.from_bytes(chunk[:value_bytes], byteorder="big"))
    return values


def build_set_datetime_payload(when: object) -> bytearray:
    """Build SET_DATETIME (0x01) payload from a datetime-like object."""
    # Imported lazily-typed to avoid hard dependency in protocol unit tests.
    year = int(when.year)  # type: ignore[attr-defined]
    month = int(when.month)  # type: ignore[attr-defined]
    day = int(when.day)  # type: ignore[attr-defined]
    hour = int(when.hour)  # type: ignore[attr-defined]
    minute = int(when.minute)  # type: ignore[attr-defined]
    second = int(when.second)  # type: ignore[attr-defined]
    params = bytearray(
        [
            second,
            minute,
            hour,
            day,
            month,
            (year >> 8) & 0xFF,
            year & 0xFF,
            0x00,
            0x00,
        ]
    )
    return Command.SET_DATETIME.build_payload(params)


ParsedNotifyPayload = (
    SwitchNotifyPayload | MeasureNotifyPayload | ConsumptionHistoryNotifyPayload | DateTimeNotifyPayload
)
