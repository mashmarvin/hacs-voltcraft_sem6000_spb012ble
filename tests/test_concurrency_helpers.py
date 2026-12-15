"""Lightweight concurrency-related helpers (no live BLE)."""

from __future__ import annotations

import asyncio

from custom_components.voltcraft_sem6000_spb012ble.frame_buffer import FrameBuffer


def test_lock_released_after_holder_finishes() -> None:
    async def _run() -> None:
        lock = asyncio.Lock()

        async def holder() -> None:
            async with lock:
                await asyncio.sleep(0.02)

        task = asyncio.create_task(holder())
        await asyncio.sleep(0.005)
        assert lock.locked()
        await task
        assert not lock.locked()
        async with lock:
            assert lock.locked()

    asyncio.run(_run())


def test_measure_and_history_frames_do_not_corrupt_buffer() -> None:
    buf = FrameBuffer()
    measure = bytes([0x0F, 0x05, 0x04, 0x00, 0x00, 0x00, 0x05, 0xFF, 0xFF])
    history = bytes([0x0F, 0x05, 0x0A, 0x00, 0x00, 0x00, 0x0B, 0xFF, 0xFF])
    frames = buf.feed(measure + history)
    assert [f[2] for f in frames] == [0x04, 0x0A]
