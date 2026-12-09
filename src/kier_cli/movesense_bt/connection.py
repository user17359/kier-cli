"""Per-sensor subscription management for a Movesense BLE connection.

One :class:`MovesenseConnection` instance owns the subscriptions and the data
storage of a single sensor, so several sensors can stream concurrently without
sharing state. UUIDs are written out in full so this module does not need
bleak at import time (useful for tests and for running the CLI's non-BLE
commands on machines without the bleak dependency).
"""

from __future__ import annotations

from kier_cli.movesense_bt.notification_handlers import NotificationHandler
from kier_cli.movesense_bt.utils.data_view import DataView
from kier_cli.movesense_bt.translations import probing_to_diff

# normalize_uuid_16(0x2BDD) etc. written out in full
ECG_VOLTAGE_UUID = "00002bdd-0000-1000-8000-00805f9b34fb"
ECG_PROBING_UUID = "00002be3-0000-1000-8000-00805f9b34fb"
MOVEMENT_UUID = "00002be2-0000-1000-8000-00805f9b34fb"
MOVEMENT_PROBING_UUID = "00002be4-0000-1000-8000-00805f9b34fb"
HR_UUID = "00002a37-0000-1000-8000-00805f9b34fb"

# Versioned description of the BLE contract these recordings use. Stored in
# each recording's metadata.json so analysis code knows which characteristic
# layout the CSVs were produced from.
BLE_PROTOCOL = {
    "name": "movesense-ble-ecg-firmware",
    "api_version": 1,
    "characteristics": {
        "ecg_voltage": ECG_VOLTAGE_UUID,
        "ecg_probing": ECG_PROBING_UUID,
        "imu": MOVEMENT_UUID,
        "imu_probing": MOVEMENT_PROBING_UUID,
        "hr": HR_UUID,
    },
}

UNIT_HEADERS = {
    "ecg": ["Timestamp", "Value"],
    "hr": ["Timestamp", "HR", "RR"],
    "imu": [
        "Timestamp", "AccX", "AccY", "AccZ",
        "GyroX", "GyroY", "GyroZ", "MagX", "MagY", "MagZ",
    ],
}

# The IMU characteristic always delivers acc+gyro+mag in one packet; channels
# only control which of them are written to the CSV.
IMU_CHANNELS = ("acc", "gyro", "mag")


def imu_column_indices(channels: list[str]) -> tuple[list[str], list[int]]:
    """Map selected IMU channels to (header labels, row column indices)."""
    headers = ["Timestamp"]
    indices = [0]
    for ch in IMU_CHANNELS:
        if ch in channels:
            base = 1 + IMU_CHANNELS.index(ch) * 3
            headers += [f"{ch.capitalize()}{axis}" for axis in ("X", "Y", "Z")]
            indices += [base, base + 1, base + 2]
    return headers, indices


class MovesenseConnection:
    """Subscriptions and parsed data for a single sensor."""

    encoded_name = "Movesense"

    def __init__(self, name: str = ""):
        self.name = name
        self.notification_handler = NotificationHandler()
        self.subscriptions: list[str] = []
        self.units: list[dict] = []
        self.data_storage: dict[str, list] = {}

    def get_df_header(self, unit: str) -> list[str]:
        if unit not in UNIT_HEADERS:
            raise ValueError(f"Unknown unit '{unit}'")
        return UNIT_HEADERS[unit]

    def sample_count(self) -> int:
        return sum(len(values) for values in self.data_storage.values())

    def prepare(self, units: list[dict]) -> None:
        """Initialize unit list and data storage without touching the client."""
        self.units = units
        self.data_storage = {unit["name"]: [] for unit in units}
        self.notification_handler.reset_timestamps()

    async def subscribe(self, client, units: list[dict]) -> None:
        """Configure probing rates and start notifications for all units."""
        self.prepare(units)
        await self._subscribe_all(client)

    async def resubscribe(self, client) -> None:
        """Re-start notifications after a reconnect.

        Data storage and the timestamp base are kept on purpose: the sensor
        clock keeps running while BLE drops, so previously collected samples
        stay on the same timeline.
        """
        self.subscriptions.clear()
        await self._subscribe_all(client)

    async def _subscribe_all(self, client) -> None:
        for unit in self.units:
            await self._subscribe_unit(client, unit)

    async def _subscribe_unit(self, client, unit: dict) -> None:
        name = unit["name"]

        if name == "ecg":
            await self._set_probing(client, ECG_PROBING_UUID, unit["probing"])
            diff = await self._read_diff(client, ECG_PROBING_UUID)

            async def ecg_handler(_, data, diff=diff):
                d = DataView(data)
                await self.notification_handler.notification_handler_ecg(
                    _, d, self.data_storage["ecg"], diff
                )

            await client.start_notify(ECG_VOLTAGE_UUID, ecg_handler)
            self.subscriptions.append(ECG_VOLTAGE_UUID)

        elif name == "hr":
            async def hr_handler(_, data):
                d = DataView(data)
                await self.notification_handler.notification_handler_hr(
                    _, d, self.data_storage["hr"]
                )

            await client.start_notify(HR_UUID, hr_handler)
            self.subscriptions.append(HR_UUID)

        elif name == "imu":
            await self._set_probing(client, MOVEMENT_PROBING_UUID, unit["probing"])
            diff = await self._read_diff(client, MOVEMENT_PROBING_UUID)

            async def imu_handler(_, data, diff=diff):
                d = DataView(data)
                await self.notification_handler.notification_handler_imu(
                    _, d, self.data_storage["imu"], diff
                )

            await client.start_notify(MOVEMENT_UUID, imu_handler)
            self.subscriptions.append(MOVEMENT_UUID)

        else:
            raise ValueError(f"Unknown unit '{name}'")

    async def _set_probing(self, client, probing_uuid: str, rate: str) -> None:
        if rate not in probing_to_diff:
            raise ValueError(
                f"Unknown probing rate '{rate}', expected one of {sorted(probing_to_diff)}"
            )
        await client.write_gatt_char(probing_uuid, probing_to_diff[rate])

    @staticmethod
    async def _read_diff(client, probing_uuid: str) -> int:
        return int.from_bytes(
            (await client.read_gatt_char(probing_uuid))[:1], byteorder="little"
        )

    async def unsubscribe(self, client) -> None:
        """Stop all active notifications."""
        for sub in self.subscriptions:
            try:
                await client.stop_notify(sub)
            except Exception:
                pass  # device may already be gone
        self.subscriptions.clear()
