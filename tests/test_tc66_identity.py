"""One TC66 meter, one entry: the serial number identifies it across BLE and USB serial."""

from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ruideng_usb_meter.const import (
    CONF_FAMILY,
    CONF_SERIAL,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)

from .conftest import BleSim, MeterSim, setup_entry, tc66c_service_info

BLE_ADDRESS = "AA:BB:CC:DD:EE:FF"
SERIAL = "123456"


def _serial_entry(*, with_serial: bool = True) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"tc66_{SERIAL}",
        title="TC66C /dev/ttyACM0",
        data={
            CONF_TRANSPORT: Transport.SERIAL,
            CONF_FAMILY: Family.TC66,
            CONF_PORT: "/dev/ttyACM0",
            CONF_MODEL: "TC66C",
            **({CONF_SERIAL: SERIAL} if with_serial else {}),
        },
    )


async def test_ble_discovery_of_meter_set_up_over_serial(
    hass: HomeAssistant, ble_sim: BleSim
) -> None:
    entry = _serial_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=tc66c_service_info()
    )
    assert result["step_id"] == "bluetooth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured_other_transport"
    assert result["description_placeholders"] == {"title": "TC66C /dev/ttyACM0"}
    assert ble_sim.clients
    # The BLE address is now known, so the next advertisement aborts without a probe.
    assert entry.data[CONF_ADDRESS] == BLE_ADDRESS
    clients = len(ble_sim.clients)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_BLUETOOTH}, data=tc66c_service_info()
    )
    assert result["reason"] == "already_configured"
    assert len(ble_sim.clients) == clients
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_serial_setup_of_meter_set_up_over_ble(hass: HomeAssistant, sim: MeterSim) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id=BLE_ADDRESS,
        title="TC66C AA:BB:CC:DD:EE:FF",
        data={
            CONF_TRANSPORT: Transport.BLE,
            CONF_FAMILY: Family.TC66,
            CONF_ADDRESS: BLE_ADDRESS,
            CONF_MODEL: "TC66C",
            CONF_SERIAL: SERIAL,
        },
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "serial"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PORT: "/dev/ttyACM0", CONF_FAMILY: Family.TC66}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured_other_transport"
    assert sim.links
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_existing_entry_learns_serial_number_without_reload(
    hass: HomeAssistant, sim: MeterSim
) -> None:
    entry = _serial_entry(with_serial=False)
    await setup_entry(hass, entry)
    assert entry.data[CONF_SERIAL] == SERIAL
    # Learned before the update listener was registered: one link, opened once.
    assert len(sim.links) == 1
    assert sim.links[0].opens == 1
