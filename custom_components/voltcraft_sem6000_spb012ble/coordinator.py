from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass

from bleak import BleakClient, BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo, format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import COMMAND_UUID, DEVICE_NAME, DOMAIN, NOTIFY_UUID, SCAN_INTERVAL
from .protocol import (
    Command,
    MeasureNotifyPayload,
    NotifyPayload,
    SwitchModes,
    SwitchNotifyPayload,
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
    consumed_energy: float  # kWh (converted from Wh)

    @staticmethod
    def from_payload(payload: MeasureNotifyPayload) -> VoltcraftData:
        power = payload.power / 1000.0  # mW to W
        voltage = float(payload.voltage)
        current = payload.current / 1000.0  # mA to A

        # Power factor - calculate from P / (V * I)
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
            consumed_energy=payload.consumed_energy / 1000.0,  # Wh to kWh
        )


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

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, self.mac)},
            identifiers={(DOMAIN, self.mac)},
            name=self._device_name or DEVICE_NAME,
        )

    def _resolve_device(self) -> BLEDevice | None:
        """Resolve the current BLEDevice via whichever adapter/proxy sees it."""
        # History lookups are case-sensitive and store addresses in uppercase.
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

    async def _drop_client(self) -> None:
        """Disconnect and clear the client, ignoring teardown errors."""
        client, self._client = self._client, None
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
        return client

    async def _async_write_command(self, payload: bytes) -> None:
        """Write a GATT command, reconnecting as needed and dropping the client on failure."""
        async with self._lock:
            try:
                client = await self._ensure_connected()
                await client.write_gatt_char(COMMAND_UUID, payload)
            except UpdateFailed:
                raise
            except (BleakError, TimeoutError) as err:
                await self._drop_client()
                raise UpdateFailed(f"Failed to send command to {self.mac}: {err}") from err

    async def async_setup(self) -> None:
        """Register advertisement callbacks used to speed up recovery after a drop."""
        self._unsub_ble = bluetooth.async_register_callback(
            self.hass,
            self._async_ble_device_updated,
            {"address": self._address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

    async def async_shutdown(self) -> None:
        """Unregister callbacks and disconnect cleanly."""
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

    async def _async_update_data(self) -> VoltcraftData | None:
        """Fetch data from the device.

        This sends a measure command and returns the latest data.
        The actual data update happens asynchronously via a notification handler.
        """
        await self._async_write_command(Command.MEASURE.build_payload())
        return self._latest_data

    async def _handle_notify(self, sender: BleakGATTCharacteristic, data: bytearray) -> None:
        """Handle notifications from the device."""
        _LOGGER.debug("Received notification: %s", data.hex())
        payload = NotifyPayload.from_payload(data)

        match payload:
            case MeasureNotifyPayload():
                self._latest_data = VoltcraftData.from_payload(payload)
                self.async_set_updated_data(self._latest_data)

            case SwitchNotifyPayload():
                # Switch state changed, trigger immediate measure to update data
                self.hass.create_task(self.async_request_refresh())

            case None:
                _LOGGER.warning("Unknown payload received: %s", data.hex())

    async def async_send_switch_command(self, mode: SwitchModes) -> None:
        """Send a switch command to the device."""
        try:
            await self._async_write_command(mode.build_payload())
        except UpdateFailed as err:
            _LOGGER.error("Failed to send switch command: %s", err)
            raise
