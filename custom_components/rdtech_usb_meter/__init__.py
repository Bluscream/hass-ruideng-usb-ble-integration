"""RDTech/RuiDeng USB power meters (UM24C, UM25C, UM34C, TC66, TC66C)."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .coordinator import RdTechConfigEntry, RdTechCoordinator, TcRuntime, UmRuntime, build_meter
from .protocol.meters import UmMeter

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
]


async def async_setup_entry(hass: HomeAssistant, entry: RdTechConfigEntry) -> bool:
    """Connect to the meter, read once and set up the platforms."""
    meter = build_meter(hass, entry.data)
    runtime: UmRuntime | TcRuntime
    if isinstance(meter, UmMeter):
        runtime = UmRuntime(meter, RdTechCoordinator(hass, entry, meter))
    else:
        runtime = TcRuntime(meter, RdTechCoordinator(hass, entry, meter))
    try:
        await runtime.coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        await meter.close()
        raise
    entry.runtime_data = runtime
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RdTechConfigEntry) -> bool:
    """Unload the platforms and disconnect."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.meter.close()
    return unloaded


async def _async_update_listener(hass: HomeAssistant, entry: RdTechConfigEntry) -> None:
    """Reload so a changed poll interval takes effect."""
    await hass.config_entries.async_reload(entry.entry_id)
