"""Start and stop rd-usb's measurement from Home Assistant."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import RDUSB_SESSION_NAME
from .coordinator import RdTechConfigEntry, RdUsbRuntime
from .entity import RdTechEntity
from .protocol.rdusb import RdUsbReading, RdUsbStatus

PARALLEL_UPDATES = 1

RDUSB_CONNECTED = SwitchEntityDescription(key="rdusb_connected", translation_key="rdusb_connected")


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the switch for entries that read through rd-usb."""
    runtime = entry.runtime_data
    if isinstance(runtime, RdUsbRuntime):
        async_add_entities([RdUsbConnectedSwitch(runtime)])


class RdUsbConnectedSwitch(RdTechEntity[RdUsbReading], SwitchEntity):
    """On while rd-usb is connected (or connecting) to the meter.

    Its state comes from the rd-usb client, not from the coordinator: the coordinator fails
    whenever rd-usb is idle, which is exactly when this switch matters.
    """

    def __init__(self, runtime: RdUsbRuntime) -> None:
        """Bind the rd-usb client."""
        super().__init__(runtime.coordinator, RDUSB_CONNECTED)
        self._client = runtime.client

    async def async_added_to_hass(self) -> None:
        """Follow the client's status pushes."""
        await super().async_added_to_hass()
        self.async_on_remove(self._client.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Usable whenever rd-usb itself is reachable, whether or not it measures."""
        return self._client.server_connected

    @property
    def is_on(self) -> bool:
        """Return whether rd-usb is connected to the meter."""
        return self._client.status in {RdUsbStatus.CONNECTING, RdUsbStatus.CONNECTED}

    async def async_turn_on(self, **_kwargs: Any) -> None:  # noqa: ANN401 - signature fixed by Home Assistant.
        """Ask rd-usb to connect to the meter."""
        await self.coordinator.async_command(lambda: self._client.open_meter(RDUSB_SESSION_NAME))

    async def async_turn_off(self, **_kwargs: Any) -> None:  # noqa: ANN401 - signature fixed by Home Assistant.
        """Ask rd-usb to disconnect from the meter."""
        await self.coordinator.async_command(self._client.close_meter)
