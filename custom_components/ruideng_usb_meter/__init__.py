"""RuiDeng/RDTech USB power meters (UM24C, UM25C, UM34C, TC66, TC66C)."""

from __future__ import annotations

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .const import CONF_TRANSPORT, DOMAIN, Transport
from .coordinator import (
    RdTechConfigEntry,
    RdTechCoordinator,
    TcRuntime,
    UmRuntime,
    build_meter,
    build_rdusb_runtime,
)
from .ownership import (
    MeterHeldError,
    async_check_holder,
    async_clear_issue,
    async_release_meter,
)
from .protocol.errors import RdTechError
from .protocol.meters import UmMeter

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
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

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
    # rd-usb may be idle; setup still succeeds so the connect switch can start it.
    try:
        await runtime.coordinator.async_refresh()
    except BaseException:
        await runtime.client.stop()
        raise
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


async def _async_update_listener(hass: HomeAssistant, entry: RdTechConfigEntry) -> None:
    """Reload so a changed poll interval or transport takes effect."""
    await hass.config_entries.async_reload(entry.entry_id)
