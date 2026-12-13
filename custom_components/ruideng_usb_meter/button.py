"""Screen and data group buttons."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RdTechConfigEntry, RdTechCoordinator, TcRuntime, UmRuntime
from .entity import RdTechEntity
from .protocol.meters import TcMeter, UmMeter
from .protocol.tc import TcCommand, TcReading
from .protocol.um import UmCommand, UmModel, UmReading

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class RdButtonDescription[M: UmMeter | TcMeter](ButtonEntityDescription):
    """A button and the command it sends."""

    press_fn: Callable[[M], Awaitable[None]]


UM_BUTTONS: tuple[RdButtonDescription[UmMeter], ...] = (
    RdButtonDescription[UmMeter](
        key="next_screen",
        translation_key="next_screen",
        press_fn=lambda m: m.send(UmCommand.NEXT_SCREEN),
    ),
    RdButtonDescription[UmMeter](
        key="rotate_screen",
        translation_key="rotate_screen",
        entity_category=EntityCategory.CONFIG,
        press_fn=lambda m: m.send(UmCommand.ROTATE_SCREEN),
    ),
    RdButtonDescription[UmMeter](
        key="clear_group",
        translation_key="clear_group",
        press_fn=lambda m: m.send(UmCommand.CLEAR_GROUP),
    ),
)
UM_PREVIOUS_SCREEN = RdButtonDescription[UmMeter](
    key="previous_screen",
    translation_key="previous_screen",
    press_fn=lambda m: m.send(UmCommand.PREVIOUS_SCREEN_OR_NEXT_GROUP),
)
UM24C_NEXT_GROUP = RdButtonDescription[UmMeter](
    key="next_group",
    translation_key="next_group",
    press_fn=lambda m: m.send(UmCommand.PREVIOUS_SCREEN_OR_NEXT_GROUP),
)

TC_BUTTONS: tuple[RdButtonDescription[TcMeter], ...] = (
    RdButtonDescription[TcMeter](
        key="next_screen",
        translation_key="next_screen",
        press_fn=lambda m: m.send(TcCommand.NEXT_PAGE),
    ),
    RdButtonDescription[TcMeter](
        key="previous_screen",
        translation_key="previous_screen",
        press_fn=lambda m: m.send(TcCommand.PREVIOUS_PAGE),
    ),
    RdButtonDescription[TcMeter](
        key="rotate_screen",
        translation_key="rotate_screen",
        entity_category=EntityCategory.CONFIG,
        press_fn=lambda m: m.send(TcCommand.ROTATE_SCREEN),
    ),
)


def um_buttons(model: UmModel) -> list[RdButtonDescription[UmMeter]]:
    """Buttons of a UM-series meter; 0xF3 means something different on the UM24C."""
    return [*UM_BUTTONS, UM_PREVIOUS_SCREEN if model.has_previous_screen else UM24C_NEXT_GROUP]


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the buttons matching the meter's model."""
    runtime = entry.runtime_data
    if isinstance(runtime, UmRuntime):
        um = runtime.coordinator
        async_add_entities(RdButton(um, runtime.meter, d) for d in um_buttons(um.data.model))
    elif isinstance(runtime, TcRuntime):
        async_add_entities(RdButton(runtime.coordinator, runtime.meter, d) for d in TC_BUTTONS)


class RdButton[R: UmReading | TcReading, M: UmMeter | TcMeter](RdTechEntity[R], ButtonEntity):
    """Sends one command to the meter."""

    entity_description: RdButtonDescription[M]

    def __init__(
        self, coordinator: RdTechCoordinator[R], meter: M, description: RdButtonDescription[M]
    ) -> None:
        """Bind the meter the command goes to."""
        super().__init__(coordinator, description)
        self._meter: M = meter

    async def async_press(self) -> None:
        """Send the command, then refresh."""
        await self.coordinator.async_command(lambda: self.entity_description.press_fn(self._meter))
