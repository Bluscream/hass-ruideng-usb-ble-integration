"""Meter construction, polling coordinator and runtime data."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_SCAN_INTERVAL,
    CONF_TRANSPORT,
    DEFAULT_CHANNEL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    TC_BAUDRATE,
    UM_BAUDRATE,
    Family,
    Transport,
)
from .protocol.errors import RdTechError
from .protocol.links import RfcommLink, SerialLink, StreamLink
from .protocol.meters import Meter, TcBleMeter, TcMeter, TcSerialMeter, UmMeter
from .protocol.tc import TcReading
from .protocol.um import UmReading

_LOGGER = logging.getLogger(__name__)


class _Readable[R: UmReading | TcReading](Protocol):
    async def read(self) -> R: ...


class RdTechCoordinator[R: UmReading | TcReading](DataUpdateCoordinator[R]):
    """Polls one meter; a failed poll marks every entity unavailable until the next success."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, meter: _Readable[R]) -> None:
        """Poll ``meter`` at the interval from the entry options."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self._meter: _Readable[R] = meter

    async def _async_update_data(self) -> R:
        try:
            return await self._meter.read()
        except RdTechError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="poll_failed",
                translation_placeholders={"error": str(err)},
            ) from err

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
        await self.async_request_refresh()


@dataclass(slots=True)
class UmRuntime:
    """Runtime data of a UM-series entry."""

    meter: UmMeter
    coordinator: RdTechCoordinator[UmReading]


@dataclass(slots=True)
class TcRuntime:
    """Runtime data of a TC66 entry."""

    meter: TcMeter
    coordinator: RdTechCoordinator[TcReading]


type RdTechConfigEntry = ConfigEntry[UmRuntime | TcRuntime]


def build_meter(hass: HomeAssistant, data: Mapping[str, object]) -> Meter:
    """Create the meter client described by config entry data."""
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
        link = RfcommLink(str(data[CONF_ADDRESS]), int(str(channel)))
    else:
        baudrate = UM_BAUDRATE if family is Family.UM else TC_BAUDRATE
        link = SerialLink(str(data[CONF_PORT]), baudrate)
    return UmMeter(link) if family is Family.UM else TcSerialMeter(link)
