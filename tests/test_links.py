"""The blocking links, exercised through pyserial's loopback port and a stubbed socket module."""

from __future__ import annotations

import socket
from collections.abc import Generator

import pytest

from custom_components.ruideng_usb_meter.protocol import links
from custom_components.ruideng_usb_meter.protocol.errors import TransportError
from custom_components.ruideng_usb_meter.protocol.links import (
    MAX_BACKOFF,
    MIN_BACKOFF,
    RfcommLink,
    SerialLink,
)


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


class _FakeRfcommSocket:
    """Records bind/connect; connects only when the shared ``reachable`` flag is set."""

    reachable = False
    log: list[tuple[str, object]] = []  # noqa: RUF012 - shared by every instance on purpose.

    def __init__(self, *_args: object) -> None:
        pass

    def settimeout(self, _timeout: float) -> None:
        pass

    def bind(self, address: tuple[str, int]) -> None:
        self.log.append(("bind", address))

    def connect(self, address: tuple[str, int]) -> None:
        self.log.append(("connect", address))
        if not self.reachable:
            raise OSError(112, "Host is down")

    def close(self) -> None:
        pass


@pytest.fixture
def rfcomm_socket(monkeypatch: pytest.MonkeyPatch) -> type[_FakeRfcommSocket]:
    _FakeRfcommSocket.reachable = False
    _FakeRfcommSocket.log = []
    monkeypatch.setattr(socket, "socket", _FakeRfcommSocket)
    monkeypatch.setattr(socket, "AF_BLUETOOTH", 31, raising=False)
    monkeypatch.setattr(socket, "BTPROTO_RFCOMM", 3, raising=False)
    return _FakeRfcommSocket


def test_rfcomm_backs_off_without_paging(rfcomm_socket: type[_FakeRfcommSocket]) -> None:
    now = [1000.0]
    link = RfcommLink("00:16:A6:00:1C:E3", 1, clock=lambda: now[0])
    with pytest.raises(TransportError, match="Host is down"):
        link.open()
    # Inside the backoff window the meter is not paged at all.
    with pytest.raises(TransportError, match="next attempt in 5 s"):
        link.open()
    assert len(rfcomm_socket.log) == 1
    now[0] += MIN_BACKOFF
    with pytest.raises(TransportError, match="Host is down"):
        link.open()
    # The delay doubles after each failure ...
    now[0] += MIN_BACKOFF
    with pytest.raises(TransportError, match="next attempt"):
        link.open()
    now[0] += MAX_BACKOFF
    rfcomm_socket.reachable = True
    link.open()
    assert link.is_open
    # ... and resets after a success.
    link.close()
    rfcomm_socket.reachable = False
    with pytest.raises(TransportError, match="Host is down"):
        link.open()
    now[0] += MIN_BACKOFF
    with pytest.raises(TransportError, match="Host is down"):
        link.open()


def test_rfcomm_backoff_is_capped(rfcomm_socket: type[_FakeRfcommSocket]) -> None:
    now = [0.0]
    link = RfcommLink("00:16:A6:00:1C:E3", 1, clock=lambda: now[0])
    for _ in range(12):
        with pytest.raises(TransportError):
            link.open()
        now[0] += MAX_BACKOFF
    assert len(rfcomm_socket.log) == 12


def test_rfcomm_binds_to_adapter(rfcomm_socket: type[_FakeRfcommSocket]) -> None:
    rfcomm_socket.reachable = True
    RfcommLink("00:16:A6:00:1C:E3", 1, adapter="2C:CF:67:00:00:01").open()
    assert rfcomm_socket.log == [
        ("bind", ("2C:CF:67:00:00:01", 0)),
        ("connect", ("00:16:A6:00:1C:E3", 1)),
    ]


class _PairedSocket:
    """One end of a real socketpair standing in for a connected RFCOMM socket."""

    # Made by the fixture before socket.socket is patched (socketpair() calls it).
    pending: socket.socket
    peer: socket.socket

    def __init__(self, *_args: object) -> None:
        self._sock = self.pending

    def settimeout(self, timeout: float) -> None:
        self._sock.settimeout(timeout)

    def connect(self, _address: tuple[str, int]) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self._sock.sendall(data)

    def recv(self, size: int) -> bytes:
        return self._sock.recv(size)

    def close(self) -> None:
        self._sock.close()


@pytest.fixture
def paired(monkeypatch: pytest.MonkeyPatch) -> Generator[type[_PairedSocket]]:
    _PairedSocket.pending, _PairedSocket.peer = socket.socketpair()
    monkeypatch.setattr(socket, "socket", _PairedSocket)
    monkeypatch.setattr(socket, "AF_BLUETOOTH", 31, raising=False)
    monkeypatch.setattr(socket, "BTPROTO_RFCOMM", 3, raising=False)
    monkeypatch.setattr(links, "READ_TIMEOUT", 0.05)
    yield _PairedSocket
    _PairedSocket.pending.close()
    _PairedSocket.peer.close()


def test_rfcomm_read_write_and_discard(paired: type[_PairedSocket]) -> None:
    link = RfcommLink("00:16:A6:00:1C:E3", 1)
    link.open()
    link.write(b"\xf0")
    assert paired.peer.recv(16) == b"\xf0"
    # Nothing arrived within the read timeout.
    assert link.read(16) == b""
    paired.peer.sendall(b"stale tail")
    link.discard_input()
    paired.peer.sendall(b"fresh")
    assert link.read(16) == b"fresh"
    # The meter hanging up is an error, not an empty read.
    paired.peer.close()
    with pytest.raises(TransportError, match="closed the RFCOMM connection"):
        link.read(16)
    link.close()
    with pytest.raises(TransportError, match="not connected"):
        link.write(b"x")
    with pytest.raises(TransportError, match="not connected"):
        link.discard_input()


def test_rfcomm_write_failure_is_transport_error(paired: type[_PairedSocket]) -> None:
    link = RfcommLink("00:16:A6:00:1C:E3", 1)
    link.open()
    paired.peer.close()
    with pytest.raises(TransportError, match=r"RFCOMM write failed"):
        link.write(b"\xf0")
