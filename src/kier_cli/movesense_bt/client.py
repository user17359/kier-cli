"""BLE client lifecycle helpers (connect / disconnect / reconnect).

This is the only module that imports bleak, and callers import it lazily so
the rest of the CLI works on machines without the bleak dependency.
"""

from __future__ import annotations

import asyncio

from bleak import BleakClient, BleakError

RECONNECT_ATTEMPTS = 5
RECONNECT_DELAY = 2.0
CONNECT_TIMEOUT = 10.0  # seconds; bounds how long a connect attempt may hang

# Standard Device Information Service characteristics (best-effort metadata).
FIRMWARE_REVISION_UUID = "00002a26-0000-1000-8000-00805f9b34fb"
MODEL_NUMBER_UUID = "00002a24-0000-1000-8000-00805f9b34fb"


async def read_firmware(client) -> str | None:
    """Best-effort read of the firmware revision string; None if unsupported."""
    try:
        raw = await client.read_gatt_char(FIRMWARE_REVISION_UUID)
        return bytes(raw).decode("utf-8", "replace").strip() or None
    except Exception:
        return None


async def connect(address: str, disconnected_callback=None) -> BleakClient:
    """Connect to a peripheral and return the connected client."""
    client = BleakClient(
        address, disconnected_callback=disconnected_callback, timeout=CONNECT_TIMEOUT
    )
    await client.connect()
    return client


async def disconnect(client) -> None:
    try:
        await client.disconnect()
    except Exception:
        pass  # already disconnected


async def reconnect(client, resubscribe, on_status=None) -> bool:
    """Try to reconnect a dropped client and re-run ``resubscribe(client)``.

    ``resubscribe`` must re-establish the notifications on the same connection
    object that owns the data storage, so no samples are lost to a fresh,
    empty subscription set. Returns True on success.
    """
    for attempt in range(1, RECONNECT_ATTEMPTS + 1):
        if on_status:
            on_status(f"reconnecting ({attempt}/{RECONNECT_ATTEMPTS})")
        try:
            await client.connect()
            await resubscribe(client)
            if on_status:
                on_status("streaming")
            return True
        except (BleakError, Exception) as e:  # noqa: BLE001 - keep retrying on any BLE failure
            if attempt < RECONNECT_ATTEMPTS:
                await asyncio.sleep(RECONNECT_DELAY)
    return False
