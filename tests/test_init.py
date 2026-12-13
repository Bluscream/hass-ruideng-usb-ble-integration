"""Setup, entities, commands, availability and unload."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_ADDRESS,
    CONF_MODEL,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    EVENT_HOMEASSISTANT_STOP,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.ruideng_usb_meter.const import (
    CONF_FAMILY,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)
from custom_components.ruideng_usb_meter.protocol.um import UmModel

from .conftest import BleSim, MeterSim, entity_id_of


async def _setup(hass: HomeAssistant, family: Family, unique_id: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=unique_id,
        title="Meter",
        data={
            CONF_TRANSPORT: Transport.SERIAL,
            CONF_FAMILY: family,
            CONF_PORT: "/dev/ttyUSB0",
            CONF_MODEL: "UM25C" if family is Family.UM else "TC66",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _keys(hass: HomeAssistant, entry: MockConfigEntry, platform: str) -> set[str]:
    prefix = f"{entry.unique_id}_"
    return {
        e.unique_id.removeprefix(prefix)
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == platform
    }


GROUP_KEYS = {f"group_{i}_{kind}" for i in range(10) for kind in ("charge", "energy")}
UM_SENSOR_KEYS = {
    "voltage",
    "current",
    "power",
    "resistance",
    "temperature",
    "temperature_f",
    "data_plus",
    "data_minus",
    "charging_mode",
    "selected_group_charge",
    "selected_group_energy",
    "record_charge",
    "record_energy",
    "record_time",
    "screen",
} | GROUP_KEYS


@pytest.mark.usefixtures("sim", "entity_registry_enabled_by_default")
async def test_um25c_entities_and_states(hass: HomeAssistant) -> None:
    entry = await _setup(hass, Family.UM, "um25c")
    assert entry.state is ConfigEntryState.LOADED
    assert _keys(hass, entry, "sensor") == UM_SENSOR_KEYS
    assert _keys(hass, entry, "binary_sensor") == {"recording"}
    assert _keys(hass, entry, "button") == {
        "next_screen",
        "previous_screen",
        "rotate_screen",
        "clear_group",
    }
    assert _keys(hass, entry, "number") == {"brightness", "screen_timeout", "record_threshold"}
    assert _keys(hass, entry, "select") == {"data_group"}

    voltage = hass.states.get(entity_id_of(hass, "sensor", entry, "voltage"))
    assert voltage is not None
    assert float(voltage.state) == pytest.approx(5.123)
    group = hass.states.get(entity_id_of(hass, "sensor", entry, "group_9_energy"))
    assert group is not None
    assert group.state == "900"
    assert group.attributes["friendly_name"] == "Meter Group 9 energy"
    assert group.attributes["state_class"] == "total_increasing"
    selected = hass.states.get(entity_id_of(hass, "sensor", entry, "selected_group_charge"))
    assert selected is not None
    assert selected.state == "30"
    mode = hass.states.get(entity_id_of(hass, "sensor", entry, "charging_mode"))
    assert mode is not None
    assert mode.state == "qc3"
    recording = hass.states.get(entity_id_of(hass, "binary_sensor", entry, "recording"))
    assert recording is not None
    assert recording.state == "on"
    data_group = hass.states.get(entity_id_of(hass, "select", entry, "data_group"))
    assert data_group is not None
    assert data_group.state == "3"

    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, "um25c"), entry.entry_id)
    assert device is not None
    assert device.model == "UM25C"
    assert device.manufacturer == "RuiDeng (RDTech)"


def _enabled(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, bool]:
    prefix = f"{entry.unique_id}_"
    return {
        f"{e.domain}.{e.unique_id.removeprefix(prefix)}": e.disabled_by is None
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


UM_ENABLED = {
    "sensor.charging_mode",
    "sensor.screen",
    "binary_sensor.recording",
    "button.next_screen",
    "button.previous_screen",
    "button.rotate_screen",
    "button.clear_group",
    "number.brightness",
    "number.screen_timeout",
    "number.record_threshold",
    "select.data_group",
}


@pytest.mark.real_entity_defaults
@pytest.mark.usefixtures("sim")
async def test_um_live_measurements_disabled_by_default(hass: HomeAssistant) -> None:
    entry = await _setup(hass, Family.UM, "um25c")
    enabled = _enabled(hass, entry)
    assert {key for key, on in enabled.items() if on} == UM_ENABLED
    # Every live value and counter is off until the user enables it.
    assert {key for key, on in enabled.items() if not on} == {
        f"sensor.{key}" for key in UM_SENSOR_KEYS - {"charging_mode", "screen"}
    }


@pytest.mark.real_entity_defaults
async def test_um24c_selected_group_enabled_by_default(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.um.model = UmModel.UM24C
    entry = await _setup(hass, Family.UM, "um24c")
    enabled = _enabled(hass, entry)
    assert enabled["sensor.selected_group"]
    assert enabled["button.next_group"]
    assert not enabled["sensor.voltage"]


@pytest.mark.real_entity_defaults
@pytest.mark.usefixtures("sim")
async def test_tc66_live_measurements_disabled_by_default(hass: HomeAssistant) -> None:
    entry = await _setup(hass, Family.TC66, "tc66")
    enabled = _enabled(hass, entry)
    assert {key for key, on in enabled.items() if on} == {
        "button.next_screen",
        "button.previous_screen",
        "button.rotate_screen",
    }


async def test_um24c_has_next_group_instead_of_select(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.um.model = UmModel.UM24C
    entry = await _setup(hass, Family.UM, "um24c")
    assert "next_group" in _keys(hass, entry, "button")
    assert "previous_screen" not in _keys(hass, entry, "button")
    assert _keys(hass, entry, "select") == set()
    assert "selected_group" in _keys(hass, entry, "sensor")


type ServiceCall = tuple[str, str, str, dict[str, object]]


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        (("button", "next_screen", "press", {}), b"\xf1"),
        (("button", "previous_screen", "press", {}), b"\xf3"),
        (("button", "rotate_screen", "press", {}), b"\xf2"),
        (("button", "clear_group", "press", {}), b"\xf4"),
        (("number", "brightness", "set_value", {"value": 2}), b"\xd2"),
        (("number", "screen_timeout", "set_value", {"value": 9}), b"\xe9"),
        (("number", "record_threshold", "set_value", {"value": 0.2}), b"\xc4"),
        (("select", "data_group", "select_option", {"option": "5"}), b"\xa5"),
    ],
)
async def test_um_commands(
    hass: HomeAssistant, sim: MeterSim, call: ServiceCall, expected: bytes
) -> None:
    platform, key, service, data = call
    entry = await _setup(hass, Family.UM, "um25c")
    before = len(sim.writes)
    await hass.services.async_call(
        platform,
        service,
        {"entity_id": entity_id_of(hass, platform, entry, key), **data},
        blocking=True,
    )
    await hass.async_block_till_done()
    # The command goes out, followed by a refresh poll.
    assert sim.writes[before] == expected
    assert sim.writes[before + 1 :] == [b"\xf0"]


async def test_unavailable_while_meter_silent(hass: HomeAssistant, sim: MeterSim) -> None:
    entry = await _setup(hass, Family.UM, "um25c")
    entity_id = entity_id_of(hass, "sensor", entry, "voltage")
    sim.silent = True
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_UNAVAILABLE
    sim.silent = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=20))
    await hass.async_block_till_done(wait_background_tasks=True)
    state = hass.states.get(entity_id)
    assert state is not None
    assert float(state.state) == pytest.approx(5.123)


async def test_setup_retries_when_meter_off(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.silent = True
    entry = await _setup(hass, Family.UM, "um25c")
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert all(not link.is_open for link in sim.links)


async def test_unload_closes_link(hass: HomeAssistant, sim: MeterSim) -> None:
    entry = await _setup(hass, Family.UM, "um25c")
    assert sim.links[-1].is_open
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not sim.links[-1].is_open


async def test_ha_stop_closes_link_and_stops_polling(hass: HomeAssistant, sim: MeterSim) -> None:
    entry = await _setup(hass, Family.UM, "um25c")
    assert sim.links[-1].opens == 1
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert not sim.links[-1].is_open
    links = len(sim.links)
    opens = sim.links[-1].opens
    # No later poll reopens the meter during shutdown.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(sim.links) == links
    assert sim.links[-1].opens == opens
    assert not sim.links[-1].is_open
    assert entry.state is ConfigEntryState.LOADED


async def test_link_closed_when_platform_setup_fails(hass: HomeAssistant, sim: MeterSim) -> None:
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", side_effect=RuntimeError("boom")
    ):
        entry = await _setup(hass, Family.UM, "um25c")
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert sim.links
    assert all(not link.is_open for link in sim.links)


async def test_tc66_serial(hass: HomeAssistant, sim: MeterSim) -> None:
    entry = await _setup(hass, Family.TC66, "tc66_123456")
    sensors = _keys(hass, entry, "sensor")
    assert sensors == {
        "voltage",
        "current",
        "power",
        "resistance",
        "temperature",
        "data_plus",
        "data_minus",
        "group_0_charge",
        "group_0_energy",
        "group_1_charge",
        "group_1_energy",
    }
    assert _keys(hass, entry, "button") == {"next_screen", "previous_screen", "rotate_screen"}
    assert _keys(hass, entry, "number") == set()
    assert _keys(hass, entry, "select") == set()
    assert _keys(hass, entry, "binary_sensor") == set()
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "tc66_123456"), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "1.14"
    assert device.serial_number == "123456"
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id_of(hass, "button", entry, "rotate_screen")},
        blocking=True,
    )
    assert b"rotat" in sim.writes


async def test_tc66c_ble(hass: HomeAssistant, ble_sim: BleSim) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="AA:BB:CC:DD:EE:FF",
        title="TC66C",
        data={
            CONF_TRANSPORT: Transport.BLE,
            CONF_FAMILY: Family.TC66,
            CONF_ADDRESS: "AA:BB:CC:DD:EE:FF",
            CONF_MODEL: "TC66C",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    power = hass.states.get(entity_id_of(hass, "sensor", entry, "power"))
    assert power is not None
    assert float(power.state) == pytest.approx(6.325)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "AA:BB:CC:DD:EE:FF"), entry.entry_id
    )
    assert device is not None
    assert device.model == "TC66C"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert ble_sim.clients[0].disconnects == 1


async def test_poll_interval_change_applies_without_reload(
    hass: HomeAssistant, sim: MeterSim
) -> None:
    entry = await _setup(hass, Family.UM, "um25c")
    opens = sim.links[-1].opens
    with patch.object(hass.config_entries, "async_reload") as reload:
        hass.config_entries.async_update_entry(entry, options={CONF_SCAN_INTERVAL: 42})
        await hass.async_block_till_done()
    reload.assert_not_called()
    assert entry.runtime_data.coordinator.update_interval == timedelta(seconds=42)
    assert sim.links[-1].opens == opens
    # Any other change still reloads.
    with patch.object(hass.config_entries, "async_reload") as reload:
        hass.config_entries.async_update_entry(
            entry, options={CONF_SCAN_INTERVAL: 42, "release_rdusb": False}
        )
        await hass.async_block_till_done()
    reload.assert_called_once()
