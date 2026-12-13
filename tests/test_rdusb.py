"""rd-usb transport: flows, discovery, pushed updates, the connect switch and transport switching."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Any
from unittest.mock import ANY, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_HASSIO,
    SOURCE_USER,
    SOURCE_ZEROCONF,
    ConfigEntryState,
)
from homeassistant.const import CONF_ADDRESS, CONF_PORT, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from yarl import URL

from custom_components.ruideng_usb_meter.const import (
    CONF_CHANNEL,
    CONF_DIRECT_TRANSPORT,
    CONF_FAMILY,
    CONF_MODEL,
    CONF_RDUSB_URL,
    CONF_RELEASE_RDUSB,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)
from custom_components.ruideng_usb_meter.ownership import issue_id
from custom_components.ruideng_usb_meter.protocol.errors import RdTechError, TransportError
from custom_components.ruideng_usb_meter.protocol.rdusb import RdUsbClient, RdUsbStatus
from custom_components.ruideng_usb_meter.protocol.um import UmModel

from .conftest import MeterSim
from .rdusb_fakes import (
    LIVE_INDEX,
    LIVE_UPDATES,
    FakeSocket,
    SocketFactory,
    index_html,
    update_payload,
)

BASE = "http://nas:5010/"
SWITCH = "custom_components.ruideng_usb_meter.switch"


@dataclass
class RdUsbSim:
    """A simulated rd-usb server: its start page and its Socket.IO connections."""

    sockets: SocketFactory
    http: AiohttpClientMocker

    def serve(self, version: str = "UM34C", status: str = "Connected", url: str = BASE) -> None:
        self.http.clear_requests()
        self.http.get(url, text=index_html(version=version, status=status))


@pytest.fixture
def rdusb(aioclient_mock: AiohttpClientMocker) -> Generator[RdUsbSim]:
    factory = SocketFactory()
    with patch("custom_components.ruideng_usb_meter.protocol.rdusb.socketio.AsyncClient", factory):
        simulator = RdUsbSim(factory, aioclient_mock)
        simulator.serve()
        yield simulator


def _rdusb_entry(model: str = "UM34C", family: Family = Family.UM) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        title="Meter",
        data={
            CONF_TRANSPORT: Transport.RDUSB,
            CONF_FAMILY: family,
            CONF_MODEL: model,
            CONF_RDUSB_URL: BASE,
        },
    )


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(hass: HomeAssistant, platform: str, entry: MockConfigEntry, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.unique_id}_{key}")
    assert entity_id is not None, f"{platform} {key} missing"
    return entity_id


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


# Config flow


@pytest.mark.usefixtures("rdusb")
async def test_manual_url(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rdusb"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: "nas:5010"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "UM34C via rd-usb (nas)"
    assert result["data"] == {
        CONF_TRANSPORT: Transport.RDUSB,
        CONF_FAMILY: Family.UM,
        CONF_MODEL: "UM34C",
        CONF_RDUSB_URL: BASE,
    }
    assert result["result"].unique_id == "rdusb_nas:5010"


async def test_manual_url_errors(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rdusb"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: "ftp://nas"}
    )
    assert result["errors"] == {CONF_RDUSB_URL: "invalid_url"}
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text="<html>not rd-usb</html>")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: BASE}
    )
    assert result["errors"] == {"base": "cannot_connect_rdusb"}


def _zeroconf(
    properties: dict[str, str], service_type: str = "_rd-usb._tcp.local."
) -> ZeroconfServiceInfo:
    return ZeroconfServiceInfo(
        ip_address=ip_address("192.0.2.11"),
        ip_addresses=[ip_address("192.0.2.11")],
        port=5010,
        hostname="nas.local.",
        type=service_type,
        name=f"rd-usb.{service_type}",
        properties=properties,
    )


async def test_zeroconf_discovery(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.serve(version="TC66C", url="http://192.0.2.11:5010/meters/")
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_ZEROCONF},
        data=_zeroconf({"version": "2.0", "path": "/meters", "ingress": "0"}),
    )
    assert result["step_id"] == "rdusb_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The path is part of the identity: two rd-usb instances may share a host and port.
    assert result["result"].unique_id == "rdusb_nas.local:5010/meters"
    assert result["data"][CONF_RDUSB_URL] == "http://192.0.2.11:5010/meters/"
    assert result["data"][CONF_FAMILY] == Family.TC66


async def test_zeroconf_updates_host_of_discovered_entry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        source=SOURCE_ZEROCONF,
        unique_id="rdusb_nas.local:5010",
        data={CONF_RDUSB_URL: "http://192.0.2.99:5010/"},
    )
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_zeroconf({})
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_RDUSB_URL] == "http://192.0.2.11:5010/"
    # The entry's own update listener reloads it; the flow must not schedule a second reload.
    reload.assert_not_called()


async def test_zeroconf_leaves_manual_entry_alone(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        source=SOURCE_USER,
        unique_id="rdusb_nas.local:5010",
        data={CONF_RDUSB_URL: "https://nas.local:5010/"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_zeroconf({})
    )
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_RDUSB_URL] == "https://nas.local:5010/"


INGRESS = "/api/hassio_ingress/AbC123token/"


async def test_zeroconf_ingress_uses_token_as_identity(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    rdusb.serve(url=f"http://192.0.2.11:5010{INGRESS}")
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_ZEROCONF},
        data=_zeroconf({"version": "2.0", "path": INGRESS, "ingress": "1"}),
    )
    assert result["step_id"] == "rdusb_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "rdusb_ingress_AbC123token"
    assert result["data"][CONF_RDUSB_URL] == f"http://192.0.2.11:5010{INGRESS}"


async def test_hassio_ingress_matches_zeroconf_identity(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        source=SOURCE_ZEROCONF,
        unique_id="rdusb_ingress_AbC123token",
        data={CONF_RDUSB_URL: f"http://192.0.2.11:5010{INGRESS}"},
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_HASSIO},
        data=HassioServiceInfo(
            config={"host": "homeassistant", "port": 8123, "path": INGRESS},
            name="rd-usb",
            slug="a0d7b954_rd-usb",
            uuid="0123456789abcdef",
        ),
    )
    assert result["reason"] == "already_configured"


async def test_page_without_selected_model_asks_for_it(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text=LIVE_INDEX)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rdusb"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: BASE}
    )
    assert result["step_id"] == "rdusb_model"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MODEL: "UM34C"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODEL] == "UM34C"
    assert result["data"][CONF_FAMILY] == Family.UM


async def test_live_server_updates_feed_entities(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text=LIVE_INDEX)
    entry = _rdusb_entry()
    await _setup(hass, entry)
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    assert _state(hass, switch) == STATE_ON
    for payload in LIVE_UPDATES:
        await rdusb.sockets.last.fire("update", payload)
    await hass.async_block_till_done(wait_background_tasks=True)
    # The sensor shows the last of the recorded updates.
    assert float(_state(hass, _entity_id(hass, "sensor", entry, "current"))) == pytest.approx(1.038)
    assert _state(hass, _entity_id(hass, "sensor", entry, "charging_mode")) == "dcp_1_5a"
    # The live page names no meter type and runs UM34C-Serial on /dev/rfcomm0: opening it as the
    # entry's plain UM34C would switch rd-usb to Bluetooth, so the -Serial option is sent.
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert rdusb.sockets.last.emitted == [
        ("open", {"version": "UM34C-Serial", "name": ANY, "rate": 2.0})
    ]


async def test_unmarked_page_without_matching_option_refuses(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text=LIVE_INDEX.replace('value="UM34C-Serial"', 'value="Other"'))
    client = RdUsbClient(
        URL(BASE), async_get_clientsession(hass), stale_after=30, model_hint="UM34C"
    )
    await client.start()
    with pytest.raises(RdTechError, match="select the model in rd-usb"):
        await client.open_meter("Home Assistant")
    assert rdusb.sockets.last.emitted == []


async def test_open_without_marked_model_uses_entry_model(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    # No serial port configured: the entry's model is rd-usb's Bluetooth option of that type.
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text=LIVE_INDEX.replace('value="/dev/rfcomm0"', 'value=""'))
    client = RdUsbClient(
        URL(BASE), async_get_clientsession(hass), stale_after=30, model_hint="UM34C"
    )
    await client.start()
    await client.open_meter("Home Assistant")
    assert rdusb.sockets.last.emitted == [("open", {"version": "UM34C", "name": ANY, "rate": 2.0})]


async def test_open_keeps_rate_above_minimum(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.http.clear_requests()
    page = index_html().replace('<option value="1" selected>', '<option value="1">')
    rdusb.http.get(BASE, text=page.replace('<option value="5">', '<option value="5" selected>'))
    client = RdUsbClient(URL(BASE), async_get_clientsession(hass), stale_after=30)
    await client.start()
    await client.open_meter("Home Assistant")
    assert rdusb.sockets.last.emitted == [("open", {"version": "UM34C", "name": ANY, "rate": 5.0})]


async def test_zeroconf_skips_server_used_by_switched_entry(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN, unique_id="um34c_meter", data={CONF_RDUSB_URL: "http://192.0.2.11:5010/"}
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_zeroconf({})
    )
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("properties", "service_type", "reason"),
    [
        ({}, "_http._tcp.local.", "not_supported"),
    ],
)
async def test_zeroconf_rejects(
    hass: HomeAssistant, properties: dict[str, str], service_type: str, reason: str
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_zeroconf(properties, service_type)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_zeroconf_generic_http_with_txt(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.serve(url="http://192.0.2.11:5010/")
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_ZEROCONF},
        data=_zeroconf({"service": "rd-usb"}, "_http._tcp.local."),
    )
    assert result["step_id"] == "rdusb_confirm"


async def test_hassio_discovery(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.serve(url="http://a0d7b954-rd-usb:5000/")
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_HASSIO},
        data=HassioServiceInfo(
            config={"host": "a0d7b954-rd-usb", "port": 5000},
            name="RuiDeng USB meter (rd-usb)",
            slug="a0d7b954_rd-usb",
            uuid="0123456789abcdef",
        ),
    )
    assert result["step_id"] == "rdusb_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "rdusb_a0d7b954-rd-usb:5000"
    assert result["data"][CONF_RDUSB_URL] == "http://a0d7b954-rd-usb:5000/"


async def test_zeroconf_title_is_service_instance_name(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    rdusb.serve(url="http://192.0.2.11:5010/")
    info = _zeroconf({})
    info.name = "rd-usb on nas._rd-usb._tcp.local."
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=info
    )
    assert result["step_id"] == "rdusb_confirm"
    flow = hass.config_entries.flow.async_get(result["flow_id"])
    assert flow["context"]["title_placeholders"] == {"name": "rd-usb on nas"}
    # The identity is still the host.
    assert flow["context"]["unique_id"] == "rdusb_nas.local:5010"


MAC = "00:16:A6:00:1C:E3"


@pytest.mark.parametrize(
    ("meters", "offered"),
    [
        (f"UM34C@{MAC.lower()}", False),
        (f"{MAC},AA:BB:CC:DD:EE:FF", True),
        ("", True),
    ],
)
async def test_zeroconf_skips_server_whose_meters_are_configured(
    hass: HomeAssistant, rdusb: RdUsbSim, meters: str, *, offered: bool
) -> None:
    rdusb.serve(url="http://192.0.2.11:5010/")
    MockConfigEntry(domain=DOMAIN, unique_id=MAC, data={CONF_ADDRESS: MAC}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_zeroconf({"meters": meters})
    )
    if offered:
        assert result["step_id"] == "rdusb_confirm"
    else:
        assert result["reason"] == "already_configured"


async def test_hassio_skips_addon_whose_meters_are_configured(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    rdusb.serve(url="http://a0d7b954-rd-usb:5000/")
    MockConfigEntry(domain=DOMAIN, unique_id="rdusb_x:1", data={CONF_ADDRESS: MAC}).add_to_hass(
        hass
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_HASSIO},
        data=HassioServiceInfo(
            config={"host": "a0d7b954-rd-usb", "port": 5000, "meters": [MAC]},
            name="RD-USB",
            slug="a0d7b954_rd-usb",
            uuid="0123456789abcdef",
        ),
    )
    assert result["reason"] == "already_configured"


async def test_hassio_aborts_when_addon_url_is_refused(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    # Live: the add-on announced its ingress path, which answers 403 to Home Assistant itself.
    rdusb.http.clear_requests()
    rdusb.http.get(f"http://local-rd-usb:45010{INGRESS}", status=403)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_HASSIO},
        data=HassioServiceInfo(
            config={"host": "local-rd-usb", "port": 45010, "path": INGRESS},
            name="RD-USB (RuiDeng USB meters)",
            slug="local_rd-usb",
            uuid="0123456789abcdef",
        ),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_connect_rdusb"


async def test_discovered_server_gone_before_confirm(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get("http://192.0.2.11:5010/", status=502)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=_zeroconf({})
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "cannot_connect_rdusb"}


# Runtime


RDUSB_UM_SENSORS = {
    "voltage",
    "current",
    "power",
    "resistance",
    "temperature",
    "data_plus",
    "data_minus",
    "record_charge",
    "record_energy",
    "charging_mode",
}


async def test_pushed_updates(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    entry = _rdusb_entry()
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    socket = rdusb.sockets.last
    assert socket.connects == [("http://nas:5010", "socket.io")]
    keys = {
        e.unique_id.removeprefix("rdusb_nas:5010_")
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    assert keys == RDUSB_UM_SENSORS | {"rdusb_connected"}
    # D+ and D- must not slug to the same name (which made one of them "..._2").
    assert _entity_id(hass, "sensor", entry, "data_plus") == "sensor.meter_data_plus_voltage"
    assert _entity_id(hass, "sensor", entry, "data_minus") == "sensor.meter_data_minus_voltage"

    voltage = _entity_id(hass, "sensor", entry, "voltage")
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    # Connected, but nothing measured yet.
    assert _state(hass, voltage) == STATE_UNAVAILABLE
    assert _state(hass, switch) == STATE_ON

    await socket.fire("update", update_payload(voltage=5.07))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(_state(hass, voltage)) == pytest.approx(5.07)
    assert _state(hass, _entity_id(hass, "sensor", entry, "charging_mode")) == "qc2"
    assert _state(hass, _entity_id(hass, "sensor", entry, "record_energy")) == "760.0"

    await socket.fire("disconnected")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, voltage) == STATE_UNAVAILABLE
    assert _state(hass, switch) == STATE_OFF

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not socket.connected
    assert socket.shutdowns == 1


@pytest.mark.real_entity_defaults
async def test_rdusb_defaults_enable_only_switch_and_mode(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    entry = _rdusb_entry()
    await _setup(hass, entry)
    enabled = {
        f"{e.domain}.{e.unique_id.removeprefix('rdusb_nas:5010_')}"
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.disabled_by is None
    }
    assert enabled == {"switch.rdusb_connected", "sensor.charging_mode"}
    assert rdusb.sockets.last.connected


async def test_switch_starts_and_stops_rdusb(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.serve(status="Disconnected")
    entry = _rdusb_entry()
    await _setup(hass, entry)
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    assert _state(hass, switch) == STATE_OFF
    socket = rdusb.sockets.last
    socket.replies = {"open": ["connected"], "close": ["disconnecting", "disconnected"]}
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert socket.emitted == [("open", {"version": "UM34C", "name": "2026-12-13", "rate": 2.0})]
    assert _state(hass, switch) == STATE_ON
    with patch(f"{SWITCH}.RETAKE_WINDOW", 0.05):
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert socket.emitted[-1] == ("close", None)
    assert _state(hass, switch) == STATE_OFF
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry)) is None


async def test_switch_off_reports_rdusb_reconnecting_after_close(
    hass: HomeAssistant, rdusb: RdUsbSim, caplog: pytest.LogCaptureFixture
) -> None:
    """rd-usb reconnects right after our close (e.g. a watchdog): fail loudly, raise the issue."""
    entry = _rdusb_entry()
    await _setup(hass, entry)
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    assert _state(hass, switch) == STATE_ON
    socket = rdusb.sockets.last
    socket.replies = {"close": ["disconnecting", "disconnected", "connecting", "connected"]}
    with (
        patch(f"{SWITCH}.RETAKE_WINDOW", 0.2),
        pytest.raises(HomeAssistantError) as raised,
    ):
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert raised.value.translation_key == "meter_retaken"
    assert raised.value.translation_placeholders == {"holder": "http://nas:5010/"}
    assert socket.emitted == [("close", None)]
    assert _state(hass, switch) == STATE_ON
    assert "reconnected to Meter right after Home Assistant closed" in caplog.text
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry))
    assert issue is not None
    assert issue.translation_key == "meter_retaken"
    assert issue.translation_placeholders == {"meter": "Meter", "holder": "http://nas:5010/"}

    # Turning it on again is a deliberate choice for rd-usb and clears the issue.
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry)) is None


async def test_switch_off_reports_close_never_confirmed(
    hass: HomeAssistant, rdusb: RdUsbSim
) -> None:
    entry = _rdusb_entry()
    await _setup(hass, entry)
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    with (
        patch(f"{SWITCH}.CLOSE_TIMEOUT", 0.05),
        pytest.raises(HomeAssistantError) as raised,
    ):
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
    assert raised.value.translation_key == "meter_held"
    assert rdusb.sockets.last.emitted == [("close", None)]
    assert _state(hass, switch) == STATE_ON


async def test_tc66_via_rdusb_uses_group_0_keys(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.serve(version="TC66C")
    entry = _rdusb_entry("TC66C", Family.TC66)
    await _setup(hass, entry)
    await rdusb.sockets.last.fire("update", update_payload())
    await hass.async_block_till_done(wait_background_tasks=True)
    charge = _entity_id(hass, "sensor", entry, "group_0_charge")
    assert _state(hass, charge) == "150.0"
    state = hass.states.get(charge)
    assert state is not None
    assert state.attributes["friendly_name"] == "Meter Group 0 charge"


async def test_unreachable_server_retries(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, status=503)
    entry = _rdusb_entry()
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_socket_failure_retries(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.sockets.fail_connect = True
    entry = _rdusb_entry()
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_client_rejects_stale_and_idle_data(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    client = RdUsbClient(URL(BASE), async_get_clientsession(hass), stale_after=30)
    with pytest.raises(TransportError, match="Not connected"):
        await client.read()
    await client.start()
    with pytest.raises(TransportError, match="no measurement"):
        await client.read()
    await rdusb.sockets.last.fire("update", update_payload())
    assert (await client.read()).voltage == pytest.approx(5.12)
    client._received -= 31
    with pytest.raises(TransportError, match="no measurement in the last 30 s"):
        await client.read()
    await rdusb.sockets.last.fire("disconnecting")
    assert client.status is RdUsbStatus.DISCONNECTING
    with pytest.raises(TransportError, match="disconnecting"):
        await client.read()
    await rdusb.sockets.last.fire("update", "{broken")
    assert client.status is RdUsbStatus.DISCONNECTING


# Switching an existing entry between transports


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_switch_direct_entry_to_rdusb_and_back(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    # The direct link must be released before rd-usb is contacted for the meter.
    links_open_at_connect: list[bool] = []
    real_factory = rdusb.sockets.__call__

    def factory(**kwargs: object) -> FakeSocket:
        socket = real_factory(**kwargs)
        connect = socket.connect

        async def checked_connect(url: str, **options: Any) -> None:  # noqa: ANN401 - pass-through.
            links_open_at_connect.append(any(link.is_open for link in sim.links))
            await connect(url, **options)

        socket.connect = checked_connect  # type: ignore[method-assign]
        return socket

    rdusb_factory = patch(
        "custom_components.ruideng_usb_meter.protocol.rdusb.socketio.AsyncClient", factory
    )
    rdusb_factory.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="serial_/dev/ttyUSB0",
        title="Meter",
        data={
            CONF_TRANSPORT: Transport.SERIAL,
            CONF_FAMILY: Family.UM,
            CONF_PORT: "/dev/ttyUSB0",
            CONF_MODEL: "UM25C",
        },
    )
    await _setup(hass, entry)
    voltage = _entity_id(hass, "sensor", entry, "voltage")
    group = _entity_id(hass, "sensor", entry, "group_5_energy")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "use_rdusb"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_rdusb"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: BASE}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB
    assert entry.data[CONF_DIRECT_TRANSPORT] == Transport.SERIAL
    rdusb_factory.stop()
    # The hand-over client and the entry's own client: both after the direct link closed.
    assert links_open_at_connect == [False, False]
    assert entry.state is ConfigEntryState.LOADED

    await rdusb.sockets.last.fire("update", update_payload(voltage=5.2))
    await hass.async_block_till_done(wait_background_tasks=True)
    # Same entity, now fed by rd-usb; values rd-usb lacks keep their entity but are unavailable.
    assert _entity_id(hass, "sensor", entry, "voltage") == voltage
    assert float(_state(hass, voltage)) == pytest.approx(5.2)
    assert _state(hass, group) == STATE_UNAVAILABLE

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "use_direct"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TRANSPORT] == Transport.SERIAL
    assert CONF_DIRECT_TRANSPORT not in entry.data
    assert float(_state(hass, voltage)) == pytest.approx(5.123)
    assert _state(hass, group) == "500"


@pytest.mark.real_entity_defaults
async def test_transport_switch_keeps_user_choices_and_adds_rdusb_switch(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    entry = MockConfigEntry(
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
    sim.um.model = UmModel.UM34C
    await _setup(hass, entry)
    registry = er.async_get(hass)
    mode = _entity_id(hass, "sensor", entry, "charging_mode")
    registry.async_update_entity(mode, disabled_by=er.RegistryEntryDisabler.USER)
    voltage = _entity_id(hass, "sensor", entry, "voltage")
    registry.async_update_entity(voltage, disabled_by=None)
    assert registry.async_get_entity_id("switch", DOMAIN, f"{MAC}_rdusb_connected") is None
    rdusb.serve(version="UM34C")

    def snapshot() -> dict[str, er.RegistryEntryDisabler | None]:
        return {
            e.entity_id: e.disabled_by
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if e.domain != "switch"
        }

    before = snapshot()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_rdusb"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: BASE}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert snapshot() == before
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    assert registry.async_get(switch) is not None
    assert registry.async_get(switch).disabled_by is None  # type: ignore[union-attr]
    assert _state(hass, switch) == STATE_ON

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM
    assert snapshot() == before
    # In direct mode nothing provides the switch any more.
    assert _state(hass, switch) == STATE_UNAVAILABLE


def _rfcomm_entry(sim: MeterSim) -> MockConfigEntry:
    sim.um.model = UmModel.UM34C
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


async def _use_rdusb(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_rdusb"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: BASE}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return dict(result)


async def test_use_rdusb_hands_meter_to_idle_server(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    """Live: rd-usb idle with `UM34C Serial` on /dev/rfcomm0; nothing ever sent `open`."""
    rdusb.http.clear_requests()
    page = LIVE_INDEX.replace('id="status">Connected<', 'id="status">Disconnected<')
    assert page != LIVE_INDEX
    rdusb.http.get(BASE, text=page)
    entry = _rfcomm_entry(sim)
    await _setup(hass, entry)
    links_open: list[bool] = []
    rdusb.sockets.replies = {"open": ["connecting", "connected"]}

    real_connect = FakeSocket.connect

    async def connect(self: FakeSocket, url: str, **options: Any) -> None:  # noqa: ANN401 - pass-through.
        links_open.append(any(link.is_open for link in sim.links))
        await real_connect(self, url, **options)

    with patch.object(FakeSocket, "connect", connect):
        result = await _use_rdusb(hass, entry)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The direct link was closed before rd-usb was contacted.
    assert links_open == [False, False]
    hand_over = next(socket for socket in rdusb.sockets.sockets if socket.emitted)
    assert hand_over.emitted == [("open", {"version": "UM34C-Serial", "name": ANY, "rate": 2.0})]
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB
    assert entry.state is ConfigEntryState.LOADED

    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    await rdusb.sockets.last.fire("connected")
    await rdusb.sockets.last.fire("update", update_payload(voltage=5.31))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, switch) == STATE_ON
    assert float(_state(hass, _entity_id(hass, "sensor", entry, "voltage"))) == pytest.approx(5.31)


async def test_use_rdusb_failure_keeps_direct_entry(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    rdusb.serve(status="Disconnected")
    entry = _rfcomm_entry(sim)
    await _setup(hass, entry)
    # rd-usb never reports Connected.
    with patch("custom_components.ruideng_usb_meter.options_flow.OPEN_TIMEOUT", 0.1):
        result = await _use_rdusb(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "rdusb_open_failed"}
    assert "did not connect" in result["description_placeholders"]["error"]
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM
    assert entry.state is ConfigEntryState.LOADED
    assert float(_state(hass, _entity_id(hass, "sensor", entry, "voltage"))) > 0


async def test_switch_rejects_wrong_meter_type(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    rdusb.serve(version="TC66C")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="serial_/dev/ttyUSB0",
        data={
            CONF_TRANSPORT: Transport.SERIAL,
            CONF_FAMILY: Family.UM,
            CONF_PORT: "/dev/ttyUSB0",
            CONF_MODEL: "UM25C",
        },
    )
    await _setup(hass, entry)
    assert sim.links
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_rdusb"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: BASE}
    )
    assert result["errors"] == {"base": "rdusb_wrong_meter"}
    assert entry.data[CONF_TRANSPORT] == Transport.SERIAL


@pytest.mark.usefixtures("rdusb")
async def test_rdusb_setup_clears_issue_from_direct_mode(hass: HomeAssistant) -> None:
    entry = _rdusb_entry()
    entry.add_to_hass(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="meter_held",
    )
    await _setup(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(entry)) is None


@pytest.mark.usefixtures("rdusb")
async def test_entry_created_via_rdusb_offers_direct_option(hass: HomeAssistant) -> None:
    entry = _rdusb_entry()
    await _setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "use_direct"]


async def test_oversized_page_is_rejected(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text=index_html() + " " * (300 * 1024))
    client = RdUsbClient(URL(BASE), async_get_clientsession(hass), stale_after=30)
    with pytest.raises(RdTechError, match="too large"):
        await client.fetch_info()


async def test_switch_follows_status_while_no_data(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    entry = _rdusb_entry()
    await _setup(hass, entry)
    voltage = _entity_id(hass, "sensor", entry, "voltage")
    switch = _entity_id(hass, "switch", entry, "rdusb_connected")
    # No update yet, so the coordinator is failing; the switch must still track rd-usb.
    assert _state(hass, voltage) == STATE_UNAVAILABLE
    assert _state(hass, switch) == STATE_ON
    await rdusb.sockets.last.fire("disconnected")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, switch) == STATE_OFF


async def test_unknown_mode_via_rdusb_has_no_state(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    entry = _rdusb_entry()
    await _setup(hass, entry)
    await rdusb.sockets.last.fire("update", update_payload(mode="Mystery"))
    await hass.async_block_till_done(wait_background_tasks=True)
    mode = _entity_id(hass, "sensor", entry, "charging_mode")
    assert _state(hass, mode) == "unknown"
    state = hass.states.get(mode)
    assert state is not None
    assert "unknown" not in state.attributes["options"]


async def test_refuses_open_without_any_model(hass: HomeAssistant, rdusb: RdUsbSim) -> None:
    rdusb.http.clear_requests()
    rdusb.http.get(BASE, text=LIVE_INDEX)
    client = RdUsbClient(URL(BASE), async_get_clientsession(hass), stale_after=30)
    await client.start()
    with pytest.raises(RdTechError, match="no meter type"):
        await client.open_meter("Home Assistant")
