"""The blocking links, exercised through pyserial's loopback port and a stubbed socket module."""

from __future__ import annotations

import socket

import pytest

from custom_components.ruideng_usb_meter.protocol.errors import TransportError
from custom_components.ruideng_usb_meter.protocol.links import RfcommLink, SerialLink


def test_serial_loopback_round_trip() -> None:
    link = SerialLink("loop://", 9600)
    link.open()
    assert link.is_open
    link.write(b"\xf0hello")
    assert link.read(64) == b"\xf0hello"
    link.close()
    assert not link.is_open


def test_serial_discard_input_drops_pending_bytes() -> None:
    link = SerialLink("loop://", 115200)
    link.open()
    link.write(b"stale")
    link.discard_input()
    link.write(b"fresh")
    assert link.read(64) == b"fresh"
    link.close()


def test_serial_open_failure_is_transport_error() -> None:
    with pytest.raises(TransportError, match="Could not open"):
        SerialLink("nonexistent-scheme://x", 9600).open()


def test_serial_use_before_open_is_transport_error() -> None:
    with pytest.raises(TransportError, match="not open"):
        SerialLink("loop://", 9600).read(1)


class _FailingSocket:
    def __init__(self, *_args: object) -> None:
        self.closed = False

    def settimeout(self, _timeout: float) -> None:
        pass

    def connect(self, _address: tuple[str, int]) -> None:
        raise OSError(112, "Host is down")

    def close(self) -> None:
        self.closed = True


def test_rfcomm_connect_failure_is_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "AF_BLUETOOTH", 31, raising=False)
    monkeypatch.setattr(socket, "BTPROTO_RFCOMM", 3, raising=False)
    monkeypatch.setattr(socket, "socket", _FailingSocket)
    link = RfcommLink("AA:BB:CC:DD:EE:FF", 1)
    with pytest.raises(TransportError, match="Host is down"):
        link.open()
    assert not link.is_open


def test_rfcomm_unsupported_platform_is_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(socket, "AF_BLUETOOTH", raising=False)
    with pytest.raises(TransportError, match="cannot open Bluetooth RFCOMM"):
        RfcommLink("AA:BB:CC:DD:EE:FF", 1).open()
