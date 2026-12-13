"""Async meter clients built on the blocking links and on bleak for the TC66C BLE interface."""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Final

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak_retry_connector import (
    BLEAK_RETRY_EXCEPTIONS,
    BleakClientWithServiceCache,
    close_stale_connections_by_address,
    establish_connection,
)

from .errors import FrameError, TransportError
from .links import StreamLink
from .tc import RESPONSE_LENGTH, TcCommand, TcReading, parse_response
from .um import FRAME_LENGTH, UmCommand, UmReading, find_frame_start, parse_frame

_LOGGER = logging.getLogger(__name__)

RESPONSE_TIMEOUT: Final = 5.0
# Seen live: at -80 dBm one UM34C frame over RFCOMM took 4.2 s to arrive.
UM_RESPONSE_TIMEOUT: Final = 12.0
# The UM firmware ignores a poll that arrives too soon after another command.
UM_COMMAND_SETTLE: Final = 0.2

# (write, notify) characteristic pairs: older TC66C modules, then hardware/firmware 1.15.
TC_BLE_CHARACTERISTICS: Final = (
    ("0000ffe9-0000-1000-8000-00805f9b34fb", "0000ffe4-0000-1000-8000-00805f9b34fb"),
    ("0000ffe2-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb"),
)


class _StreamMeter:
    """Serialises every exchange on one blocking link and runs it in a worker thread."""

    def __init__(self, link: StreamLink) -> None:
        self._link = link
        self._lock = asyncio.Lock()

    async def _run[T](self, job: Callable[[], T]) -> T:
        async with self._lock:
            worker = asyncio.create_task(asyncio.to_thread(self._with_link, job))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # The thread cannot be interrupted; hold the lock until it is done with the
                # link so nothing else touches the link concurrently.
                await asyncio.wait({worker})
                if not worker.cancelled() and (error := worker.exception()) is not None:
                    # Retrieved so asyncio does not log "exception was never retrieved".
                    _LOGGER.debug("Exchange cancelled; the worker then failed: %s", error)
                # The exchange stopped half way; start the next one on a fresh link.
                await asyncio.shield(asyncio.to_thread(self._link.close))
                raise
            except TransportError:
                await asyncio.to_thread(self._link.close)
                raise

    def _with_link[T](self, job: Callable[[], T]) -> T:
        self._link.open()
        return job()

    async def close(self) -> None:
        """Disconnect once any running exchange has finished."""
        async with self._lock:
            await asyncio.to_thread(self._link.close)


class UmMeter(_StreamMeter):
    """UM24C/UM25C/UM34C over RFCOMM or a serial port."""

    async def read(self) -> UmReading:
        """Poll one frame."""
        return await self._run(self._read_blocking)

    async def send(self, command: bytes) -> None:
        """Send a command byte; the meter does not acknowledge it."""
        await self._run(lambda: self._send_blocking(command))

    def _send_blocking(self, command: bytes) -> None:
        self._link.write(command)
        time.sleep(UM_COMMAND_SETTLE)

    def _read_blocking(self) -> UmReading:
        self._link.discard_input()
        self._link.write(UmCommand.REQUEST_DATA)
        buffer = bytearray()
        deadline = time.monotonic() + UM_RESPONSE_TIMEOUT
        while True:
            # Scan what is already held before blocking on the link for more.
            start = find_frame_start(buffer)
            if start >= 0 and len(buffer) - start >= FRAME_LENGTH:
                try:
                    return parse_frame(buffer[start : start + FRAME_LENGTH])
                except FrameError as err:
                    _LOGGER.debug("Skipping a corrupted UM frame: %s", err)
                    del buffer[: start + 1]
                    continue
            if time.monotonic() >= deadline:
                break
            if start < 0:
                del buffer[:-1]
            buffer += self._link.read(FRAME_LENGTH)
        msg = f"No complete UM frame within {UM_RESPONSE_TIMEOUT:.0f} s ({len(buffer)} bytes received)"
        raise TransportError(msg)


class TcSerialMeter(_StreamMeter):
    """TC66/TC66C over its USB serial port."""

    async def read(self) -> TcReading:
        """Poll one response."""
        return await self._run(self._read_blocking)

    async def send(self, command: TcCommand) -> None:
        """Send a page or rotate command."""
        await self._run(lambda: self._link.write(command.serial_bytes()))

    def _read_blocking(self) -> TcReading:
        self._link.discard_input()
        self._link.write(TcCommand.GET_VALUES.serial_bytes())
        buffer = bytearray()
        deadline = time.monotonic() + RESPONSE_TIMEOUT
        while len(buffer) < RESPONSE_LENGTH and time.monotonic() < deadline:
            buffer += self._link.read(RESPONSE_LENGTH - len(buffer))
        if len(buffer) < RESPONSE_LENGTH:
            msg = f"TC66 sent {len(buffer)} of {RESPONSE_LENGTH} bytes"
            raise TransportError(msg)
        return parse_response(buffer)


class TcBleMeter:
    """TC66C over Bluetooth Low Energy, holding the connection open between polls."""

    def __init__(self, device_lookup: Callable[[], BLEDevice | None], name: str) -> None:
        """Take a callable that returns the current BLEDevice, or None when out of range."""
        self._device_lookup = device_lookup
        self._name = name
        self._lock = asyncio.Lock()
        self._client: BleakClient | None = None
        self._stale_closed = False
        self._write_char = ""
        self._write_response = True
        self._buffer = bytearray()
        self._complete = asyncio.Event()

    async def read(self) -> TcReading:
        """Request and reassemble one 192-byte response from notifications."""
        async with self._lock:
            client = await self._connect()
            self._buffer.clear()
            self._complete.clear()
            await self._write(client, TcCommand.GET_VALUES)
            try:
                async with asyncio.timeout(RESPONSE_TIMEOUT):
                    await self._complete.wait()
            except TimeoutError as err:
                # A silent link is usually half dead; start over with a fresh connection.
                await self._disconnect()
                msg = f"TC66C sent {len(self._buffer)} of {RESPONSE_LENGTH} bytes"
                raise TransportError(msg) from err
            return parse_response(self._buffer[:RESPONSE_LENGTH])

    async def send(self, command: TcCommand) -> None:
        """Send a page or rotate command."""
        async with self._lock:
            await self._write(await self._connect(), command)

    async def close(self) -> None:
        """Disconnect."""
        async with self._lock:
            await self._disconnect()

    async def _write(self, client: BleakClient, command: TcCommand) -> None:
        try:
            await client.write_gatt_char(
                self._write_char, command.ble_bytes(), response=self._write_response
            )
        except BLEAK_RETRY_EXCEPTIONS as err:
            await self._disconnect()
            msg = f"BLE write to {self._name} failed: {err}"
            raise TransportError(msg) from err

    async def _connect(self) -> BleakClient:
        if self._client is not None and self._client.is_connected:
            return self._client
        device = self._device_lookup()
        if device is None:
            msg = f"{self._name} is not in range of any connectable Bluetooth adapter or proxy"
            raise TransportError(msg)
        if not self._stale_closed:
            # A connection left over from before a restart blocks new ones on BlueZ.
            await close_stale_connections_by_address(device.address)
            self._stale_closed = True
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                self._name,
                disconnected_callback=self._on_disconnect,
                max_attempts=3,
            )
        except BLEAK_RETRY_EXCEPTIONS as err:
            msg = f"Could not connect to {self._name}: {err}"
            raise TransportError(msg) from err
        try:
            await self._subscribe(client)
        except BaseException as err:
            # Includes cancellation: never leave a connected client nobody references.
            await _quiet_disconnect(client, self._name)
            if isinstance(err, BLEAK_RETRY_EXCEPTIONS):
                msg = f"Could not subscribe to {self._name}: {err}"
                raise TransportError(msg) from err
            raise
        self._client = client
        return client

    async def _subscribe(self, client: BleakClient) -> None:
        for write_uuid, notify_uuid in TC_BLE_CHARACTERISTICS:
            write_char = client.services.get_characteristic(write_uuid)
            notify_char = client.services.get_characteristic(notify_uuid)
            if write_char is None or notify_char is None:
                continue
            self._write_char = write_uuid
            # rd-usb writes with response; firmware 1.15 modules offer only
            # write-without-response, so fall back to that when "write" is missing.
            self._write_response = "write" in write_char.properties
            await client.start_notify(notify_char, self._on_notify)
            return
        msg = f"{self._name} exposes none of the known TC66C characteristics"
        raise TransportError(msg)

    def _on_notify(self, _sender: BleakGATTCharacteristic, data: bytearray) -> None:
        self._buffer += data
        if len(self._buffer) >= RESPONSE_LENGTH:
            self._complete.set()

    def _on_disconnect(self, client: BleakClient) -> None:
        if client is self._client:
            _LOGGER.debug("%s disconnected", self._name)
            self._client = None

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await _quiet_disconnect(client, self._name)


async def _quiet_disconnect(client: BleakClient, name: str) -> None:
    try:
        await client.disconnect()
    except BLEAK_RETRY_EXCEPTIONS as err:
        _LOGGER.debug("Ignoring a failed disconnect from %s: %s", name, err)


type TcMeter = TcSerialMeter | TcBleMeter
type Meter = UmMeter | TcMeter
