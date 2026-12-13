"""Brightness, screen timeout and recording threshold of the UM-series meters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RdTechConfigEntry, RdTechCoordinator, UmRuntime
from .entity import RdTechEntity
from .protocol.meters import UmMeter
from .protocol.um import (
    MAX_BRIGHTNESS,
    MAX_SCREEN_TIMEOUT,
    MAX_THRESHOLD_CENTIAMPS,
    UmCommand,
    UmReading,
)

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class UmNumberDescription(NumberEntityDescription):
    """A setting: how to read it and which command byte sets it."""

    value_fn: Callable[[UmReading], float]
    command_fn: Callable[[float], bytes]


UM_NUMBERS: tuple[UmNumberDescription, ...] = (
    UmNumberDescription(
        key="brightness",
        translation_key="brightness",
        entity_category=EntityCategory.CONFIG,
        native_min_value=0,
        native_max_value=MAX_BRIGHTNESS,
        native_step=1,
        mode=NumberMode.SLIDER,
        value_fn=lambda r: r.brightness,
        command_fn=lambda v: UmCommand.set_brightness(round(v)),
    ),
    UmNumberDescription(
        key="screen_timeout",
        translation_key="screen_timeout",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        native_min_value=0,
        native_max_value=MAX_SCREEN_TIMEOUT,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda r: r.screen_timeout,
        command_fn=lambda v: UmCommand.set_screen_timeout(round(v)),
    ),
    UmNumberDescription(
        key="record_threshold",
        translation_key="record_threshold",
        entity_category=EntityCategory.CONFIG,
        device_class=NumberDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        native_min_value=0,
        native_max_value=MAX_THRESHOLD_CENTIAMPS / 100,
        native_step=0.01,
        mode=NumberMode.BOX,
        value_fn=lambda r: r.record_threshold,
        command_fn=lambda v: UmCommand.set_threshold(round(v * 100)),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the settings; the TC66 has no remote settings."""
    runtime = entry.runtime_data
    if isinstance(runtime, UmRuntime):
        async_add_entities(UmNumber(runtime.coordinator, runtime.meter, d) for d in UM_NUMBERS)


class UmNumber(RdTechEntity[UmReading], NumberEntity):
    """A meter setting changed by a command byte."""

    entity_description: UmNumberDescription

    def __init__(
        self,
        coordinator: RdTechCoordinator[UmReading],
        meter: UmMeter,
        description: UmNumberDescription,
    ) -> None:
        """Bind the meter the command goes to."""
        super().__init__(coordinator, description)
        self._meter = meter

    @property
    def native_value(self) -> float:
        """Return the setting from the latest reading."""
        return self.entity_description.value_fn(self.coordinator.data)

    async def async_set_native_value(self, value: float) -> None:
        """Send the new setting, then refresh."""
        command = self.entity_description.command_fn(value)
        await self.coordinator.async_command(lambda: self._meter.send(command))
