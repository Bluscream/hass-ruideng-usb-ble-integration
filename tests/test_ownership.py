"""One path per meter: rd-usb sessions are closed before a direct connect, duplicates rejected."""

from __future__ import annotations

import asyncio
import errno
import logging
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.ruideng_usb_meter import ownership
from custom_components.ruideng_usb_meter.const import (
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_MODEL,
    CONF_RDUSB_URL,
    CONF_RELEASE_RDUSB,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)
from custom_components.ruideng_usb_meter.protocol import links
from custom_components.ruideng_usb_meter.protocol.errors import TransportError
from custom_components.ruideng_usb_meter.protocol.links import RfcommLink
from custom_components.ruideng_usb_meter.protocol.rdusb import (
    RdUsbServerInfo,
    RdUsbStatus,
    parse_index,
)
from custom_components.ruideng_usb_meter.protocol.um import UmModel

from .conftest import MeterSim, tc66c_service_info
from .rdusb_fakes import LIVE_INDEX, index_html

MAC = "00:16:A6:00:1C:E3"
SERVER = "http://nas:5010/"


@dataclass
class FakeHolder:
    """An rd-usb server, as the ownership module's client sees it."""

    sim: MeterSim
    address: str = MAC
    lets_go: bool = True
    status: RdUsbStatus = RdUsbStatus.CONNECTED
    events: list[str] = field(default_factory=list)

    async def fetch_info(self) -> RdUsbServerInfo:
        self.events.append("fetch")
        return RdUsbServerInfo(
            version="UM34C",
            status=self.status,
            prefix="/",
            rfcomm_address=self.address,
        )

    async def start(self) -> None:
        self.events.append("start")

    async def close_meter(self) -> None:
        # The direct link must not have been opened while rd-usb still holds the meter.
        assert all(link.opens == 0 for link in self.sim.links)
        self.events.append("close")
        if self.lets_go:
            self.status = RdUsbStatus.DISCONNECTED

    async def stop(self) -> None:
        self.events.append("stop")


class SilentServer:
    """An rd-usb server that never answers its start page."""

    async def fetch_info(self) -> RdUsbServerInfo:
        await asyncio.sleep(3600)
        raise AssertionError


@pytest.fixture
def servers() -> dict[str, object]:
    """Clients for URLs other than SERVER."""
    return {}


@pytest.fixture
async def holder(
    sim: MeterSim, hass: HomeAssistant, servers: dict[str, object]
) -> AsyncGenerator[FakeHolder]:
    fake = FakeHolder(sim)
    sim.um.model = UmModel.UM34C
    await ownership.async_remember_server(hass, SERVER)
    with (
        patch.object(
            ownership,
            "build_rdusb_client",
            side_effect=lambda _hass, url: servers.get(url, fake),
        ),
        patch.object(ownership, "RELEASE_POLL", 0),
        patch.object(ownership, "RELEASE_TIMEOUT", 0.05),
        patch.object(ownership, "QUERY_BUDGET", 0.05),
    ):
        yield fake


def _direct_entry(hass: HomeAssistant, **options: object) -> MockConfigEntry:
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
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


async def test_direct_connect_closes_rdusb_session_first(
    hass: HomeAssistant, holder: FakeHolder
) -> None:
    entry = _direct_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert holder.events[:3] == ["fetch", "start", "close"]
    assert "stop" in holder.events
    assert holder.sim.links[0].opens == 1


async def test_holder_that_keeps_the_meter_is_not_fought(
    hass: HomeAssistant, holder: FakeHolder
) -> None:
    holder.lets_go = False
    entry = _direct_entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert holder.sim.links == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ownership.issue_id(entry))
    assert issue is not None
    assert issue.translation_placeholders == {"meter": "UM34C", "holder": SERVER}


async def test_issue_cleared_once_meter_is_free(hass: HomeAssistant, holder: FakeHolder) -> None:
    entry = _direct_entry(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        ownership.issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="meter_held",
    )
    holder.status = RdUsbStatus.DISCONNECTED
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ownership.issue_id(entry)) is None
    assert "close" not in holder.events


async def test_other_meter_on_server_is_left_alone(hass: HomeAssistant, holder: FakeHolder) -> None:
    holder.address = "AA:BB:CC:DD:EE:FF"
    entry = _direct_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert "close" not in holder.events


async def test_release_can_be_turned_off(hass: HomeAssistant, holder: FakeHolder) -> None:
    entry = _direct_entry(hass, **{CONF_RELEASE_RDUSB: False})
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert holder.events == []


def _create_issue(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        ownership.issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="meter_held",
    )


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ownership.issue_id(entry))


async def test_issue_cleared_when_release_turned_off(
    hass: HomeAssistant, holder: FakeHolder
) -> None:
    entry = _direct_entry(hass, **{CONF_RELEASE_RDUSB: False})
    _create_issue(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert _issue(hass, entry) is None
    assert holder.events == []


async def test_issue_cleared_for_rdusb_transport(hass: HomeAssistant, holder: FakeHolder) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TRANSPORT: Transport.RDUSB, CONF_RDUSB_URL: SERVER, CONF_ADDRESS: MAC},
    )
    entry.add_to_hass(hass)
    _create_issue(hass, entry)
    await ownership.async_release_meter(hass, entry)
    assert _issue(hass, entry) is None
    _create_issue(hass, entry)
    await ownership.async_check_holder(hass, entry)
    assert _issue(hass, entry) is None
    assert holder.events == []


async def test_issue_removed_with_entry(hass: HomeAssistant, holder: FakeHolder) -> None:
    holder.status = RdUsbStatus.DISCONNECTED
    entry = _direct_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    _create_issue(hass, entry)
    await hass.config_entries.async_remove(entry.entry_id)
    assert _issue(hass, entry) is None


async def test_failed_poll_reports_holder_without_closing_it(
    hass: HomeAssistant, holder: FakeHolder
) -> None:
    holder.status = RdUsbStatus.DISCONNECTED
    entry = _direct_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    coordinator = entry.runtime_data.coordinator
    # The user starts rd-usb on purpose; the direct link now fails.
    holder.status = RdUsbStatus.CONNECTED
    holder.sim.silent = True
    holder.events.clear()
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    await coordinator.async_refresh()
    assert "close" not in holder.events
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "meter_in_use"
    # rd-usb lets go: the next check clears the issue.
    holder.status = RdUsbStatus.DISCONNECTED
    holder.sim.silent = False
    # The first successful read clears it, without waiting for the next holder check.
    await coordinator.async_refresh()
    assert _issue(hass, entry) is None
    assert coordinator.last_update_success
    assert "close" not in holder.events


async def test_silent_servers_do_not_stall_setup(
    hass: HomeAssistant,
    holder: FakeHolder,
    servers: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    gone = "http://gone:5010/"
    stuck = "http://stuck:5010/"
    servers[gone] = SilentServer()
    servers[stuck] = SilentServer()
    await ownership.async_remember_server(hass, gone)
    # A server of an entry is kept even when it does not answer.
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_stuck:5010",
        data={CONF_TRANSPORT: Transport.RDUSB, CONF_RDUSB_URL: stuck},
    ).add_to_hass(hass)
    entry = _direct_entry(hass)
    caplog.set_level(logging.INFO, logger=ownership.__name__)
    async with asyncio.timeout(2):
        assert await hass.config_entries.async_setup(entry.entry_id)
    assert "close" in holder.events
    servers_data = await ownership._async_servers(hass)
    # One miss does not forget a discovered server; a long outage does.
    assert servers_data.urls == {SERVER, gone}
    with patch.object(ownership, "FORGET_AFTER", 0):
        await ownership.async_release_meter(hass, entry)
    assert servers_data.urls == {SERVER}
    unreachable = [r for r in caplog.records if "unreachable" in r.getMessage()]
    assert [r.levelno for r in unreachable] == [logging.INFO, logging.INFO]
    assert sorted(str(r.args[0]) for r in unreachable if isinstance(r.args, tuple)) == [
        gone,
        stuck,
    ]


async def test_discovered_servers_survive_restart(
    hass: HomeAssistant, holder: FakeHolder, hass_storage: dict[str, Any]
) -> None:
    other = "http://other:5010/"
    await ownership.async_remember_server(hass, other)
    # The save is delayed; Home Assistant flushes it on its final write.
    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()
    assert hass_storage[ownership.STORAGE_KEY]["data"] == [SERVER, other]
    # After a restart the store is all there is until zeroconf fires again.
    hass.data.pop(ownership._SERVERS)
    entry = _direct_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert holder.events[:3] == ["fetch", "fetch", "start"]
    assert "close" in holder.events


def test_page_shows_which_meter_rdusb_holds() -> None:
    info = parse_index(LIVE_INDEX)
    assert info.rfcomm_address == MAC
    assert info.ble_address is None
    assert info.port == "/dev/rfcomm0"
    held = RdUsbServerInfo("UM34C-Serial", RdUsbStatus.CONNECTED, "/", rfcomm_address=MAC)
    assert held.holds(MAC.lower())
    idle = RdUsbServerInfo("UM34C-Serial", RdUsbStatus.DISCONNECTED, "/", rfcomm_address=MAC)
    assert not idle.holds(MAC)
    usb = RdUsbServerInfo("TC66C-USB", RdUsbStatus.CONNECTED, "/", ble_address=MAC)
    assert not usb.holds(MAC)


# One entry per meter


async def test_direct_flow_rejects_meter_read_via_rdusb(hass: HomeAssistant, sim: MeterSim) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        data={CONF_TRANSPORT: Transport.RDUSB, CONF_RDUSB_URL: SERVER, CONF_ADDRESS: MAC},
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rfcomm"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ADDRESS: MAC.lower(), CONF_CHANNEL: 1}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert sim.links == []


async def test_rdusb_flow_rejects_meter_connected_directly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    _direct_entry(hass)
    page = re.sub(
        r"(data-rfcomm>\s*<a[^>]*>\s*)Setup",
        rf"\g<1>{MAC}",
        index_html(version="UM34C", status="Disconnected"),
    )
    aioclient_mock.get(SERVER, text=page)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rdusb"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: SERVER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_bluetooth_discovery_aborts_for_meter_read_via_rdusb(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        data={CONF_TRANSPORT: Transport.RDUSB, CONF_RDUSB_URL: SERVER, CONF_ADDRESS: MAC},
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_BLUETOOTH},
        data=tc66c_service_info(address=MAC),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


def _page_with_mac(mac: str) -> str:
    return re.sub(
        r"(data-rfcomm>\s*<a[^>]*>\s*)Setup",
        rf"\g<1>{mac}",
        index_html(version="UM34C", status="Disconnected"),
    )


async def _use_rdusb(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_rdusb"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: SERVER}
    )
    return dict(result)


async def test_switch_rejects_server_set_up_for_other_mac(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = _direct_entry(hass)
    aioclient_mock.get(SERVER, text=_page_with_mac("AA:BB:CC:DD:EE:FF"))
    result = await _use_rdusb(hass, entry)
    assert result["errors"] == {"base": "rdusb_wrong_meter"}
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM


async def test_switch_rejects_server_used_by_other_entry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        data={CONF_TRANSPORT: Transport.RDUSB, CONF_RDUSB_URL: SERVER},
    ).add_to_hass(hass)
    entry = _direct_entry(hass)
    aioclient_mock.get(SERVER, text=_page_with_mac(MAC))
    result = await _use_rdusb(hass, entry)
    assert result["errors"] == {"base": "rdusb_in_use"}
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM


# Direct probes in the flows free the meter first


async def _rfcomm_flow(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rfcomm"}
    )
    return dict(
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ADDRESS: MAC, CONF_CHANNEL: 1}
        )
    )


async def test_rfcomm_flow_releases_rdusb_before_probe(
    hass: HomeAssistant, holder: FakeHolder
) -> None:
    result = await _rfcomm_flow(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_MODEL] == "UM34C"
    # FakeHolder.close_meter asserts no direct link was opened before the close.
    assert holder.events[:3] == ["fetch", "start", "close"]
    assert holder.sim.links[0].opens == 1


async def test_rfcomm_flow_names_holder_that_keeps_meter(
    hass: HomeAssistant, holder: FakeHolder
) -> None:
    holder.lets_go = False
    result = await _rfcomm_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "held_by_rdusb"}
    assert result["description_placeholders"] == {"holder": SERVER}
    assert holder.sim.links == []


def _rdusb_born_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        title="UM34C via rd-usb (nas)",
        data={
            CONF_TRANSPORT: Transport.RDUSB,
            CONF_FAMILY: Family.UM,
            CONF_MODEL: "UM34C",
            CONF_RDUSB_URL: SERVER,
            CONF_ADDRESS: MAC,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _use_direct(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "use_direct"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    assert result["step_id"] == "direct_setup"
    schema = result["data_schema"]
    assert schema is not None
    suggested = {
        str(key): key.description["suggested_value"]
        for key in schema.schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested[CONF_ADDRESS] == MAC
    return dict(
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_TRANSPORT: Transport.RFCOMM, CONF_ADDRESS: MAC, CONF_CHANNEL: 1},
        )
    )


async def test_rdusb_born_entry_switches_direct(hass: HomeAssistant, holder: FakeHolder) -> None:
    entry = _rdusb_born_entry(hass)
    result = await _use_direct(hass, entry)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert holder.events[:3] == ["fetch", "start", "close"]
    assert entry.unique_id == "rdusb_nas:5010"
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM
    assert entry.data[CONF_ADDRESS] == MAC
    assert entry.data[CONF_CHANNEL] == 1
    assert entry.data[CONF_MODEL] == "UM34C"
    # Kept so "Read through rd-usb" is prefilled when switching back.
    assert entry.data[CONF_RDUSB_URL] == SERVER


async def test_rdusb_born_entry_reports_holder(hass: HomeAssistant, holder: FakeHolder) -> None:
    holder.lets_go = False
    entry = _rdusb_born_entry(hass)
    result = await _use_direct(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "held_by_rdusb"}
    assert result["description_placeholders"] == {"holder": SERVER}
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB


# Busy detection on the RFCOMM link


class _Socket:
    refuse: int | None = None

    def __init__(self, *_args: object) -> None:
        pass

    def settimeout(self, _timeout: float) -> None:
        pass

    def connect(self, _address: tuple[str, int]) -> None:
        if self.refuse is not None:
            raise OSError(self.refuse, "refused")

    def close(self) -> None:
        pass


def test_refusal_after_recent_success_is_logged_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket  # noqa: PLC0415 - only this test stubs the socket module.

    monkeypatch.setattr(socket, "socket", _Socket)
    monkeypatch.setattr(socket, "AF_BLUETOOTH", 31, raising=False)
    monkeypatch.setattr(socket, "BTPROTO_RFCOMM", 3, raising=False)
    logger = MagicMock()
    monkeypatch.setattr(links, "_LOGGER", logger)
    now = [0.0]
    link = RfcommLink(MAC, 1, clock=lambda: now[0])
    _Socket.refuse = None
    link.open()
    link.close()
    _Socket.refuse = errno.ECONNREFUSED
    for _ in range(3):
        now[0] += 120
        with pytest.raises(TransportError):
            link.open()
    assert logger.warning.call_count == 1
    assert MAC in logger.warning.call_args.args
