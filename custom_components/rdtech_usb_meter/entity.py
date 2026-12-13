"""Base entity shared by every platform."""

from __future__ import annotations

from homeassistant.const import CONF_ADDRESS
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MODEL, DOMAIN, MANUFACTURER
from .coordinator import RdTechCoordinator
from .protocol.tc import TcReading
from .protocol.um import UmReading


class RdTechEntity[R: UmReading | TcReading](CoordinatorEntity[RdTechCoordinator[R]]):
    """An entity of one meter device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: RdTechCoordinator[R], description: EntityDescription) -> None:
        """Attach to the meter device; the first poll has already succeeded."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        base_id = entry.unique_id or entry.entry_id
        self.entity_description = description
        self._attr_unique_id = f"{base_id}_{description.key}"
        reading = coordinator.data
        address = entry.data.get(CONF_ADDRESS)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, base_id)},
            connections={(CONNECTION_BLUETOOTH, str(address))} if address else set(),
            manufacturer=MANUFACTURER,
            model=str(entry.data.get(CONF_MODEL) or _model_name(reading)),
            name=entry.title,
            sw_version=reading.firmware if isinstance(reading, TcReading) else None,
            serial_number=str(reading.serial_number) if isinstance(reading, TcReading) else None,
        )


def _model_name(reading: UmReading | TcReading) -> str:
    return reading.model.name if isinstance(reading, UmReading) else reading.model
