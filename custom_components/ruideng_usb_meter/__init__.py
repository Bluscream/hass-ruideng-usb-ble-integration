"""RuiDeng/RDTech USB power meters (UM24C, UM25C, UM34C, TC66, TC66C)."""

import logging
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from homeassistant.const import CONF_SCAN_INTERVAL, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import CONF_SERIAL, CONF_TRANSPORT, DOMAIN, Transport
from .coordinator import (
    RdTechConfigEntry,
    RdTechCoordinator,
    RdUsbRuntime,
    TcRuntime,
    UmRuntime,
    build_meter,
    build_rdusb_runtime,
    rdusb_stale_after,
    scan_interval,
)
from .ownership import (
    MeterHeldError,
    async_check_holder,
    async_clear_issue,
    async_release_meter,
)
from .protocol.errors import RdTechError, TransportError
from .protocol.meters import UmMeter
from .protocol.tc import TcReading

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup_entry(hass: HomeAssistant, entry: RdTechConfigEntry) -> bool:
    """Connect to the meter (or rd-usb), read once and set up the platforms."""
    if entry.data[CONF_TRANSPORT] == Transport.RDUSB:
        await _async_setup_rdusb(hass, entry)
    else:
        await _async_setup_direct(hass, entry)
    loaded_data, loaded_options = dict(entry.data), _without_interval(entry.options)

    async def _async_entry_updated(hass: HomeAssistant, entry: RdTechConfigEntry) -> None:
        # A new poll interval applies in place; anything else (transport, adapter, ...) reloads.
        if dict(entry.data) == loaded_data and _without_interval(entry.options) == loaded_options:
            _apply_scan_interval(entry)
            return
        await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    async def _async_stop(_event: Event) -> None:
        # Stop polling first, or the next poll reopens the link just closed; then release
        # BLE/RFCOMM/serial so the next start finds the meter free.
        await entry.runtime_data.coordinator.async_shutdown()
        await entry.runtime_data.async_close()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop))
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except BaseException:
        await entry.runtime_data.async_close()
        raise
    return True


async def _async_setup_direct(hass: HomeAssistant, entry: RdTechConfigEntry) -> None:
    # Exactly one path per meter: an rd-usb session holding it is closed before connecting.
    try:
        await async_release_meter(hass, entry)
    except MeterHeldError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="meter_held",
            translation_placeholders={"holder": err.holder},
        ) from err

    async def check_holder() -> None:
        await async_check_holder(hass, entry)

    def recovered() -> None:
        async_clear_issue(hass, entry)

    meter = build_meter(hass, entry.data, entry.options)
    runtime: UmRuntime | TcRuntime
    if isinstance(meter, UmMeter):
        runtime = UmRuntime(meter, RdTechCoordinator(hass, entry, meter, check_holder, recovered))
    else:
        runtime = TcRuntime(meter, RdTechCoordinator(hass, entry, meter, check_holder, recovered))
    # Close the link whenever setup does not finish (not ready, cancelled, a platform failing),
    # or the next attempt finds the meter busy with our own stale connection.
    try:
        await runtime.coordinator.async_config_entry_first_refresh()
    except BaseException:
        await meter.close()
        raise
    entry.runtime_data = runtime
    reading = runtime.coordinator.data
    if isinstance(reading, TcReading) and CONF_SERIAL not in entry.data:
        # Entries from before 0.4.3 learn the serial number that identifies the meter across
        # BLE and USB; set before the update listener is registered, so it does not reload.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_SERIAL: str(reading.serial_number)}
        )


async def _async_setup_rdusb(hass: HomeAssistant, entry: RdTechConfigEntry) -> None:
    # A repair issue from the entry's direct days no longer applies.
    async_clear_issue(hass, entry)
    runtime = build_rdusb_runtime(hass, entry)
    try:
        await runtime.client.start()
    except RdTechError as err:
        await runtime.client.stop()
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="rdusb_unreachable",
            translation_placeholders={"error": str(err)},
        ) from err
    # rd-usb may be idle; setup still succeeds so the connect switch can start it. The state
    # comes from the page start() just read: no ERROR in the log for an idle server.
    runtime.coordinator.async_set_unavailable(
        TransportError("waiting for rd-usb data"), logging.DEBUG
    )
    entry.runtime_data = runtime


async def async_unload_entry(hass: HomeAssistant, entry: RdTechConfigEntry) -> bool:
    """Unload the platforms and disconnect."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: RdTechConfigEntry) -> None:
    """Drop the entry's repair issue along with the entry."""
    async_clear_issue(hass, entry)


def _without_interval(options: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in options.items() if key != CONF_SCAN_INTERVAL}


def _apply_scan_interval(entry: RdTechConfigEntry) -> None:
    """Use the entry's poll interval without reconnecting."""
    seconds = scan_interval(entry)
    runtime = entry.runtime_data
    if isinstance(runtime, RdUsbRuntime):
        runtime.client.set_stale_after(rdusb_stale_after(seconds))
    else:
        runtime.coordinator.update_interval = timedelta(seconds=seconds)
