"""Scripted stand-ins for the transport boundary: a byte-stream link and a BLE client."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from custom_components.ruideng_usb_meter.protocol.errors import TransportError

type Responder = Callable[[bytes], bytes]


@dataclass
class FakeLink:
    """A StreamLink whose replies come from ``respond`` and arrive in ``chunk``-byte pieces."""

    respond: Responder | None = None
    chunk: int = 4096
    fail_open: bool = False
    writes: list[bytes] = field(default_factory=list)
    pending: bytearray = field(default_factory=bytearray)
    opens: int = 0
    closes: int = 0
    _open: bool = False

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        if self.fail_open:
            msg = "meter is switched off"
            raise TransportError(msg)
        if not self._open:
            self.opens += 1
            self._open = True

    def close(self) -> None:
        if self._open:
            self.closes += 1
        self._open = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)
        if self.respond is not None:
            self.pending += self.respond(data)

    def read(self, size: int) -> bytes:
        data = bytes(self.pending[: min(size, self.chunk)])
        del self.pending[: len(data)]
        return data

    def discard_input(self) -> None:
        self.pending.clear()


@dataclass
class FakeCharacteristic:
    """Only the attributes the meter client reads."""

    uuid: str
    properties: list[str]


type NotifyCallback = Callable[[FakeCharacteristic, bytearray], None]


@dataclass
class FakeServices:
    """Characteristic lookup by UUID."""

    characteristics: dict[str, FakeCharacteristic]

    def get_characteristic(self, uuid: str) -> FakeCharacteristic | None:
        return self.characteristics.get(uuid)


@dataclass
class FakeBleClient:
    """Answers ``bgetva`` by notifying ``response`` in 20-byte pieces."""

    services: FakeServices
    response: bytes | None
    is_connected: bool = True
    writes: list[tuple[str, bytes, bool]] = field(default_factory=list)
    callback: NotifyCallback | None = None
    notify_char: FakeCharacteristic | None = None
    disconnects: int = 0
    subscribe_error: BaseException | None = None
    disconnect_error: BaseException | None = None
    write_error: BaseException | None = None

    async def start_notify(self, char: FakeCharacteristic, callback: NotifyCallback) -> None:
        if self.subscribe_error is not None:
            raise self.subscribe_error
        self.notify_char = char
        self.callback = callback

    async def write_gatt_char(self, uuid: str, data: bytes, *, response: bool) -> None:
        self.writes.append((uuid, data, response))
        if self.write_error is not None:
            raise self.write_error
        if data == b"bgetva\r\n" and self.response is not None:
            assert self.callback is not None
            assert self.notify_char is not None
            for start in range(0, len(self.response), 20):
                self.callback(self.notify_char, bytearray(self.response[start : start + 20]))

    async def disconnect(self) -> None:
        self.disconnects += 1
        self.is_connected = False
        if self.disconnect_error is not None:
            raise self.disconnect_error


def ble_client(
    write_uuid: str, notify_uuid: str, write_properties: list[str], response: bytes | None
) -> FakeBleClient:
    """Build a client exposing one write/notify pair."""
    return FakeBleClient(
        services=FakeServices(
            {
                write_uuid: FakeCharacteristic(write_uuid, write_properties),
                notify_uuid: FakeCharacteristic(notify_uuid, ["notify"]),
            }
        ),
        response=response,
    )
