"""Client for an rd-usb server (kolinger/rd-usb) that is itself connected to a meter.

rd-usb drives one meter at a time. Its Socket.IO endpoint (default namespace, path
``<prefix>/socket.io``) pushes ``update`` events whose payload is a JSON string with
``graph`` (numbers) and ``table`` (display strings), plus the status events ``connecting``,
``connected``, ``disconnecting`` and ``disconnected``. A client starts and stops the
measurement with ``open`` (the meter settings) and ``close``. Nothing reports the status to a
newly connected client, so the start page is read for it, together with the configured meter
type, session name, rate and URL prefix.
"""

import html
import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol

import aiohttp
import socketio
from yarl import URL

from .errors import FrameError, RdTechError, TransportError
from .um import ChargingMode

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT: Final = 10.0
# rd-usb's start page is about 6 KiB; anything far larger is not rd-usb.
MAX_PAGE_BYTES: Final = 256 * 1024
# rd-usb pushes once per ``rate`` seconds; this many missed pushes mark the data stale.
STALE_RATE_FACTOR: Final = 5.0
# Positions in the ``table`` list, from rd-usb's utils/formatting.py ``Format.table_fields``.
_TABLE_DATA: Final = 5
_TABLE_MODE: Final = 6

_VERSION_SELECT = re.compile(r'<select[^>]*name="version"[^>]*>(.*?)</select>', re.DOTALL)
_RATE_SELECT = re.compile(r'<select[^>]*name="rate"[^>]*>(.*?)</select>', re.DOTALL)
_SELECTED_OPTION = re.compile(r'<option value="([^"]+)"\s+selected')
_OPTION_VALUE = re.compile(r'<option value="([^"]+)"')
_NAME_INPUT = re.compile(r'name="name"\s+value="([^"]*)"')
# rd-usb renders its configured addresses even in hidden sections ("Setup" when none is set).
_HEX = r"[0-9A-Fa-f]{2}"
_MAC = rf"{_HEX}(?::{_HEX}){{5}}"
_RFCOMM_ADDRESS = re.compile(rf"data-rfcomm[^>]*>\s*<a[^>]*>\s*({_MAC})\s*<")
_BLE_ADDRESS = re.compile(rf"data-ble[^>]*>\s*<a[^>]*>\s*({_MAC})\s*<")
_PORT_INPUT = re.compile(r'name="port"\s+value="([^"]*)"')
# rd-usb at 1 s timed out continuously over a weak RFCOMM link (-80 dBm); 2 s worked.
MIN_OPEN_RATE: Final = 2.0
_STATUS = re.compile(r'id="status"\s*>\s*([^<]*?)\s*<')
_PREFIX = re.compile(r"appPrefix\s*=\s*'([^']*)'")
_NUM = r"-?\d+(?:\.\d+)?"
_DATA_LINES = re.compile(rf"^\+({_NUM}) / -({_NUM}) V$")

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

    # None when the page marks no meter type, e.g. rd-usb's config holds a label it lists
    # differently (seen live: `UM34C Serial`); the user then names the model.
    version: str | None
    status: RdUsbStatus
    prefix: str
    rate: float = 1.0
    session_name: str | None = None
    rfcomm_address: str | None = None
    ble_address: str | None = None
    port: str | None = None
    # Every meter type rd-usb offers (option values, e.g. `UM34C-Serial`).
    versions: tuple[str, ...] = ()

    @property
    def meter_address(self) -> str | None:
        """Bluetooth address of the meter rd-usb is set up for, when the page shows it.

        UM variants (also ``-Serial``, typically ``/dev/rfcommN`` bound to that MAC) use the
        RFCOMM address; the TC66C uses the BLE address; ``TC66C-USB`` has none. When the page
        marks no meter type (seen live with ``UM34C Serial``), the one configured address is used.
        """
        if not self.version:
            return self.rfcomm_address or self.ble_address
        return self.address_for(self.version)

    def address_for(self, version: str) -> str | None:
        """Return the address rd-usb would use for meter type ``version`` (e.g. a user's pick)."""
        model = model_of(version)
        if model.startswith("UM"):
            return self.rfcomm_address
        if model == "TC66C" and version.strip().upper() == "TC66C":
            return self.ble_address
        return None

    def holds(self, address: str) -> bool:
        """Whether rd-usb has, or is opening, a session with the meter at ``address``."""
        return (
            self.status in {RdUsbStatus.CONNECTED, RdUsbStatus.CONNECTING}
            and self.meter_address is not None
            and self.meter_address == address.upper()
        )

    @property
    def holds_unidentified(self) -> bool:
        """Whether rd-usb has, or is opening, a session with a meter whose MAC it does not show."""
        return (
            self.status in {RdUsbStatus.CONNECTED, RdUsbStatus.CONNECTING}
            and self.meter_address is None
        )

    @property
    def model(self) -> str:
        """Meter model: ``UM34C`` for ``UM34C``, ``UM34C-Serial`` and ``UM34C Serial``."""
        return model_of(self.version or "")

    @property
    def is_tc66(self) -> bool:
        """Whether the configured meter is a TC66/TC66C."""
        return is_tc_model(self.model)


def model_of(version: str) -> str:
    """Return the meter model of an rd-usb meter type: ``UM34C`` for ``UM34C-Serial``."""
    if not version.strip():
        return ""
    return re.split(r"[-\s]", version.strip(), maxsplit=1)[0].upper()


def is_tc_model(model: str) -> bool:
    """Whether ``model`` (``TC66``, ``TC66C``, ``UM34C``, ...) speaks the TC66 protocol."""
    return model.upper().startswith("TC")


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


def _parse_rate(page: str) -> float:
    select = _RATE_SELECT.search(page)
    selected = _SELECTED_OPTION.search(select.group(1)) if select else None
    try:
        rate = float(selected.group(1)) if selected else 1.0
    except ValueError:
        return 1.0
    return rate if math.isfinite(rate) and rate > 0 else 1.0


def parse_index(page: str) -> RdUsbServerInfo:
    """Read meter type, status, session settings and URL prefix from rd-usb's start page."""
    select = _VERSION_SELECT.search(page)
    selected = _SELECTED_OPTION.search(select.group(1)) if select else None
    status = _STATUS.search(page)
    if select is None or status is None:
        msg = "This page is not an rd-usb start page"
        raise FrameError(msg)
    try:
        state = RdUsbStatus(status.group(1).strip().lower())
    except ValueError as err:
        msg = f"Unknown rd-usb status {status.group(1)!r}"
        raise FrameError(msg) from err
    prefix = _PREFIX.search(page)
    name = _NAME_INPUT.search(page)
    return RdUsbServerInfo(
        version=selected.group(1) if selected else None,
        status=state,
        prefix=prefix.group(1) if prefix else "/",
        rate=_parse_rate(page),
        session_name=html.unescape(name.group(1)) if name and name.group(1) else None,
        rfcomm_address=_first(_RFCOMM_ADDRESS, page, upper=True),
        ble_address=_first(_BLE_ADDRESS, page, upper=True),
        port=_first(_PORT_INPUT, page, upper=False),
        versions=tuple(_OPTION_VALUE.findall(select.group(1))),
    )


def _first(pattern: re.Pattern[str], page: str, *, upper: bool) -> str | None:
    match = pattern.search(page)
    if match is None or not match.group(1):
        return None
    return match.group(1).upper() if upper else match.group(1)


def _number(graph: dict[str, object], key: str) -> float:
    value = graph.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"rd-usb update has no numeric {key!r}"
        raise FrameError(msg)
    if not math.isfinite(value):
        msg = f"rd-usb update has a non-finite {key!r}"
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
            None if is_tc_model(model) or mode is None else _MODES.get(mode, ChargingMode.UNKNOWN)
        ),
    )


def socketio_path(base_url: URL, prefix: str) -> str:
    """Socket.IO path for a server reached at ``base_url`` that runs with ``--prefix``.

    A reverse proxy may add its own path in front of rd-usb's prefix, so the base URL's path
    wins when it is set.
    """
    path = base_url.path.strip("/") or prefix.strip("/")
    return f"{path}/socket.io" if path else "socket.io"


def redact(url: URL) -> URL:
    """Drop user name and password before a URL goes into a log or error message."""
    return url.with_user(None)


class _SocketClient(Protocol):
    """The part of ``socketio.AsyncClient`` used here; the library ships no type hints."""

    connected: bool

    def on(self, event: str, handler: Callable[..., object]) -> None: ...

    async def connect(
        self, url: str, *, socketio_path: str, wait_timeout: float, retry: bool
    ) -> None: ...

    async def emit(self, event: str, data: object = None) -> None: ...

    async def shutdown(self) -> None: ...


type Listener = Callable[[], None]


class RdUsbClient:
    """Keeps a Socket.IO connection to rd-usb and remembers the latest measurement."""

    def __init__(
        self,
        base_url: URL,
        session: aiohttp.ClientSession,
        *,
        stale_after: float,
        model_hint: str = "",
    ) -> None:
        """Nothing connects until :meth:`start`."""
        self._base_url = base_url
        self._session = session
        self._stale_after = stale_after
        # The model from the config entry, for when the start page names none.
        self._model_hint = model_hint
        self._listeners: list[Listener] = []
        # Built by start() only: page probes (flows, ownership checks) never need a socket.
        self._socket: _SocketClient | None = None
        # start() has just read the page, so the first "connect" need not read it again.
        self._page_fresh = False
        self.info: RdUsbServerInfo | None = None
        self.status = RdUsbStatus.DISCONNECTED
        self._reading: RdUsbReading | None = None
        self._received = 0.0

    def _build_socket(self) -> _SocketClient:
        sock: _SocketClient = socketio.AsyncClient(
            reconnection=True,
            reconnection_delay_max=30,
            handle_sigint=False,
            http_session=self._session,
        )
        for event in RdUsbStatus:
            sock.on(event.value, self._status_handler(event))
        sock.on("update", self._on_update)
        sock.on("connect", self._on_connect)
        sock.on("disconnect", self._on_disconnect)
        return sock

    @property
    def server_connected(self) -> bool:
        """Whether the Socket.IO connection to rd-usb is up."""
        return self._socket is not None and self._socket.connected

    @property
    def stale_after(self) -> float:
        """Seconds without an update after which the data is stale, at least 5 rd-usb periods."""
        rate = self.info.rate if self.info else 1.0
        return max(self._stale_after, STALE_RATE_FACTOR * rate)

    def set_stale_after(self, seconds: float) -> None:
        """Change the minimum staleness limit, e.g. after the poll interval changed."""
        self._stale_after = seconds

    def add_listener(self, listener: Listener) -> Callable[[], None]:
        """Call ``listener`` after every update or status change; returns the remover."""
        self._listeners.append(listener)

        def remove() -> None:
            # Removing twice (unload after a manual remove) is harmless.
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    async def fetch_info(self) -> RdUsbServerInfo:
        """Read the start page; also used by the config flow to validate a URL."""
        url = self._base_url if self._base_url.path.endswith("/") else self._base_url / ""
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            ) as response:
                response.raise_for_status()
                # read(n) returns only what is buffered, so collect chunks up to the cap.
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    body += chunk
                    if len(body) > MAX_PAGE_BYTES:
                        msg = f"The page at {redact(self._base_url)} is too large to be rd-usb"
                        raise FrameError(msg)
        except (aiohttp.ClientError, TimeoutError) as err:
            msg = f"Could not reach rd-usb at {redact(self._base_url)}: {err}"
            raise TransportError(msg) from err
        self.info = parse_index(body.decode("utf-8", errors="replace"))
        self.status = self.info.status
        return self.info

    async def start(self) -> None:
        """Read the start page and open the Socket.IO connection.

        Only one attempt is made, so a broken server fails setup quickly and Home Assistant's
        own retry takes over. Once connected, python-socketio reconnects by itself.
        """
        info = await self.fetch_info()
        if self._socket is None:
            self._socket = self._build_socket()
        self._page_fresh = True
        try:
            await self._socket.connect(
                str(self._base_url.origin()),
                socketio_path=socketio_path(self._base_url, info.prefix),
                wait_timeout=REQUEST_TIMEOUT,
                retry=False,
            )
        except (socketio.exceptions.ConnectionError, aiohttp.ClientError) as err:
            self._page_fresh = False
            msg = f"Socket.IO connection to rd-usb failed: {err}"
            raise TransportError(msg) from err

    async def stop(self) -> None:
        """Close the Socket.IO connection and cancel any pending reconnect."""
        if self._socket is not None:
            await self._socket.shutdown()

    async def read(self) -> RdUsbReading:
        """Return the latest measurement, or raise when it cannot be trusted."""
        return self.latest()

    def latest(self) -> RdUsbReading:
        """Return the latest measurement without I/O, or raise when it cannot be trusted."""
        if not self.server_connected:
            msg = "Not connected to rd-usb"
            raise TransportError(msg)
        if self.status is not RdUsbStatus.CONNECTED:
            msg = f"rd-usb is {self.status.value}, not connected to the meter"
            raise TransportError(msg)
        stale_after = self.stale_after
        if self._reading is None or time.monotonic() - self._received > stale_after:
            msg = f"rd-usb sent no measurement in the last {stale_after:.0f} s"
            raise TransportError(msg)
        return self._reading

    async def open_meter(self, fallback_session_name: str) -> None:
        """Ask rd-usb to connect to its configured meter with its current session settings.

        ``open`` makes rd-usb store the version, name and rate it receives, so they are read
        fresh from the start page first; the user may have changed them in rd-usb since the last
        read. The rate is only raised, to ``MIN_OPEN_RATE``, never lowered.
        """
        info = await self.fetch_info()
        version = info.version
        if version is None:
            version = self._unmarked_version(info)
            _LOGGER.info(
                "rd-usb at %s marks no meter type; opening it as %s",
                redact(self._base_url),
                version,
            )
        await self._emit(
            "open",
            {
                "version": version,
                "name": info.session_name or fallback_session_name,
                "rate": max(info.rate, MIN_OPEN_RATE),
            },
        )

    def _unmarked_version(self, info: RdUsbServerInfo) -> str:
        """Pick rd-usb's option value when its page marks none, from the entry's model.

        Seen live: rd-usb's config holds the label ``UM34C Serial`` with a serial port set, so no
        option is marked. With a port, the ``-Serial`` variant keeps rd-usb on that port; the
        plain model would move it to Bluetooth.
        """
        if self._model_hint:
            candidate = f"{self._model_hint}-Serial" if info.port else self._model_hint
            if candidate in info.versions or (not info.versions and not info.port):
                return candidate
        msg = (
            "rd-usb marks no meter type and offers none matching this entry; "
            "select the model in rd-usb and connect there once"
        )
        raise RdTechError(msg)

    async def close_meter(self) -> None:
        """Ask rd-usb to disconnect from its meter."""
        await self._emit("close")

    async def _emit(self, event: str, data: object = None) -> None:
        if self._socket is None or not self._socket.connected:
            msg = "Not connected to rd-usb"
            raise TransportError(msg)
        try:
            await self._socket.emit(event, data)
        except socketio.exceptions.SocketIOError as err:
            msg = f"Sending {event!r} to rd-usb failed: {err}"
            raise TransportError(msg) from err

    def _status_handler(self, status: RdUsbStatus) -> Callable[..., None]:
        def handler(*_args: object) -> None:
            # rd-usb sends no payload today; tolerate one rather than raise in python-socketio.
            self.status = status
            self._notify()

        return handler

    async def _on_connect(self) -> None:
        # Status events sent while the socket was down are lost; the start page has the truth.
        # On the first connect start() has just read it.
        if self._page_fresh:
            self._page_fresh = False
        else:
            try:
                await self.fetch_info()
            except (TransportError, FrameError) as err:
                _LOGGER.warning("Could not refresh rd-usb status after reconnecting: %s", err)
        self._notify()

    def _on_disconnect(self, *_reason: object) -> None:
        # python-socketio 5.12+ passes a reason; older versions pass nothing.
        self._notify()

    def _on_update(self, payload: object) -> None:
        model = (self.info.model if self.info else "") or self._model_hint
        try:
            self._reading = parse_update(payload, model)
        except FrameError as err:
            _LOGGER.warning("Ignoring an rd-usb update: %s", err)
            return
        self._received = time.monotonic()
        # An update proves the meter is connected even if the status event was missed, but not
        # while rd-usb is closing: a last update between disconnecting and disconnected must
        # not look like a reconnect (the switch would report a false retake).
        if self.status is not RdUsbStatus.DISCONNECTING:
            self.status = RdUsbStatus.CONNECTED
        self._notify()

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()
