"""Recording state of the UM-series meters."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RdTechConfigEntry, UmRuntime
from .entity import RdTechEntity
from .protocol.um import UmReading

PARALLEL_UPDATES = 0

RECORDING = BinarySensorEntityDescription(
    key="recording",
    translation_key="recording",
    device_class=BinarySensorDeviceClass.RUNNING,
)


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the recording sensor; the TC66 does not report one."""
    runtime = entry.runtime_data
    if isinstance(runtime, UmRuntime):
        async_add_entities([RecordingSensor(runtime.coordinator, RECORDING)])


class RecordingSensor(RdTechEntity[UmReading], BinarySensorEntity):
    """On while the current is above the recording threshold."""

    @property
    def is_on(self) -> bool:
        """Return whether the meter is recording."""
        return self.coordinator.data.recording
