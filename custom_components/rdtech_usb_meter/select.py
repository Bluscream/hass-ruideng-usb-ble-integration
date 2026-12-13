"""Data group selection on the UM25C and UM34C."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RdTechConfigEntry, RdTechCoordinator, UmRuntime
from .entity import RdTechEntity
from .protocol.meters import UmMeter
from .protocol.um import GROUP_COUNT, UmCommand, UmReading

PARALLEL_UPDATES = 1

DATA_GROUP = SelectEntityDescription(
    key="data_group",
    translation_key="data_group",
    options=[str(group) for group in range(GROUP_COUNT)],
)


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the group select where the model supports selecting a group directly."""
    runtime = entry.runtime_data
    if isinstance(runtime, UmRuntime) and runtime.coordinator.data.model.has_group_select:
        async_add_entities([DataGroupSelect(runtime.coordinator, runtime.meter)])


class DataGroupSelect(RdTechEntity[UmReading], SelectEntity):
    """The data group the meter accumulates into."""

    def __init__(self, coordinator: RdTechCoordinator[UmReading], meter: UmMeter) -> None:
        """Bind the meter the command goes to."""
        super().__init__(coordinator, DATA_GROUP)
        self._meter = meter

    @property
    def current_option(self) -> str:
        """Return the selected group."""
        return str(self.coordinator.data.selected_group)

    async def async_select_option(self, option: str) -> None:
        """Select a group, then refresh."""
        command = UmCommand.select_group(int(option))
        await self.coordinator.async_command(lambda: self._meter.send(command))
