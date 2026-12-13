"""Client for an rd-usb server (kolinger/rd-usb) that is itself connected to a meter.

rd-usb drives one meter at a time. Its Socket.IO endpoint (default namespace, path
``<prefix>/socket.io``) pushes ``update`` events whose payload is a JSON string with
``graph`` (numbers) and ``table`` (display strings), plus the status events ``connecting``,
``connected``, ``disconnecting`` and ``disconnected``. A client starts and stops the
measurement with ``open`` (the meter settings) and ``close``. Nothing reports the status to a
newly connected client, so the start page is read for it, together with the configured meter
type and the URL prefix.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol

import aiohttp
import socketio
from yarl import URL

from .errors import FrameError, TransportError
from .um import ChargingMode

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT: Final = 10.0
# Positions in the ``table`` list, from rd-usb's utils/formatting.py ``Format.table_fields``.
_TABLE_DATA: Final = 5
_TABLE_MODE: Final = 6

_VERSION_SELECT = re.compile(r'<select[^>]*name="version"[^>]*>(.*?)</select>', re.DOTALL)
_SELECTED_OPTION = re.compile(r'<option value="([^"]+)"\s+selected')
_STATUS = re.compile(r'id="status"\s*>\s*([^<]*?)\s*<')
_PREFIX = re.compile(r"appPrefix\s*=\s*'([^']*)'")
_DATA_LINES = re.compile(r"^\+(-?[\d.]+) / -(-?[\d.]+) V$")

# rd-usb's names from interfaces/um.py ``UmInterface.modes``.
_MODES: Final[dict[str, ChargingMode]] = {
    "QC2.0": ChargingMode.QC2,
    "QC3.0": ChargingMode.QC3,
    "APP2.4A": ChargingMode.APPLE_2_4A,
    "APP2.1A": ChargingMode.APPLE_2_1A,
    "APP1.0A": ChargingMode.APPLE_1_0A,
    "APP0.5A": ChargingMode.APPLE_0_5A,
    "DCP1.5A": ChargingMode.DCP_1_5A,
    "SAMSUNG": ChargingMode.SAMSUNG,
}


class RdUsbStatus(StrEnum):
    """rd-usb's connection state to its meter."""

    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"
    DISCONNECTED = "disconnected"


@dataclass(frozen=True, slots=True)
class RdUsbServerInfo:
    """What the start page reveals."""

    version: str
    status: RdUsbStatus
    prefix: str

    @property
    def model(self) -> str:
        """Meter model, e.g. ``UM34C`` for both ``UM34C`` and ``UM34C-Serial``."""
        return self.version.split("-", 1)[0]

    @property
    def is_tc66(self) -> bool:
        """Whether the configured meter is a TC66/TC66C."""
        return self.version.startswith("TC")


@dataclass(frozen=True, slots=True)
class RdUsbReading:
    """One measurement relayed by rd-usb.

    rd-usb forwards only part of what the meter reports. ``accumulated_*`` is the recorded
    group on UM meters and data group 0 on the TC66.
    """

    model: str
    voltage: float
    current: float
    power: float
    temperature_c: float
    resistance: float
    accumulated_charge_mah: float
    accumulated_energy_mwh: float
    data_plus: float | None
    data_minus: float | None
    charging_mode: ChargingMode | None


def parse_index(html: str) -> RdUsbServerInfo:
    """Read meter type, status and URL prefix from rd-usb's start page."""
    select = _VERSION_SELECT.search(html)
    selected = _SELECTED_OPTION.search(select.group(1)) if select else None
    status = _STATUS.search(html)
    if selected is None or status is None:
        msg = "This page is not an rd-usb start page"
        raise FrameError(msg)
    try:
        state = RdUsbStatus(status.group(1).strip().lower())
    except ValueError as err:
        msg = f"Unknown rd-usb status {status.group(1)!r}"
        raise FrameError(msg) from err
    prefix = _PREFIX.search(html)
    return RdUsbServerInfo(selected.group(1), state, prefix.group(1) if prefix else "/")


def _number(graph: dict[str, object], key: str) -> float:
    value = graph.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"rd-usb update has no numeric {key!r}"
        raise FrameError(msg)
    return float(value)


def _table_entry(table: object, index: int) -> str | None:
    if isinstance(table, list) and len(table) > index:
        entry: object = table[index]
        if isinstance(entry, str):
            return entry
    return None


def parse_update(payload: object, model: str) -> RdUsbReading:
    """Decode the payload of an ``update`` event."""
    try:
        data = json.loads(payload) if isinstance(payload, str | bytes) else payload
    except ValueError as err:
        msg = "rd-usb update is not JSON"
        raise FrameError(msg) from err
    if not isinstance(data, dict) or not isinstance(data.get("graph"), dict):
        msg = "rd-usb update has no graph object"
        raise FrameError(msg)
    graph: dict[str, object] = data["graph"]
    table = data.get("table")
    lines = _DATA_LINES.match(_table_entry(table, _TABLE_DATA) or "")
    mode = _table_entry(table, _TABLE_MODE)
    return RdUsbReading(
        model=model,
        voltage=_number(graph, "voltage"),
        current=_number(graph, "current"),
        power=_number(graph, "power"),
        temperature_c=_number(graph, "temperature"),
        resistance=_number(graph, "resistance"),
        accumulated_charge_mah=_number(graph, "accumulated_current"),
        accumulated_energy_mwh=_number(graph, "accumulated_power"),
        data_plus=float(lines.group(1)) if lines else None,
        data_minus=float(lines.group(2)) if lines else None,
        charging_mode=(
            None
            if model.startswith("TC") or mode is None
            else _MODES.get(mode, ChargingMode.UNKNOWN)
        ),
    )


def socketio_path(base_url: URL, prefix: str) -> str:
    """Socket.IO path for a server reached at ``base_url`` that runs with ``--prefix``.

    A reverse proxy may add its own path in front of rd-usb's prefix, so the base URL's path
    wins when it is set.
    """
    path = base_url.path.strip("/") or prefix.strip("/")
    return f"{path}/socket.io" if path else "socket.io"


class _SocketClient(Protocol):
    """The part of ``socketio.AsyncClient`` used here; the library ships no type hints."""

    connected: bool

    def on(self, event: str, handler: Callable[..., object]) -> None: ...

    async def connect(
        self, url: str, *, socketio_path: str, wait_timeout: float, retry: bool
    ) -> None: ...

    async def emit(self, event: str, data: object = None) -> None: ...

    async def disconnect(self) -> None: ...


type Listener = Callable[[], None]


class RdUsbClient:
    """Keeps a Socket.IO connection to rd-usb and remembers the latest measurement."""

    def __init__(
        self,
        base_url: URL,
        session: aiohttp.ClientSession,
        *,
        stale_after: float,
    ) -> None:
        """Nothing connects until :meth:`start`."""
        self._base_url = base_url
        self._session = session
        self._stale_after = stale_after
        # Called after every update or status change; set by the owner.
        self.listener: Listener | None = None
        self._socket: _SocketClient = socketio.AsyncClient(
            reconnection=True,
            reconnection_delay_max=30,
            handle_sigint=False,
            http_session=session,
        )
        self.info: RdUsbServerInfo | None = None
        self.status = RdUsbStatus.DISCONNECTED
        self._reading: RdUsbReading | None = None
        self._received = 0.0
        for event in RdUsbStatus:
            self._socket.on(event.value, self._status_handler(event))
        self._socket.on("update", self._on_update)
        self._socket.on("connect", self._on_connect)
        self._socket.on("disconnect", self._on_disconnect)

    @property
    def server_connected(self) -> bool:
        """Whether the Socket.IO connection to rd-usb is up."""
        return self._socket.connected

    async def fetch_info(self) -> RdUsbServerInfo:
        """Read the start page; also used by the config flow to validate a URL."""
        url = self._base_url if self._base_url.path.endswith("/") else self._base_url / ""
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            ) as response:
                response.raise_for_status()
                html = await response.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            msg = f"Could not reach rd-usb at {self._base_url}: {err}"
            raise TransportError(msg) from err
        self.info = parse_index(html)
        self.status = self.info.status
        return self.info

    async def start(self) -> None:
        """Read the start page and open the Socket.IO connection; it reconnects by itself."""
        info = await self.fetch_info()
        try:
            await self._socket.connect(
                str(self._base_url.origin()),
                socketio_path=socketio_path(self._base_url, info.prefix),
                wait_timeout=REQUEST_TIMEOUT,
                retry=True,
            )
        except (socketio.exceptions.ConnectionError, aiohttp.ClientError) as err:
            msg = f"Socket.IO connection to rd-usb failed: {err}"
            raise TransportError(msg) from err

    async def stop(self) -> None:
        """Close the Socket.IO connection."""
        await self._socket.disconnect()

    async def read(self) -> RdUsbReading:
        """Return the latest measurement, or raise when it cannot be trusted."""
        if not self._socket.connected:
            msg = "Not connected to rd-usb"
            raise TransportError(msg)
        if self.status is not RdUsbStatus.CONNECTED:
            msg = f"rd-usb is {self.status.value}, not connected to the meter"
            raise TransportError(msg)
        if self._reading is None or time.monotonic() - self._received > self._stale_after:
            msg = f"rd-usb sent no measurement in the last {self._stale_after:.0f} s"
            raise TransportError(msg)
        return self._reading

    async def open_meter(self, session_name: str, rate: float) -> None:
        """Ask rd-usb to connect to its configured meter."""
        if self.info is None:
            msg = "rd-usb server information is unknown"
            raise TransportError(msg)
        await self._emit("open", {"version": self.info.version, "name": session_name, "rate": rate})

    async def close_meter(self) -> None:
        """Ask rd-usb to disconnect from its meter."""
        await self._emit("close")

    async def _emit(self, event: str, data: object = None) -> None:
        if not self._socket.connected:
            msg = "Not connected to rd-usb"
            raise TransportError(msg)
        try:
            await self._socket.emit(event, data)
        except socketio.exceptions.SocketIOError as err:
            msg = f"Sending {event!r} to rd-usb failed: {err}"
            raise TransportError(msg) from err

    def _status_handler(self, status: RdUsbStatus) -> Callable[[], None]:
        def handler() -> None:
            self.status = status
            self._notify()

        return handler

    async def _on_connect(self) -> None:
        # Status events sent while the socket was down are lost; the start page has the truth.
        try:
            await self.fetch_info()
        except (TransportError, FrameError) as err:
            _LOGGER.warning("Could not refresh rd-usb status after reconnecting: %s", err)
        self._notify()

    def _on_disconnect(self, *_reason: object) -> None:
        # python-socketio 5.12+ passes a reason; older versions pass nothing.
        self._notify()

    def _on_update(self, payload: object) -> None:
        model = self.info.model if self.info else ""
        try:
            self._reading = parse_update(payload, model)
        except FrameError as err:
            _LOGGER.warning("Ignoring an rd-usb update: %s", err)
            return
        self._received = time.monotonic()
        # An update proves the meter is connected even if the status event was missed.
        self.status = RdUsbStatus.CONNECTED
        self._notify()

    def _notify(self) -> None:
        if self.listener is not None:
            self.listener()
