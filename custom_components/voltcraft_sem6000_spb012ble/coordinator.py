from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from bleak import BleakClient, BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo, format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CLOCK_SKEW_WARN_SECONDS,
    COMMAND_UUID,
    DEVICE_NAME,
    DOMAIN,
    HISTORY_DAY_INTERVAL,
    HISTORY_GAP_USE_DAY,
    HISTORY_GAP_USE_MONTH,
    HISTORY_HOUR_INTERVAL,
    HISTORY_HOUR_POLL_AFTER,
    HISTORY_MONTH_INTERVAL,
    HISTORY_RESPONSE_TIMEOUT,
    NOTIFY_UUID,
    SCAN_INTERVAL,
)
from .energy_history import (
    EnergyTracker,
    energy_store,
    filter_new_periods,
    stitch_history,
)
from .energy_statistics import async_import_energy_periods_with_base, energy_statistic_id
from .frame_buffer import FrameBuffer
from .protocol import (
    HISTORY_REQUEST_PARAMS,
    Command,
    ConsumptionHistoryNotifyPayload,
    DateTimeNotifyPayload,
    HistoryKind,
    MeasureNotifyPayload,
    NotifyPayload,
    SwitchModes,
    SwitchNotifyPayload,
    build_set_datetime_payload,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class VoltcraftData:
    """Data from Voltcraft device measurements."""

    is_on: bool
    power: float  # Watts (converted from mW)
    voltage: float  # Volts
    current: float  # Amps (converted from mA)
    frequency: int  # Hz
    power_factor: float | None  # 0.0 - 1.0, calculated from P/(V*I)
    consumed_energy: float | None  # kWh from history tracker (+ current-hour estimate)

    @staticmethod
    def from_payload(
        payload: MeasureNotifyPayload,
        *,
        consumed_energy_kwh: float | None,
    ) -> VoltcraftData:
        power = payload.power / 1000.0  # mW to W
        voltage = float(payload.voltage)
        current = payload.current / 1000.0  # mA to A

        apparent_power = voltage * current
        power_factor: float | None
        if apparent_power > 0:
            power_factor = min(power / apparent_power, 1.0)
        else:
            power_factor = None

        return VoltcraftData(
            is_on=payload.is_on,
            power=power,
            voltage=voltage,
            current=current,
            frequency=payload.frequency,
            power_factor=power_factor,
            # MEASURE energy field is frozen on hw v3 — never use it for totals.
            consumed_energy=consumed_energy_kwh,
        )


def _history_gate(hass: HomeAssistant) -> asyncio.Lock:
    """Serialize history requests across all plugs (shared proxy connection slots)."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    lock = domain_data.get("_history_gate")
    if lock is None:
        lock = asyncio.Lock()
        domain_data["_history_gate"] = lock
    return lock


class VoltcraftDataUpdateCoordinator(DataUpdateCoordinator[VoltcraftData | None]):
    """Coordinator that owns a reconnectable BLE client for a Voltcraft plug."""

    def __init__(
        self,
        hass: HomeAssistant,
        mac: str,
        device_name: str | None,
        ble_device: BLEDevice | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{mac}",
            update_interval=SCAN_INTERVAL,
        )
        # format_mac() lowercases; Bluetooth history is keyed in uppercase.
        self.mac = format_mac(mac)
        self._address = self.mac.upper()
        self._device_name = device_name
        self._client: BleakClient | None = None
        self._cached_ble_device = ble_device
        self._lock = asyncio.Lock()
        self._latest_data: VoltcraftData | None = None
        self._unsub_ble: Callable[[], None] | None = None

        self._frame_buffer = FrameBuffer(log_prefix=f"{self.mac}: ")
        self._energy = EnergyTracker()
        self._store = energy_store(hass, self.mac)
        self._pending_history: asyncio.Future[ConsumptionHistoryNotifyPayload] | None = None
        self._pending_history_kind: HistoryKind | None = None
        self._history_task: asyncio.Task[None] | None = None
        self._was_connected = False
        self._stagger = int(self.mac.replace(":", ""), 16) % 60

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, self.mac)},
            identifiers={(DOMAIN, self.mac)},
            name=self._device_name or DEVICE_NAME,
        )

    @property
    def energy_tracker(self) -> EnergyTracker:
        return self._energy

    @property
    def energy_statistic_id(self) -> str:
        return energy_statistic_id(self.mac)

    def _resolve_device(self) -> BLEDevice | None:
        """Resolve the current BLEDevice via whichever adapter/proxy sees it."""
        device = bluetooth.async_ble_device_from_address(self.hass, self._address, connectable=True)
        if device is None:
            device = bluetooth.async_ble_device_from_address(self.hass, self._address, connectable=False)
        if device is not None:
            self._cached_ble_device = device
            return device
        return self._cached_ble_device

    def _on_disconnect(self, client: BleakClient) -> None:
        """Drop a dead client so the next poll reconnects."""
        if self._client is client:
            _LOGGER.debug("%s: BLE disconnected", self.mac)
            self._client = None
            self._was_connected = False
            self._frame_buffer.clear()
            if self._pending_history and not self._pending_history.done():
                self._pending_history.set_exception(UpdateFailed("Disconnected during history fetch"))

    async def _drop_client(self) -> None:
        """Disconnect and clear the client, ignoring teardown errors."""
        client, self._client = self._client, None
        self._was_connected = False
        self._frame_buffer.clear()
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:
            _LOGGER.debug("%s: error while disconnecting stale client", self.mac, exc_info=True)

    async def _ensure_connected(self) -> BleakClient:
        """Return a live client, reconnecting through the best available proxy if needed."""
        if self._client is not None and self._client.is_connected:
            return self._client

        if self._client is not None:
            await self._drop_client()

        device = self._resolve_device()
        if device is None:
            raise UpdateFailed(f"Device {self.mac} not currently visible to any Bluetooth adapter")

        if device.name and not self._device_name:
            self._device_name = device.name

        reconnect = self._was_connected is False and self._energy.baseline.last_hour_poll is not None
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                self._device_name or self.mac,
                disconnected_callback=self._on_disconnect,
            )
            self._client = client
            await client.start_notify(NOTIFY_UUID, self._handle_notify)
        except (BleakError, TimeoutError) as err:
            await self._drop_client()
            raise UpdateFailed(f"Failed to connect to {self.mac}: {err}") from err

        _LOGGER.debug("%s: connected via BLE", self.mac)
        first_connect = not self._was_connected
        self._was_connected = True
        if first_connect or reconnect:
            self._schedule_history(reason="reconnect" if reconnect else "startup")
        return client

    async def _async_write_command(self, payload: bytes) -> None:
        """Write a GATT command, reconnecting as needed and dropping the client on failure."""
        async with self._lock:
            try:
                client = await self._ensure_connected()
                _LOGGER.debug("%s: Sent: %s", self.mac, bytes(payload).hex())
                await client.write_gatt_char(COMMAND_UUID, payload)
            except UpdateFailed:
                raise
            except (BleakError, TimeoutError) as err:
                await self._drop_client()
                raise UpdateFailed(f"Failed to send command to {self.mac}: {err}") from err

    async def _async_history_command(
        self, command: Command, kind: HistoryKind
    ) -> ConsumptionHistoryNotifyPayload | None:
        """Send a history command and wait for the reassembled response (device + global lock)."""
        payload = command.build_payload(bytearray(HISTORY_REQUEST_PARAMS))
        timeout = HISTORY_RESPONSE_TIMEOUT.total_seconds()

        async with _history_gate(self.hass), self._lock:
            loop = asyncio.get_running_loop()
            self._pending_history = loop.create_future()
            self._pending_history_kind = kind
            try:
                client = await self._ensure_connected()
                _LOGGER.debug("%s: Sent: %s", self.mac, bytes(payload).hex())
                await client.write_gatt_char(COMMAND_UUID, payload)
                try:
                    result = await asyncio.wait_for(self._pending_history, timeout=timeout)
                except TimeoutError:
                    _LOGGER.warning(
                        "%s: timed out waiting for history %s after %.0fs",
                        self.mac,
                        kind.value,
                        timeout,
                    )
                    return None
                return result
            except (BleakError, TimeoutError, UpdateFailed) as err:
                await self._drop_client()
                _LOGGER.warning("%s: history %s failed: %s", self.mac, kind.value, err)
                return None
            finally:
                self._pending_history = None
                self._pending_history_kind = None

    async def async_setup(self) -> None:
        """Load energy store and register advertisement callbacks."""
        stored = await self._store.async_load()
        self._energy.load_dict(stored)
        # Existing config entries (upgrades / reloads) with no successful import yet
        # get a full on-device history backfill — same path as a brand-new device.
        if self._needs_full_backfill():
            _LOGGER.info(
                "%s: no imported energy history yet; will backfill from plug on connect",
                self.mac,
            )
        elif self._energy.pending_wh:
            _LOGGER.info(
                "%s: restored %s pending hour estimate(s) (%.3f Wh) awaiting 0x0A import",
                self.mac,
                len(self._energy.pending_wh),
                self._energy.pending_total_wh,
            )
        self._unsub_ble = bluetooth.async_register_callback(
            self.hass,
            self._async_ble_device_updated,
            {"address": self._address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

    async def _async_persist_energy(self) -> None:
        await self._store.async_save(self._energy.to_dict())

    def _needs_full_backfill(self) -> bool:
        """True when this entry has never successfully imported plug history."""
        return not self._energy.baseline.last_imported_start

    async def async_shutdown(self) -> None:
        """Unregister callbacks and disconnect cleanly."""
        if self._history_task and not self._history_task.done():
            self._history_task.cancel()
        if self._unsub_ble is not None:
            self._unsub_ble()
            self._unsub_ble = None

        async with self._lock:
            await self._drop_client()

    @callback
    def _async_ble_device_updated(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Request a refresh when the plug is seen again while disconnected."""
        self._cached_ble_device = service_info.device
        if self._client is not None and self._client.is_connected:
            return
        _LOGGER.debug(
            "%s: advertisement seen while disconnected (change=%s), requesting refresh",
            self.mac,
            change,
        )
        self.hass.async_create_task(self.async_request_refresh())

    def _schedule_history(self, *, reason: str, delay: float | None = None) -> None:
        if self._history_task and not self._history_task.done():
            return
        # Never imported → always treat as full backfill (existing entries after upgrade too).
        if self._needs_full_backfill() and reason in ("startup", "reconnect"):
            reason = "backfill"
        if delay is None:
            delay = float((self._stagger % 15) + 1)
        _LOGGER.debug("%s: scheduling history (%s) in %.1fs", self.mac, reason, delay)

        async def _runner() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                await self._async_run_history(reason=reason)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("%s: history task (%s) failed", self.mac, reason)

        self._history_task = self.hass.async_create_task(_runner())

    def _schedule_post_hour_poll(self, now: datetime) -> None:
        """Queue a 0x0A fetch ~90s after the hour (+ per-device stagger)."""
        seconds_into_hour = now.minute * 60 + now.second + now.microsecond / 1_000_000
        target = HISTORY_HOUR_POLL_AFTER.total_seconds() + (self._stagger % 15)
        delay = max(0.0, target - seconds_into_hour)
        self._schedule_history(reason="hourly", delay=delay)

    async def _async_run_history(self, *, reason: str) -> None:
        """Fetch history buffers needed for the gap, stitch, import, persist.

        ``backfill`` / first ``startup`` with no ``last_imported_start`` pulls month+day+hour
        for any already-configured plug that never got a successful import — not only
        brand-new config entries.
        """
        now = dt_util.now()
        baseline = self._energy.baseline
        full_backfill = reason == "backfill" or self._needs_full_backfill()
        need_month = True
        need_day = True
        need_hour = True

        if reason == "hourly":
            need_month = False
            need_day = False
        elif reason == "daily":
            need_month = False
        elif full_backfill:
            need_month = need_day = need_hour = True
        elif reason == "startup" and baseline.last_imported_start:
            # Incremental after a prior successful import: decide from gap size.
            last = dt_util.parse_datetime(baseline.last_imported_start)
            if last is not None:
                gap = now - dt_util.as_local(last)
                need_hour = True
                need_day = gap > HISTORY_GAP_USE_DAY
                need_month = gap > HISTORY_GAP_USE_MONTH
        elif reason == "reconnect" and baseline.last_hour_poll:
            last = dt_util.parse_datetime(baseline.last_hour_poll)
            if last is not None:
                gap = now - dt_util.as_local(last)
                need_day = gap > HISTORY_GAP_USE_DAY
                need_month = gap > HISTORY_GAP_USE_MONTH

        hourly: tuple[int, ...] | None = None
        daily: tuple[int, ...] | None = None
        monthly: tuple[int, ...] | None = None

        # Order: month → day → hour (as specified).
        if need_month:
            monthly_payload = await self._async_history_command(Command.CONSUMPTION_MONTH, HistoryKind.MONTH)
            if monthly_payload:
                monthly = monthly_payload.values_wh
                self._energy.last_raw_frames["month"] = monthly_payload.raw_hex
                self._energy.last_parsed["month"] = list(monthly)
                baseline.last_month_poll = now.isoformat()

        if need_day:
            daily_payload = await self._async_history_command(Command.CONSUMPTION_DAY, HistoryKind.DAY)
            if daily_payload:
                daily = daily_payload.values_wh
                self._energy.last_raw_frames["day"] = daily_payload.raw_hex
                self._energy.last_parsed["day"] = list(daily)
                baseline.last_day_poll = now.isoformat()

        if need_hour:
            hourly_payload = await self._async_history_command(Command.CONSUMPTION_HOUR, HistoryKind.HOUR)
            if hourly_payload:
                hourly = hourly_payload.values_wh
                self._energy.last_raw_frames["hour"] = hourly_payload.raw_hex
                self._energy.last_parsed["hour"] = list(hourly)
                baseline.last_hour_poll = now.isoformat()

        if not any((hourly, daily, monthly)):
            _LOGGER.warning("%s: history fetch returned no buffers (%s)", self.mac, reason)
            return

        # For incremental hour-only updates, stitch just hourly against empty coarser sets
        # but still filter by last_imported_start.
        if reason == "hourly" and hourly is not None:
            periods = stitch_history(hourly, None, None, now=now)
        elif reason == "daily" and daily is not None:
            periods = stitch_history(hourly, daily, None, now=now)
        else:
            periods = stitch_history(hourly, daily, monthly, now=now)

        # Full backfill ignores last_imported_start so a failed prior attempt can retry.
        import_cursor = None if full_backfill else baseline.last_imported_start
        periods = filter_new_periods(periods, import_cursor)
        if not periods:
            _LOGGER.debug("%s: no new history periods to import", self.mac)
            await self._async_persist_energy()
            return

        prior_wh = 0.0 if full_backfill else baseline.cumulative_wh
        incremental_wh = float(sum(p.wh for p in periods))
        new_total = self._energy.apply_non_decreasing(prior_wh + incremental_wh)

        first, last, _ = await async_import_energy_periods_with_base(
            self.hass,
            mac=self.mac,
            name=self._device_name or DEVICE_NAME,
            periods=periods,
            base_wh=prior_wh,
        )
        baseline.cumulative_wh = new_total
        if last is not None:
            baseline.last_imported_start = last.isoformat()
        self._energy.last_import_range = {
            "from": first.isoformat() if first else None,
            "to": last.isoformat() if last else None,
            "periods": len(periods),
        }
        # Device hour values replace matching pending estimates — never both.
        cleared = self._energy.clear_pending_for_periods(periods)
        self._energy.debug_snapshot(
            "import",
            prefix=f"{self.mac}: ",
        )
        if cleared:
            _LOGGER.debug("%s: cleared pending hours after import: %s", self.mac, cleared)
        await self._async_persist_energy()

        if self._latest_data is not None:
            self._latest_data = replace(
                self._latest_data,
                consumed_energy=self._energy.publish_kwh(),
            )
            self.async_set_updated_data(self._latest_data)

    async def _async_update_data(self) -> VoltcraftData | None:
        """Fetch live MEASURE data; schedule periodic history as needed."""
        await self._async_write_command(Command.MEASURE.build_payload())
        self._maybe_schedule_periodic_history()
        return self._latest_data

    def _maybe_schedule_periodic_history(self) -> None:
        now = dt_util.now()
        baseline = self._energy.baseline
        # Stagger by minutes derived from MAC so plugs don't align.
        minute = (now.minute + self._stagger) % 60
        seconds_into_hour = now.minute * 60 + now.second
        hour_poll_at = int(HISTORY_HOUR_POLL_AFTER.total_seconds()) + (self._stagger % 15)

        def _due(last_iso: str | None, interval: timedelta) -> bool:
            if not last_iso:
                return True
            last = dt_util.parse_datetime(last_iso)
            if last is None:
                return True
            return now - dt_util.as_local(last) >= interval

        # Prefer ~90s-past-hour window; rollover also schedules explicitly.
        if (
            hour_poll_at <= seconds_into_hour < hour_poll_at + 15
            and _due(baseline.last_hour_poll, HISTORY_HOUR_INTERVAL)
        ):
            self._schedule_history(reason="hourly", delay=0)
        elif minute == (15 + self._stagger) % 60 and _due(baseline.last_day_poll, HISTORY_DAY_INTERVAL):
            self._schedule_history(reason="daily")
        elif minute == (30 + self._stagger) % 60 and _due(baseline.last_month_poll, HISTORY_MONTH_INTERVAL):
            self._schedule_history(reason="startup")

    async def _handle_notify(self, sender: BleakGATTCharacteristic, data: bytearray) -> None:
        """Handle notifications from the device (possibly fragmented)."""
        _LOGGER.debug("%s: Received notification: %s", self.mac, data.hex())
        for frame in self._frame_buffer.feed(data):
            payload = NotifyPayload.from_payload(frame)
            match payload:
                case MeasureNotifyPayload():
                    now = dt_util.now()
                    power_w = payload.power / 1000.0
                    finished = self._energy.add_power_sample(power_w, now)
                    if finished:
                        self._energy.debug_snapshot("rollover", prefix=f"{self.mac}: ")
                        self.hass.async_create_task(self._async_persist_energy())
                        self._schedule_post_hour_poll(now)
                    self._latest_data = VoltcraftData.from_payload(
                        payload,
                        consumed_energy_kwh=self._energy.publish_kwh(),
                    )
                    self.async_set_updated_data(self._latest_data)

                case ConsumptionHistoryNotifyPayload() as history:
                    if (
                        self._pending_history is not None
                        and not self._pending_history.done()
                        and (self._pending_history_kind is None or history.kind is self._pending_history_kind)
                    ):
                        self._pending_history.set_result(history)

                case SwitchNotifyPayload():
                    self.hass.create_task(self.async_request_refresh())

                case DateTimeNotifyPayload():
                    _LOGGER.debug("%s: datetime response success=%s", self.mac, payload.success)

                case None:
                    _LOGGER.warning("%s: Unknown payload received: %s", self.mac, frame.hex())

    async def async_send_switch_command(self, mode: SwitchModes) -> None:
        """Send a switch command to the device."""
        try:
            await self._async_write_command(mode.build_payload())
        except UpdateFailed as err:
            _LOGGER.error("Failed to send switch command: %s", err)
            raise

    async def async_sync_clock_if_needed(self) -> None:
        """Best-effort: push HA time to the plug and warn on repeated skew (unverified)."""
        # We cannot read the plug clock without a dedicated query in this protocol set.
        # Pushing SET_DATETIME keeps history buckets aligned; warn once per session style.
        if self._energy.baseline.clock_skew_warned:
            return
        try:
            await self._async_write_command(build_set_datetime_payload(dt_util.now()))
            _LOGGER.debug("%s: sent SET_DATETIME to align plug clock with HA", self.mac)
        except UpdateFailed as err:
            _LOGGER.debug("%s: SET_DATETIME failed: %s", self.mac, err)
        # Without a read-back we cannot measure skew; document as unverified.
        _LOGGER.warning(
            "%s: plug clock cannot be read back (no get-time command in use); "
            "SET_DATETIME was sent. Compare history timestamps with the Android app "
            "(skew threshold would be %ss if readable).",
            self.mac,
            CLOCK_SKEW_WARN_SECONDS,
        )
        self._energy.baseline.clock_skew_warned = True
        await self._async_persist_energy()
