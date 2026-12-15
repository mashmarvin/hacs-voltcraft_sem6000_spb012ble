# Voltcraft SEM6000 / SPB012BLE Integration for Home Assistant

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/custom-components/hacs)

A Home Assistant custom component integration for **Voltcraft SEM6000** and **SPB012BLE** Bluetooth Low Energy (BLE) smart power plugs.

## Currently Supported

- Turn outlet on/off
- Monitor outlet state (on/off)
- Automatic discovery (with tightened BLE matching)
- Automatic reconnect after BLE drops (including ESPHome Bluetooth proxies)
- Real-time sensor monitoring (updated every 5 seconds):
  - Power consumption (Watts)
  - Voltage (Volts)
  - Current (Amperes)
  - Frequency (Hz)
  - Power factor (0.0-1.0)
- **Total Energy** from the plug’s on-device history (hourly / daily / monthly), with backfill into the Energy dashboard

## Missing Capabilities

The device supports additional features (commands), which I don't plan to support (but PRs are welcome!):
- Schedule power on/off (use Home Assistant automations instead)
- Get/set device name
- Set the power limit (called Power Protection in the app)
- Password protection
- Calibration
- Firmware update

## Requirements

### Hardware

- A Bluetooth adapter for your Home Assistant, and/or one or more [ESPHome Bluetooth proxies](https://esphome.io/components/bluetooth_proxy.html)
- Voltcraft SEM6000 or SPB012BLE smart power plug

### Software

- Home Assistant
- Bluetooth integration enabled
- HACS (Recommended)

## Installation

### HACS Installation (Recommended)

1. Open HACS in your Home Assistant instance
2. Click on **Integrations**
3. Click the three dots in the top right corner and select **Custom repositories**
4. Add this repository URL: `https://github.com/mashmarvin/hacs-voltcraft_sem6000_spb012ble`
5. Select **Integration** as the category
6. Click **Add**
7. Find "Voltcraft SEM6000 / SPB012BLE" in the integration list and click **Download**
8. Restart Home Assistant

### Manual Installation

1. Download the latest release from this repository
2. Copy the `custom_components/voltcraft_sem6000_spb012ble` directory to your Home Assistant's `custom_components` directory:
   ```
   <config_directory>/custom_components/voltcraft_sem6000_spb012ble/
   ```
   If the `custom_components` directory doesn't exist, create it first.
3. Restart Home Assistant

## Configuration

### Device Discovery

Home Assistant can automatically discover Voltcraft SEM6000 and SPB012BLE plugs via Bluetooth. Discovery is intentionally strict so unrelated BLE devices that also use the common `FFF0` service UUID are not offered.

A device is accepted when it is connectable, advertises service UUID `0000fff0-0000-1000-8000-00805f9b34fb`, and matches at least one of:

- Local name starting with **Voltcraft** (default on most units)
- Local name starting with **Volcraft** (misspelling seen on some SEM6000 SE / SPB012BLE units)
- Manufacturer data company ID `0` whose first 6 bytes are the BLE MAC address reversed (covers plugs renamed in the official app)

Make sure:

- Bluetooth integration is enabled
- The device is powered on
- The device is within range of your Home Assistant host or a Bluetooth proxy

If the device is found, it will appear under **Settings → Devices & Services**, where you can configure it.

### Setup via UI

1. Ensure your Voltcraft SEM6000 / SPB012BLE device is powered on and within Bluetooth range
2. In Home Assistant, go to **Settings** → **Devices & Services**
3. Click **+ Add Integration**
4. Search for "Voltcraft SEM6000 / SPB012BLE"
5. Select your device from the list of discovered Bluetooth devices
6. Confirm the device selection
7. The integration will create a switch entity and sensors for your power plug

### Connection recovery

The integration does not keep a dead BLE client forever. If the link drops (proxy reboot, Wi-Fi hiccup, weak signal, plug power cycle), entities go unavailable and the next poll reconnects through whichever adapter or proxy currently sees the plug. When an advertisement is seen while disconnected, a refresh is requested so recovery does not always wait for the full poll interval.

## Entities

Once configured, the integration creates the following entities:

### Switch Entity

- **Entity ID**: `switch.[device_mac_address]`
- **Device Class**: Outlet
- **Attributes**:
  - `is_on`: Current state of the outlet (true/false)
- **Services**:
  - `switch.turn_on`: Turn the outlet on
  - `switch.turn_off`: Turn the outlet off
  - `switch.toggle`: Toggle the outlet state

### Sensor Entities

All sensor values are updated every 5 seconds:

- **Power** (`sensor.[device_mac_address]_power`)
  - Current power consumption in Watts (W)
  - Device Class: Power
  - State Class: Measurement

- **Voltage** (`sensor.[device_mac_address]_voltage`)
  - Line voltage in Volts (V)
  - Device Class: Voltage
  - State Class: Measurement

- **Current** (`sensor.[device_mac_address]_current`)
  - Current draw in Amperes (A)
  - Device Class: Current
  - State Class: Measurement

- **Frequency** (`sensor.[device_mac_address]_frequency`)
  - Line frequency in Hertz (Hz)
  - Device Class: Frequency
  - State Class: Measurement

- **Power Factor** (`sensor.[device_mac_address]_power_factor`)
  - Power factor (0.0-1.0, dimensionless)
  - Device Class: Power Factor
  - State Class: Measurement

- **Total Energy** (`sensor.[device_mac_address]_energy`)
  - Cumulative energy from on-device history + a live estimate for the incomplete current hour
  - Device Class: Energy, State Class: Total Increasing
  - The live MEASURE “energy” field is frozen on hardware v3 and is **not** used for this sensor

### Total Energy and the Energy dashboard

History is imported as an **external statistic** (Home Assistant cannot attach external stats to a device registry entry). Each plug is labeled uniquely, for example:

`Voltcraft (A3:00:00:00:14:4E) on-device history`

Statistic id: `voltcraft_sem6000_spb012ble:total_energy_<macwithoutcolons>`

In **Settings → Dashboards → Energy**, pick the **on-device history** source for that MAC — not the live `Total Energy` entity (which has no long backfill). Daily and monthly values cannot be split into hours, so each is stored as one sample at the period start (documented approximation). The entity state is for Lovelace and never decreases.

## Enable Debug Logging

To enable debug logging for troubleshooting, add the following to your `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.voltcraft_sem6000_spb012ble: debug
    bleak_retry_connector: debug
    homeassistant.components.bluetooth: debug
```

Then restart Home Assistant. Download logs from **Settings → System → Logs** without editing hex lines.

### Total Energy verification checklist

1. Enable debug logging and restart. Wait for the first full history cycle on each plug (`Sent:` / history parse lines).
2. Open the integration diagnostics and compare the last 23 h / last days with the Android app.
3. Check whether the newest slot in each history response looks like the incomplete current hour/day/month.
4. Restart HA twice. Total Energy must not drop or jump.
5. Disable a proxy config entry, reconnect, and confirm history resumes without double-counting.
6. In **Developer Tools → Statistics**, check for repair issues. Confirm the Energy dashboard shows backfilled data from the external statistic.

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request or open an issue for:
- Bug reports
- Feature requests
- Protocol improvements
- Code enhancements

## Credits

- Forked from [Anty0/homeassistant-voltcraft_sem6000_spb012ble-integration](https://github.com/Anty0/homeassistant-voltcraft_sem6000_spb012ble-integration)
- Protocol reverse-engineered by monitoring the official Android app and ravaging through other public repositories
- Inspiration taken from [here](https://codeberg.org/ldb/spb012ble) and [here](https://gitlab.youmi-lausanne.ch/amasson/hass-voltcraft-sem6000)

## License

This project is licensed under the MIT License—see the LICENSE file for details.

## Disclaimer

This is an unofficial integration and is not affiliated with or endorsed by Voltcraft or the device manufacturers. Use at your own risk.
