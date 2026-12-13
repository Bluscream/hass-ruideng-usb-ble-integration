"""Config and options flows."""

from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ruideng_usb_meter.const import (
    CONF_ADAPTER,
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_RELEASE_RDUSB,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)
from custom_components.ruideng_usb_meter.protocol.um import UmModel

from .conftest import BleSim, MeterSim, tc66c_service_info

DISCOVERED = "custom_components.ruideng_usb_meter.config_flow.async_discovered_service_info"


async def _start(hass: HomeAssistant, step: str) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["ble", "rfcomm", "serial", "rdusb"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )
    assert result["step_id"] == step
    return result["flow_id"]


async def test_serial_um(hass: HomeAssistant, sim: MeterSim) -> None:
    flow_id = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_PORT: "/dev/ttyUSB0", CONF_FAMILY: Family.UM}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "UM25C /dev/ttyUSB0"
    assert result["data"] == {
        CONF_TRANSPORT: Transport.SERIAL,
        CONF_FAMILY: Family.UM,
        CONF_PORT: "/dev/ttyUSB0",
        CONF_MODEL: "UM25C",
    }
    assert result["result"].unique_id == "serial_/dev/ttyUSB0"
    assert sim.links[0].closes == 1


async def test_serial_tc66_keyed_by_serial_number(hass: HomeAssistant, sim: MeterSim) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="tc66_123456",
        data={
            CONF_TRANSPORT: Transport.SERIAL,
            CONF_FAMILY: Family.TC66,
            CONF_PORT: "/dev/old",
            CONF_MODEL: "TC66",
        },
    ).add_to_hass(hass)
    flow_id = await _start(hass, "serial")
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_PORT: "/dev/ttyACM0", CONF_FAMILY: Family.TC66}
        )
    # The entry's update listener reloads it; the flow must not add a second reload.
    reload.assert_not_called()
    # Same meter on a renumbered port: the existing entry follows it.
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN)[0].data[CONF_PORT] == "/dev/ttyACM0"
    assert sim.writes[0] == b"getva"


@pytest.mark.parametrize("family", [Family.UM, Family.TC66])
async def test_serial_port_in_use_aborts_before_probe(
    hass: HomeAssistant, sim: MeterSim, family: Family
) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="serial_/dev/ttyUSB0",
        data={CONF_TRANSPORT: Transport.SERIAL, CONF_PORT: "/dev/ttyUSB0"},
    ).add_to_hass(hass)
    flow_id = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_PORT: "/dev/ttyUSB0", CONF_FAMILY: family}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # The existing entry's port was never touched.
    assert sim.links == []


async def test_serial_cannot_connect(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.silent = True
    flow_id = await _start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_PORT: "/dev/ttyUSB0", CONF_FAMILY: Family.UM}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_rfcomm_normalises_address(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.um.model = UmModel.UM34C
    flow_id = await _start(hass, "rfcomm")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_ADDRESS: "aa-bb-cc-dd-ee-ff", CONF_CHANNEL: 1}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "UM34C AA:BB:CC:DD:EE:FF"
    assert result["data"][CONF_ADDRESS] == "AA:BB:CC:DD:EE:FF"
    assert result["data"][CONF_MODEL] == "UM34C"


async def test_rfcomm_invalid_address(hass: HomeAssistant, sim: MeterSim) -> None:
    flow_id = await _start(hass, "rfcomm")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_ADDRESS: "not-a-mac", CONF_CHANNEL: 1}
    )
    assert result["errors"] == {CONF_ADDRESS: "invalid_address"}
    assert sim.links == []


async def test_rfcomm_already_configured(hass: HomeAssistant, sim: MeterSim) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="AA:BB:CC:DD:EE:FF").add_to_hass(hass)
    flow_id = await _start(hass, "rfcomm")
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_ADDRESS: "AA:BB:CC:DD:EE:FF", CONF_CHANNEL: 1}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert sim.links == []


async def test_bluetooth_discovery(hass: HomeAssistant, ble_sim: BleSim) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=tc66c_service_info()
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODEL] == "TC66C"
    assert result["result"].unique_id == "AA:BB:CC:DD:EE:FF"
    assert ble_sim.clients[0].disconnects == 1


async def test_bluetooth_discovery_out_of_range(hass: HomeAssistant, ble_sim: BleSim) -> None:
    ble_sim.in_range = False
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=tc66c_service_info()
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "cannot_connect"}


async def test_bluetooth_discovery_ignores_other_devices(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=tc66c_service_info(name="Kettle")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_supported"


async def test_ble_pick_from_list(hass: HomeAssistant, ble_sim: BleSim) -> None:
    infos = [tc66c_service_info(), tc66c_service_info(name="Kettle", address="11:22:33:44:55:66")]
    with patch(DISCOVERED, return_value=infos):
        flow_id = await _start(hass, "ble")
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_ADDRESS: "AA:BB:CC:DD:EE:FF"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert ble_sim.clients


async def test_ble_nothing_found(hass: HomeAssistant) -> None:
    with patch(DISCOVERED, return_value=[]):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "ble"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


async def test_options_flow(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    assert result["step_id"] == "settings"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 12}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_SCAN_INTERVAL: 12}


async def test_serial_um_keyed_by_stable_path(hass: HomeAssistant, sim: MeterSim) -> None:
    by_id = "/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0"
    with patch(
        "custom_components.ruideng_usb_meter.config_flow.get_serial_by_id", return_value=by_id
    ):
        flow_id = await _start(hass, "serial")
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_PORT: "/dev/ttyUSB0", CONF_FAMILY: Family.UM}
        )
    assert result["result"].unique_id == f"serial_{by_id}"
    assert result["data"][CONF_PORT] == by_id
    assert sim.links


def _rfcomm_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TRANSPORT: Transport.RFCOMM, CONF_ADDRESS: "00:16:A6:00:1C:E3"},
    )
    entry.add_to_hass(hass)
    return entry


async def _settings(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    return str(result["flow_id"])


async def test_options_adapter_for_rfcomm(hass: HomeAssistant) -> None:
    entry = _rfcomm_entry(hass)
    flow_id = await _settings(hass, entry)
    result = await hass.config_entries.options.async_configure(
        flow_id, {CONF_SCAN_INTERVAL: 10, CONF_ADAPTER: "not a mac"}
    )
    assert result["errors"] == {CONF_ADAPTER: "invalid_address"}
    result = await hass.config_entries.options.async_configure(
        flow_id, {CONF_SCAN_INTERVAL: 10, CONF_ADAPTER: "2c-cf-67-00-00-01"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_SCAN_INTERVAL: 10,
        CONF_ADAPTER: "2C:CF:67:00:00:01",
        CONF_RELEASE_RDUSB: True,
    }
    # Clearing the field drops the binding again.
    flow_id = await _settings(hass, entry)
    await hass.config_entries.options.async_configure(
        flow_id, {CONF_SCAN_INTERVAL: 10, CONF_ADAPTER: ""}
    )
    assert entry.options == {CONF_SCAN_INTERVAL: 10, CONF_RELEASE_RDUSB: True}


async def test_options_adapter_only_for_rfcomm(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TRANSPORT: Transport.SERIAL})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "settings"}
    )
    schema = result["data_schema"]
    assert schema is not None
    assert CONF_ADAPTER not in {str(key) for key in schema.schema}


async def test_options_keep_adapter_while_on_rdusb(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TRANSPORT: Transport.RDUSB},
        options={CONF_ADAPTER: "2C:CF:67:00:00:01"},
    )
    entry.add_to_hass(hass)
    flow_id = await _settings(hass, entry)
    await hass.config_entries.options.async_configure(flow_id, {CONF_SCAN_INTERVAL: 7})
    assert entry.options == {CONF_ADAPTER: "2C:CF:67:00:00:01", CONF_SCAN_INTERVAL: 7}
