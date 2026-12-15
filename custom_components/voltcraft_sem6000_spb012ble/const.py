from datetime import timedelta

DOMAIN = "voltcraft_sem6000_spb012ble"
DEVICE_NAME = "Voltcraft SEM6000 / spb012ble"

SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
COMMAND_UUID = "0000fff3-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000fff4-0000-1000-8000-00805f9b34fb"

# Polling interval for live MEASURE updates
SCAN_INTERVAL = timedelta(seconds=5)

# History polling
HISTORY_RESPONSE_TIMEOUT = timedelta(seconds=20)
HISTORY_HOUR_INTERVAL = timedelta(hours=1)
HISTORY_DAY_INTERVAL = timedelta(days=1)
HISTORY_MONTH_INTERVAL = timedelta(days=28)
# Poll 0x0A ~90s after each full hour so the finished hour is closed on-device.
HISTORY_HOUR_POLL_AFTER = timedelta(seconds=90)
HISTORY_GAP_USE_DAY = timedelta(hours=23)
HISTORY_GAP_USE_MONTH = timedelta(days=30)
CLOCK_SKEW_WARN_SECONDS = 5 * 60
