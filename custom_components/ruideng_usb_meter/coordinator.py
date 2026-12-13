"""Meter construction, polling coordinator and runtime data."""

import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from yarl import URL

from .const import (
    CONF_ADAPTER,
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_RDUSB_URL,
    CONF_TRANSPORT,
    DEFAULT_CHANNEL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    RDUSB_MIN_STALE_AFTER,
    RDUSB_STALE_POLLS,
    TC_BAUDRATE,
    UM_BAUDRATE,
    Family,
    Transport,
)
from .protocol.errors import RdTechError, TransportError
from .protocol.links import RfcommLink, SerialLink, StreamLink
from .protocol.meters import Meter, TcBleMeter, TcMeter, TcSerialMeter, UmMeter
from .protocol.rdusb import RdUsbClient, RdUsbReading
from .protocol.tc import TcReading
from .protocol.um import UmReading

_LOGGER = logging.getLogger(__name__)

type Reading = UmReading | TcReading | RdUsbReading
type CheckHolder = Callable[[], Awaitable[None]]
# After failed polls, look for another holder of the meter at most this often.
HOLDER_RECHECK = 60.0


class _Readable[R: Reading](Protocol):
    async def read(self) -> R: ...


class RdTechCoordinator[R: Reading](DataUpdateCoordinator[R]):
    """Polls one meter; a failed poll marks every entity unavailable until the next success."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        meter: _Readable[R],
        check_holder: CheckHolder | None = None,
        on_recovered: Callable[[], None] | None = None,
    ) -> None:
        """Poll ``meter``; after failures, ``check_holder`` reports another holder of it.

        It never takes the meter away: that happens only at setup, so a user who starts rd-usb
        on purpose is not fought every minute.
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=scan_interval(entry)),
        )
        self._meter: _Readable[R] = meter
        self._check_holder = check_holder
        self._next_holder_check = 0.0
        self._on_recovered = on_recovered

    async def _async_update_data(self) -> R:
        try:
            if (
                self._check_holder is not None
                and not self.last_update_success
                and time.monotonic() >= self._next_holder_check
            ):
                self._next_holder_check = time.monotonic() + HOLDER_RECHECK
                await self._check_holder()
            reading = await self._meter.read()
        except RdTechError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="poll_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not self.last_update_success and self._on_recovered is not None:
            # The meter answers again: a repair issue naming an rd-usb holder no longer applies.
            self._on_recovered()
        return reading

    async def async_command(self, send: Callable[[], Awaitable[None]]) -> None:
        """Run a meter command, then refresh so entities show its effect."""
        try:
            await send()
        except RdTechError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        # Refresh now so entities show the effect: the debounced request would wait out its
        # cooldown. Pushed (rd-usb) data arrives by itself.
        if self.update_interval is not None:
            await self.async_refresh()

    @callback
    def async_set_unavailable(self, err: Exception, level: int = logging.INFO) -> None:
        """Mark the data unavailable; log ``err`` at ``level`` once per outage.

        Unlike async_set_update_error (always ERROR), for expected states such as rd-usb being
        idle or disconnected from the meter.
        """
        self.last_exception = err
        if self.last_update_success:
            self.logger.log(level, "%s: no data: %s", self.name, err)
            self.last_update_success = False
            self.async_update_listeners()


@dataclass(slots=True)
class UmRuntime:
    """Runtime data of a UM-series entry connected directly."""

    meter: UmMeter
    coordinator: RdTechCoordinator[UmReading]

    async def async_close(self) -> None:
        """Disconnect from the meter."""
        await self.meter.close()


@dataclass(slots=True)
class TcRuntime:
    """Runtime data of a TC66 entry connected directly."""

    meter: TcMeter
    coordinator: RdTechCoordinator[TcReading]

    async def async_close(self) -> None:
        """Disconnect from the meter."""
        await self.meter.close()


@dataclass(slots=True)
class RdUsbRuntime:
    """Runtime data of an entry that reads its meter through an rd-usb server."""

    client: RdUsbClient
    coordinator: RdTechCoordinator[RdUsbReading]
    family: Family

    async def async_close(self) -> None:
        """Close the Socket.IO connection; rd-usb keeps measuring on its own."""
        await self.client.stop()


type RdTechConfigEntry = ConfigEntry[UmRuntime | TcRuntime | RdUsbRuntime]


def scan_interval(entry: ConfigEntry) -> int:
    """Return the configured poll interval in seconds."""
    return int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))


def rdusb_stale_after(poll_seconds: float) -> float:
    """Seconds without rd-usb data after which entities go unavailable."""
    return max(RDUSB_MIN_STALE_AFTER, RDUSB_STALE_POLLS * poll_seconds)


def build_rdusb_client(
    hass: HomeAssistant,
    url: str,
    stale_after: float = RDUSB_MIN_STALE_AFTER,
    model_hint: str = "",
) -> RdUsbClient:
    """Create an rd-usb client sharing Home Assistant's HTTP session."""
    return RdUsbClient(
        URL(url), async_get_clientsession(hass), stale_after=stale_after, model_hint=model_hint
    )


def build_rdusb_runtime(hass: HomeAssistant, entry: ConfigEntry) -> RdUsbRuntime:
    """Create the client and a coordinator that refreshes on every pushed update."""
    stale_after = rdusb_stale_after(scan_interval(entry))
    client = build_rdusb_client(
        hass, str(entry.data[CONF_RDUSB_URL]), stale_after, str(entry.data.get(CONF_MODEL, ""))
    )
    coordinator = RdTechCoordinator(hass, entry, client)
    # rd-usb pushes its data; nothing is polled.
    coordinator.update_interval = None
    cancel_stale: list[Callable[[], None]] = []

    @callback
    def pushed() -> None:
        # Every push (update or status change) is checked without I/O and handed straight to
        # the coordinator; a timer marks the data stale when rd-usb falls silent.
        while cancel_stale:
            cancel_stale.pop()()
        try:
            reading = client.latest()
        except TransportError as err:
            coordinator.async_set_unavailable(err)
            return
        coordinator.async_set_updated_data(reading)
        cancel_stale.append(async_call_later(hass, client.stale_after, stale))

    @callback
    def stale(_now: datetime) -> None:
        # Must run on the event loop: a plain function would be run in an executor thread.
        pushed()

    @callback
    def stop_timer() -> None:
        while cancel_stale:
            cancel_stale.pop()()

    entry.async_on_unload(client.add_listener(pushed))
    entry.async_on_unload(stop_timer)
    return RdUsbRuntime(client, coordinator, Family(str(entry.data[CONF_FAMILY])))


def build_meter(
    hass: HomeAssistant, data: Mapping[str, object], options: Mapping[str, object] | None = None
) -> Meter:
    """Create the direct meter client described by config entry data and options."""
    transport = Transport(str(data[CONF_TRANSPORT]))
    family = Family(str(data[CONF_FAMILY]))
    if transport is Transport.BLE:
        address = str(data[CONF_ADDRESS])
        return TcBleMeter(
            lambda: bluetooth.async_ble_device_from_address(hass, address, connectable=True),
            address,
        )
    link: StreamLink
    if transport is Transport.RFCOMM:
        channel = data.get(CONF_CHANNEL, DEFAULT_CHANNEL)
        adapter = (options or {}).get(CONF_ADAPTER)
        link = RfcommLink(
            str(data[CONF_ADDRESS]),
            int(channel) if isinstance(channel, int | float | str) else DEFAULT_CHANNEL,
            str(adapter) if adapter else None,
        )
    elif transport is Transport.SERIAL:
        baudrate = UM_BAUDRATE if family is Family.UM else TC_BAUDRATE
        link = SerialLink(str(data[CONF_PORT]), baudrate)
    else:
        msg = f"{transport} is not a direct transport"
        raise ValueError(msg)
    return UmMeter(link) if family is Family.UM else TcSerialMeter(link)
