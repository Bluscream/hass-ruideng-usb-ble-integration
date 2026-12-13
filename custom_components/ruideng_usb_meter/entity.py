"""Base entity shared by every platform."""

from __future__ import annotations

from homeassistant.const import CONF_ADDRESS
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_MODEL, DOMAIN, MANUFACTURER
from .coordinator import RdTechCoordinator, Reading
from .protocol.tc import TcReading


class RdTechEntity[R: Reading](CoordinatorEntity[RdTechCoordinator[R]]):
    """An entity of one meter device.

    The unique ID depends only on the entry and the entity key, never on the transport, so
    switching an entry between a direct connection and rd-usb keeps entity IDs and history.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: RdTechCoordinator[R], description: EntityDescription) -> None:
        """Attach to the meter device."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        base_id = entry.unique_id or entry.entry_id
        self.entity_description = description
        self._attr_unique_id = f"{base_id}_{description.key}"
        address = entry.data.get(CONF_ADDRESS)
        # Build the DeviceInfo in one go: HA deprecates mutating "connections" after construction.
        connections = {(CONNECTION_BLUETOOTH, str(address))} if address else set()
        device = DeviceInfo(
            identifiers={(DOMAIN, base_id)},
            connections=connections,
            manufacturer=MANUFACTURER,
            # Every entry stores the model; the config flow learns it from the first reading.
            model=str(entry.data[CONF_MODEL]),
            name=entry.title,
        )
        # Only a direct TC66 connection reports these; omit the keys otherwise so the
        # registry keeps the last known values instead of being cleared to None.
        reading = coordinator.data
        if isinstance(reading, TcReading):
            device["sw_version"] = reading.firmware
            device["serial_number"] = str(reading.serial_number)
        self._attr_device_info = device
