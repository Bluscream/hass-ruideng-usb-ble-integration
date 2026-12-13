"""Reconfigure: new connection details for an existing entry, probed before saving."""

from typing import Any

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ruideng_usb_meter.const import (
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_RDUSB_URL,
    CONF_RELEASE_RDUSB,
    CONF_SERIAL,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)
from custom_components.ruideng_usb_meter.protocol.um import UmModel

from .conftest import MAC, RDUSB_BASE, MeterSim, RdUsbSim, setup_entry
from .rdusb_fakes import index_html


def _rfcomm_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="UM34C",
        data={
            CONF_TRANSPORT: Transport.RFCOMM,
            CONF_FAMILY: Family.UM,
            CONF_ADDRESS: MAC,
            CONF_CHANNEL: 1,
            CONF_MODEL: "UM34C",
        },
        options={CONF_RELEASE_RDUSB: False},
    )


async def _reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, form: dict[str, Any]
) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    await hass.async_block_till_done()
    return dict(result)


async def test_rfcomm_channel_change(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.um.model = UmModel.UM34C
    entry = _rfcomm_entry()
    await setup_entry(hass, entry)
    result = await _reconfigure(hass, entry, {CONF_ADDRESS: MAC.lower(), CONF_CHANNEL: 2})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CHANNEL] == 2
    assert entry.unique_id == MAC
    assert entry.state is ConfigEntryState.LOADED
    # The entry's own link was closed before the probe opened another one.
    assert all(link.opens == 1 for link in sim.links)
    assert not any(link.is_open for link in sim.links[:-1])


async def test_failed_probe_keeps_entry(hass: HomeAssistant, sim: MeterSim) -> None:
    sim.um.model = UmModel.UM34C
    entry = _rfcomm_entry()
    await setup_entry(hass, entry)
    sim.silent = True
    result = await _reconfigure(hass, entry, {CONF_ADDRESS: MAC, CONF_CHANNEL: 3})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_CHANNEL] == 1
    # Set up again, not left unloaded (it retries while the meter is silent).
    assert entry.state is not ConfigEntryState.NOT_LOADED


async def test_invalid_and_taken_address(hass: HomeAssistant, sim: MeterSim) -> None:
    entry = _rfcomm_entry()
    await setup_entry(hass, entry)
    MockConfigEntry(domain=DOMAIN, unique_id="AA:BB:CC:DD:EE:FF").add_to_hass(hass)
    result = await _reconfigure(hass, entry, {CONF_ADDRESS: "nope", CONF_CHANNEL: 1})
    assert result["errors"] == {CONF_ADDRESS: "invalid_address"}
    result = await _reconfigure(hass, entry, {CONF_ADDRESS: "aa:bb:cc:dd:ee:ff", CONF_CHANNEL: 1})
    assert result["errors"] == {CONF_ADDRESS: "meter_configured"}
    assert sim.links[0].opens == 1


@pytest.mark.usefixtures("sim")
async def test_tc66_serial_port_must_be_same_meter(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="tc66_999999",
        title="TC66",
        data={
            CONF_TRANSPORT: Transport.SERIAL,
            CONF_FAMILY: Family.TC66,
            CONF_PORT: "/dev/ttyACM0",
            CONF_MODEL: "TC66",
            CONF_SERIAL: "999999",
        },
    )
    entry.add_to_hass(hass)
    # The simulated TC66 reports serial 123456: another unit.
    result = await _reconfigure(hass, entry, {CONF_PORT: "/dev/ttyACM1"})
    assert result["errors"] == {"base": "wrong_meter"}
    assert entry.data[CONF_PORT] == "/dev/ttyACM0"


async def test_rdusb_url_change(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    new_url = "http://nas.local:5010/"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        title="UM34C via rd-usb",
        data={
            CONF_TRANSPORT: Transport.RDUSB,
            CONF_FAMILY: Family.UM,
            CONF_MODEL: "UM34C",
            CONF_RDUSB_URL: RDUSB_BASE,
        },
    )
    await setup_entry(hass, entry)
    rdusb.http.get(new_url, text=index_html(status="Connected"))
    result = await _reconfigure(hass, entry, {CONF_RDUSB_URL: "nas.local:5010"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_RDUSB_URL] == new_url
    assert entry.unique_id == "rdusb_nas:5010"
    rdusb.http.get("http://gone:1/", status=502)
    result = await _reconfigure(hass, entry, {CONF_RDUSB_URL: "http://gone:1/"})
    assert result["errors"] == {"base": "cannot_connect_rdusb"}
