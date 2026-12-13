"""One path per meter: rd-usb sessions are closed before a direct connect, duplicates rejected."""

from __future__ import annotations

import errno
import re
from collections.abc import Generator
from dataclasses import dataclass, field
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_ADDRESS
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

from .conftest import MeterSim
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


@pytest.fixture
def holder(sim: MeterSim, hass: HomeAssistant) -> Generator[FakeHolder]:
    fake = FakeHolder(sim)
    sim.um.model = UmModel.UM34C
    ownership.remember_server(hass, SERVER)
    with (
        patch.object(ownership, "build_rdusb_client", return_value=fake),
        patch.object(ownership, "RELEASE_POLL", 0),
        patch.object(ownership, "RELEASE_TIMEOUT", 0.05),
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
