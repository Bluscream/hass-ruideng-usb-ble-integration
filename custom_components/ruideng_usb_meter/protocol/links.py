"""Blocking byte-stream links: Bluetooth classic RFCOMM sockets and serial ports.

Every method here blocks; callers run them in an executor thread.
"""

from __future__ import annotations

import errno
import logging
import socket
import time
from collections.abc import Callable
from typing import Protocol

import serial

from .errors import TransportError

READ_TIMEOUT = 1.0
CONNECT_TIMEOUT = 15.0
MIN_BACKOFF = 5.0
MAX_BACKOFF = 60.0
# Refusals that mean "someone else has the meter" when it answered a short while ago.
BUSY_ERRNOS = frozenset({errno.EBUSY, errno.ECONNREFUSED, errno.EHOSTDOWN})
RECENTLY_REACHABLE = 600.0

_LOGGER = logging.getLogger(__name__)


class StreamLink(Protocol):
    """A reconnectable blocking byte stream."""

    @property
    def is_open(self) -> bool:
        """Whether the link is currently connected."""
        ...

    def open(self) -> None:
        """Connect; a no-op when already connected."""

    def close(self) -> None:
        """Disconnect; a no-op when already closed."""

    def write(self, data: bytes) -> None:
        """Send all of ``data``."""

    def read(self, size: int) -> bytes:
        """Return up to ``size`` bytes, or ``b""`` when nothing arrived within the read timeout."""
        ...

    def discard_input(self) -> None:
        """Drop any bytes already received, such as the tail of an earlier frame."""


class RfcommLink:
    """Bluetooth classic serial port profile over a kernel RFCOMM socket (Linux/BlueZ).

    Every connect attempt pages the meter, which keeps the adapter busy for seconds when the
    meter is off. After a failure, further attempts are refused without paging until a backoff
    delay has passed; the delay doubles per failure up to :data:`MAX_BACKOFF`.
    """

    def __init__(
        self,
        address: str,
        channel: int,
        adapter: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Store the target; ``adapter`` is the local adapter's address to bind to, if any."""
        self._address = address
        self._channel = channel
        self._adapter = adapter
        self._clock = clock
        self._socket: socket.socket | None = None
        self._failures = 0
        self._next_attempt = 0.0
        self._last_connected: float | None = None
        self._busy_logged = False

    @property
    def is_open(self) -> bool:
        """Whether the socket is connected."""
        return self._socket is not None

    def open(self) -> None:
        """Connect the RFCOMM socket, unless still backing off from a failure."""
        if self._socket is not None:
            return
        remaining = self._next_attempt - self._clock()
        if remaining > 0:
            msg = f"{self._address} was unreachable; next attempt in {remaining:.0f} s"
            raise TransportError(msg)
        try:
            self._socket = self._connect()
        except TransportError:
            self._failures += 1
            delay = min(MIN_BACKOFF * 2 ** (self._failures - 1), MAX_BACKOFF)
            self._next_attempt = self._clock() + delay
            raise
        self._failures = 0
        self._next_attempt = 0.0
        self._last_connected = self._clock()
        self._busy_logged = False

    def _connect(self) -> socket.socket:
        try:
            sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        except (AttributeError, OSError) as err:
            msg = f"This system cannot open Bluetooth RFCOMM sockets: {err}"
            raise TransportError(msg) from err
        sock.settimeout(CONNECT_TIMEOUT)
        try:
            if self._adapter:
                sock.bind((self._adapter, 0))
            sock.connect((self._address, self._channel))
        except OSError as err:
            sock.close()
            self._note_refusal(err)
            msg = f"Could not connect to {self._address} channel {self._channel}: {err}"
            raise TransportError(msg) from err
        sock.settimeout(READ_TIMEOUT)
        return sock

    def _note_refusal(self, err: OSError) -> None:
        """Log once when a meter that answered recently refuses: someone else holds it."""
        recent = (
            self._last_connected is not None
            and self._clock() - self._last_connected < RECENTLY_REACHABLE
        )
        if err.errno in BUSY_ERRNOS and recent and not self._busy_logged:
            self._busy_logged = True
            _LOGGER.warning(
                "%s refused the connection (%s) although it was reachable recently; another "
                "client probably holds it (rd-usb, a phone app or a second host). Retrying "
                "with backoff",
                self._address,
                errno.errorcode.get(err.errno or 0, str(err.errno)),
            )

    def close(self) -> None:
        """Close the socket; a reconnect soon after still counts as recently reachable."""
        if self._socket is not None:
            self._socket.close()
            self._socket = None
            self._last_connected = self._clock()

    def _connected(self) -> socket.socket:
        if self._socket is None:
            msg = "RFCOMM link is not connected"
            raise TransportError(msg)
        return self._socket

    def write(self, data: bytes) -> None:
        """Send all bytes."""
        try:
            self._connected().sendall(data)
        except OSError as err:
            msg = f"RFCOMM write failed: {err}"
            raise TransportError(msg) from err

    def read(self, size: int) -> bytes:
        """Receive up to ``size`` bytes."""
        try:
            data = self._connected().recv(size)
        except TimeoutError:
            return b""
        except OSError as err:
            msg = f"RFCOMM read failed: {err}"
            raise TransportError(msg) from err
        if not data:
            msg = "The meter closed the RFCOMM connection"
            raise TransportError(msg)
        return data

    def discard_input(self) -> None:
        """Drain whatever is already buffered without waiting."""
        sock = self._connected()
        sock.settimeout(0.0)
        try:
            while sock.recv(4096):
                pass
        except BlockingIOError:
            pass
        except OSError as err:
            msg = f"RFCOMM read failed: {err}"
            raise TransportError(msg) from err
        finally:
            sock.settimeout(READ_TIMEOUT)


class SerialLink:
    """A serial port, or any pyserial URL such as ``socket://host:port`` or ``rfc2217://``."""

    def __init__(self, port: str, baudrate: int) -> None:
        """Store the target; nothing opens until :meth:`open`."""
        self._port = port
        self._baudrate = baudrate
        self._serial: serial.SerialBase | None = None

    @property
    def is_open(self) -> bool:
        """Whether the port is open."""
        return self._serial is not None

    def open(self) -> None:
        """Open the port."""
        if self._serial is not None:
            return
        try:
            self._serial = serial.serial_for_url(
                self._port,
                baudrate=self._baudrate,
                timeout=READ_TIMEOUT,
                write_timeout=READ_TIMEOUT,
                # flock() the port so two integrations (or a probe) never share it silently.
                exclusive=True,
            )
        except (serial.SerialException, ValueError) as err:
            msg = f"Could not open {self._port}: {err}"
            raise TransportError(msg) from err

    def close(self) -> None:
        """Close the port."""
        if self._serial is not None:
            self._serial.close()
            self._serial = None

    def _opened(self) -> serial.SerialBase:
        if self._serial is None:
            msg = "Serial port is not open"
            raise TransportError(msg)
        return self._serial

    def write(self, data: bytes) -> None:
        """Write all bytes."""
        try:
            self._opened().write(data)
        except serial.SerialException as err:
            msg = f"Serial write failed: {err}"
            raise TransportError(msg) from err

    def read(self, size: int) -> bytes:
        """Read up to ``size`` bytes, waiting at most the read timeout."""
        try:
            return bytes(self._opened().read(size))
        except serial.SerialException as err:
            msg = f"Serial read failed: {err}"
            raise TransportError(msg) from err

    def discard_input(self) -> None:
        """Drop buffered input with zero-timeout reads.

        ``reset_input_buffer`` exists only on the concrete port classes, not on the
        ``SerialBase`` that ``serial_for_url`` is typed to return, and reading works for URL
        handlers too.
        """
        port = self._opened()
        port.timeout = 0
        try:
            while port.read(4096):
                pass
        except serial.SerialException as err:
            msg = f"Serial read failed: {err}"
            raise TransportError(msg) from err
        finally:
            port.timeout = READ_TIMEOUT
