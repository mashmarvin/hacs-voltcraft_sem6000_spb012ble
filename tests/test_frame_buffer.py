"""Tests for notification frame reassembly."""

from __future__ import annotations

from custom_components.voltcraft_sem6000_spb012ble.frame_buffer import FrameBuffer


def _frame(body: bytes, footer: bytes = b"\xff\xff") -> bytes:
    """Build a wire frame: 0x0F | len(body) | body | footer (2 bytes)."""
    assert len(footer) == 2
    return bytes([0x0F, len(body)]) + body + footer


def test_frame_split_across_two_notifications() -> None:
    full = _frame(bytes([0x04, 0x00, 0x01, 0x02, 0x03, 0x99]))
    buf = FrameBuffer()
    assert buf.feed(full[:3]) == []
    frames = buf.feed(full[3:])
    assert len(frames) == 1
    assert bytes(frames[0]) == full


def test_frame_split_across_three_notifications() -> None:
    full = _frame(bytes([0x0A, 0x00] + [0x01] * 10))
    buf = FrameBuffer()
    assert buf.feed(full[:2]) == []
    assert buf.feed(full[2:5]) == []
    frames = buf.feed(full[5:])
    assert len(frames) == 1
    assert bytes(frames[0]) == full


def test_two_frames_in_one_notification() -> None:
    a = _frame(bytes([0x03, 0x00, 0x01, 0x05]))
    b = _frame(bytes([0x04, 0x00, 0x00, 0x06]))
    frames = FrameBuffer().feed(a + b)
    assert [bytes(f) for f in frames] == [a, b]


def test_garbage_before_header() -> None:
    full = _frame(bytes([0x04, 0x00, 0xAA, 0x01]))
    frames = FrameBuffer().feed(bytes([0x11, 0x22]) + full)
    assert len(frames) == 1
    assert bytes(frames[0]) == full


def test_truncated_then_valid() -> None:
    valid = _frame(bytes([0x04, 0x00, 0x10, 0x11]))
    truncated = bytes([0x0F, 20, 0x04, 0x00])  # waits forever until more bytes
    buf = FrameBuffer()
    assert buf.feed(truncated) == []
    buf.clear()
    frames = buf.feed(valid)
    assert len(frames) == 1
    assert bytes(frames[0]) == valid


def test_wrong_length_byte_resync() -> None:
    valid = _frame(bytes([0x04, 0x00, 0x01, 0x02]))
    frames = FrameBuffer().feed(bytes([0x0F, 0x00]) + valid)
    assert len(frames) == 1
    assert bytes(frames[0]) == valid
