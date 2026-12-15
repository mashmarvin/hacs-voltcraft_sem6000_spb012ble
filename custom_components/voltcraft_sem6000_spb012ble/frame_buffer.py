"""BLE notification frame reassembly for Voltcraft plugs."""

from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)

_HEADER = 0x0F


def expected_frame_length(buffer: bytes | bytearray) -> int | None:
    """Return full frame size (length_byte + 4), or None if header is incomplete/invalid."""
    if len(buffer) < 2:
        return None
    if buffer[0] != _HEADER:
        return None
    return int(buffer[1]) + 4


class FrameBuffer:
    """Reassemble Voltcraft notification frames that may be fragmented or coalesced.

    Frame layout: ``0x0F | length | (length bytes of body) |`` where the total size is
    ``length + 4``. Trailing footer bytes inside the declared length are ignored by parsers.
    """

    def __init__(self, log_prefix: str = "") -> None:
        self._buffer = bytearray()
        self._log_prefix = log_prefix

    def clear(self) -> None:
        self._buffer.clear()

    def feed(self, data: bytes | bytearray) -> list[bytearray]:
        """Append bytes and return every complete frame extracted."""
        if not data:
            return []

        self._buffer.extend(data)
        _LOGGER.debug(
            "%sreassembly: +%s bytes, buffer=%s",
            self._log_prefix,
            len(data),
            self._buffer.hex(),
        )

        frames: list[bytearray] = []
        while True:
            # Skip garbage before the next header.
            while self._buffer and self._buffer[0] != _HEADER:
                dropped = self._buffer.pop(0)
                _LOGGER.debug(
                    "%sreassembly: dropping non-header byte %02x",
                    self._log_prefix,
                    dropped,
                )

            if len(self._buffer) < 2:
                return frames

            expected = expected_frame_length(self._buffer)
            if expected is None:
                # Invalid length after header — drop the header byte and resync.
                self._buffer.pop(0)
                continue

            # length covers cmd..checksum; full frame also has a 2-byte trailer → length+4.
            # Reject lengths that cannot hold cmd + status + checksum.
            if self._buffer[1] < 3 or expected < 5:
                _LOGGER.debug(
                    "%sreassembly: invalid length byte %s, dropping header",
                    self._log_prefix,
                    self._buffer[1],
                )
                self._buffer.pop(0)
                continue

            if len(self._buffer) < expected:
                _LOGGER.debug(
                    "%sreassembly: waiting for %s more bytes (have %s/%s)",
                    self._log_prefix,
                    expected - len(self._buffer),
                    len(self._buffer),
                    expected,
                )
                return frames

            frame = bytearray(self._buffer[:expected])
            del self._buffer[:expected]
            _LOGGER.debug("%sreassembly: complete frame %s", self._log_prefix, frame.hex())
            frames.append(frame)

        return frames
