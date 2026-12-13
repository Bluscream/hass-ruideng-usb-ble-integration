"""Sensors for every value the meters report."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import CONF_MODEL, Family
from .coordinator import RdTechConfigEntry, RdTechCoordinator, Reading, TcRuntime, UmRuntime
from .entity import RdTechEntity
from .protocol.rdusb import RdUsbReading
from .protocol.tc import GROUP_COUNT as TC_GROUP_COUNT
from .protocol.tc import TcReading
from .protocol.um import GROUP_COUNT as UM_GROUP_COUNT
from .protocol.um import ChargingMode, DataGroup, UmModel, UmReading

PARALLEL_UPDATES = 0

# Sensors that rarely change on their own stay enabled. Every live measurement and counter
# (voltage, current, groups, records, ...) changes with every poll and is disabled by default;
# enable the ones you need per entity. Existing registry entries keep their current state.
ENABLED_BY_DEFAULT = frozenset({"charging_mode", "screen", "selected_group"})

OHM = "Ω"
MILLIAMPERE_HOUR = "mAh"


@dataclass(frozen=True, kw_only=True)
class RdSensorDescription[R: Reading](SensorEntityDescription):
    """A sensor and how to read its value."""

    value_fn: Callable[[R], StateType]


def _electrical[R: Reading](
    voltage_precision: int, current_precision: int
) -> list[RdSensorDescription[R]]:
    """Sensors both families report with identical meaning."""
    return [
        RdSensorDescription[R](
            key="voltage",
            device_class=SensorDeviceClass.VOLTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            suggested_display_precision=voltage_precision,
            value_fn=lambda r: r.voltage,
        ),
        RdSensorDescription[R](
            key="current",
            device_class=SensorDeviceClass.CURRENT,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            suggested_display_precision=current_precision,
            value_fn=lambda r: r.current,
        ),
        RdSensorDescription[R](
            key="power",
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfPower.WATT,
            suggested_display_precision=3,
            value_fn=lambda r: r.power,
        ),
        RdSensorDescription[R](
            key="resistance",
            translation_key="resistance",
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=OHM,
            suggested_display_precision=1,
            value_fn=lambda r: r.resistance,
        ),
        RdSensorDescription[R](
            key="temperature",
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS,
            value_fn=lambda r: r.temperature_c,
        ),
        RdSensorDescription[R](
            key="data_plus",
            translation_key="data_plus",
            device_class=SensorDeviceClass.VOLTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            suggested_display_precision=2,
            value_fn=lambda r: r.data_plus,
        ),
        RdSensorDescription[R](
            key="data_minus",
            translation_key="data_minus",
            device_class=SensorDeviceClass.VOLTAGE,
            state_class=SensorStateClass.MEASUREMENT,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            suggested_display_precision=2,
            value_fn=lambda r: r.data_minus,
        ),
    ]


def _charge[R: Reading](
    key: str, translation_key: str, value_fn: Callable[[R], StateType], group: int | None = None
) -> RdSensorDescription[R]:
    # No charge device class exists; total_increasing still treats a cleared group as a reset.
    return RdSensorDescription[R](
        key=key,
        translation_key=translation_key,
        translation_placeholders={"group": str(group)} if group is not None else None,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=MILLIAMPERE_HOUR,
        value_fn=value_fn,
    )


def _energy[R: Reading](
    key: str, translation_key: str, value_fn: Callable[[R], StateType], group: int | None = None
) -> RdSensorDescription[R]:
    return RdSensorDescription[R](
        key=key,
        translation_key=translation_key,
        translation_placeholders={"group": str(group)} if group is not None else None,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.MILLIWATT_HOUR,
        value_fn=value_fn,
    )


def _group[R: UmReading | TcReading](index: int) -> list[RdSensorDescription[R]]:
    return [
        _charge(
            f"group_{index}_charge",
            "group_charge",
            lambda r: r.groups[index].charge_mah,
            index,
        ),
        _energy(
            f"group_{index}_energy",
            "group_energy",
            lambda r: r.groups[index].energy_mwh,
            index,
        ),
    ]


def _selected(reading: UmReading) -> DataGroup | None:
    """Return the selected data group, or None for an index the meter should not send."""
    if 0 <= reading.selected_group < len(reading.groups):
        return reading.groups[reading.selected_group]
    return None


UM_SPECIFIC: tuple[RdSensorDescription[UmReading], ...] = (
    RdSensorDescription[UmReading](
        key="temperature_f",
        translation_key="temperature_f",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        value_fn=lambda r: r.temperature_f,
    ),
    RdSensorDescription[UmReading](
        key="charging_mode",
        translation_key="charging_mode",
        device_class=SensorDeviceClass.ENUM,
        options=[mode.value for mode in ChargingMode if mode is not ChargingMode.UNKNOWN],
        value_fn=lambda r: (
            None if r.charging_mode is ChargingMode.UNKNOWN else r.charging_mode.value
        ),
    ),
    # Switching groups makes these jump both ways, so they are not cumulative totals.
    RdSensorDescription[UmReading](
        key="selected_group_charge",
        translation_key="selected_group_charge",
        native_unit_of_measurement=MILLIAMPERE_HOUR,
        value_fn=lambda r: g.charge_mah if (g := _selected(r)) else None,
    ),
    RdSensorDescription[UmReading](
        key="selected_group_energy",
        translation_key="selected_group_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.MILLIWATT_HOUR,
        value_fn=lambda r: g.energy_mwh if (g := _selected(r)) else None,
    ),
    _charge("record_charge", "record_charge", lambda r: r.record_charge_mah),
    _energy("record_energy", "record_energy", lambda r: r.record_energy_mwh),
    RdSensorDescription[UmReading](
        key="record_time",
        translation_key="record_time",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda r: r.record_time,
    ),
    RdSensorDescription[UmReading](
        key="screen",
        translation_key="screen",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda r: r.screen,
    ),
)

# The UM24C cannot select a group directly, so it gets a sensor instead of the select entity.
UM24C_SELECTED_GROUP = RdSensorDescription[UmReading](
    key="selected_group",
    translation_key="selected_group",
    value_fn=lambda r: r.selected_group,
)


def um_sensors(model: UmModel) -> list[RdSensorDescription[UmReading]]:
    """All sensors of a UM-series meter."""
    voltage_precision, current_precision = (3, 4) if model.high_resolution else (2, 3)
    descriptions: list[RdSensorDescription[UmReading]] = _electrical(
        voltage_precision, current_precision
    )
    descriptions += UM_SPECIFIC
    for index in range(UM_GROUP_COUNT):
        descriptions += _group(index)
    if not model.has_group_select:
        descriptions.append(UM24C_SELECTED_GROUP)
    return descriptions


def tc_sensors() -> list[RdSensorDescription[TcReading]]:
    """All sensors of a TC66/TC66C."""
    descriptions: list[RdSensorDescription[TcReading]] = _electrical(4, 5)
    for index in range(TC_GROUP_COUNT):
        descriptions += _group(index)
    return descriptions


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the sensors matching the meter's model and transport."""
    runtime = entry.runtime_data
    if isinstance(runtime, UmRuntime):
        um = runtime.coordinator
        async_add_entities(RdSensor(um, d) for d in um_sensors(um.data.model))
    elif isinstance(runtime, TcRuntime):
        tc = runtime.coordinator
        async_add_entities(RdSensor(tc, d) for d in tc_sensors())
    else:
        model = str(entry.data[CONF_MODEL])
        rd = runtime.coordinator
        async_add_entities(RdSensor(rd, d) for d in rdusb_sensors(runtime.family, model))


def rdusb_sensors(family: Family, model: str) -> list[RdSensorDescription[RdUsbReading]]:
    """Sensors for the values rd-usb relays, keyed like their direct-connection twins."""
    if family is Family.TC66:
        precision = (4, 5)
    elif model == UmModel.UM25C.name:
        precision = (3, 4)
    else:
        precision = (2, 3)
    descriptions: list[RdSensorDescription[RdUsbReading]] = _electrical(*precision)
    if family is Family.TC66:
        charge_key, energy_key, name_key, group = "group_0_charge", "group_0_energy", "group", 0
    else:
        charge_key, energy_key, name_key, group = "record_charge", "record_energy", "record", None
    descriptions += [
        _charge(
            charge_key,
            f"{name_key}_charge",
            lambda r: r.accumulated_charge_mah,
            group,
        ),
        _energy(
            energy_key,
            f"{name_key}_energy",
            lambda r: r.accumulated_energy_mwh,
            group,
        ),
    ]
    if family is Family.UM:
        descriptions.append(
            RdSensorDescription[RdUsbReading](
                key="charging_mode",
                translation_key="charging_mode",
                device_class=SensorDeviceClass.ENUM,
                options=[mode.value for mode in ChargingMode if mode is not ChargingMode.UNKNOWN],
                value_fn=lambda r: (
                    None
                    if r.charging_mode in {None, ChargingMode.UNKNOWN}
                    else r.charging_mode.value
                ),
            )
        )
    return descriptions


class RdSensor[R: Reading](RdTechEntity[R], SensorEntity):
    """A measured or accumulated value."""

    entity_description: RdSensorDescription[R]

    def __init__(
        self, coordinator: RdTechCoordinator[R], description: RdSensorDescription[R]
    ) -> None:
        """Bind the description."""
        super().__init__(coordinator, description)
        self._attr_entity_registry_enabled_default = description.key in ENABLED_BY_DEFAULT

    @property
    def native_value(self) -> StateType:
        """Return the value from the latest reading."""
        return self.entity_description.value_fn(self.coordinator.data)
