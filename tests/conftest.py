"""Shared fixtures: every link the integration opens is a scripted FakeLink."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import PropertyMock, patch

import pytest
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.ruideng_usb_meter import ownership
from custom_components.ruideng_usb_meter.const import CONF_RDUSB_URL, DOMAIN
from custom_components.ruideng_usb_meter.protocol import meters
from custom_components.ruideng_usb_meter.protocol.tc import TcCommand
from custom_components.ruideng_usb_meter.protocol.um import UmCommand

from .fakes import FakeBleClient, FakeLink, ble_client
from .frames import TcFields, UmFields, tc_response, um_frame
from .rdusb_fakes import SocketFactory, index_html


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components."""


@pytest.fixture(autouse=True)
def fast_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep failure paths quick."""
    monkeypatch.setattr(meters, "RESPONSE_TIMEOUT", 0.2)
    monkeypatch.setattr(meters, "UM_RESPONSE_TIMEOUT", 0.2)
    monkeypatch.setattr(meters, "UM_COMMAND_SETTLE", 0)


@dataclass
class MeterSim:
    """The simulated meter behind every link: change its fields to change its answers."""

    um: UmFields = field(default_factory=UmFields)
    tc: TcFields = field(default_factory=TcFields)
    silent: bool = False
    links: list[FakeLink] = field(default_factory=list)

    def respond(self, data: bytes) -> bytes:
        """Answer a poll the way the configured meter would."""
        if self.silent:
            return b""
        if data == UmCommand.REQUEST_DATA:
            return um_frame(self.um)
        if data == TcCommand.GET_VALUES.serial_bytes():
            return tc_response(self.tc)
        return b""

    def make_link(self, *_args: object) -> FakeLink:
        """Stand in for RfcommLink/SerialLink construction."""
        link = FakeLink(respond=self.respond)
        self.links.append(link)
        return link

    @property
    def writes(self) -> list[bytes]:
        """Every byte string written on any link, in order."""
        return [data for link in self.links for data in link.writes]


@pytest.fixture
def sim() -> Generator[MeterSim]:
    """Replace the real links with links to a simulated meter."""
    simulator = MeterSim()
    with (
        patch(
            "custom_components.ruideng_usb_meter.coordinator.SerialLink",
            side_effect=simulator.make_link,
        ),
        patch(
            "custom_components.ruideng_usb_meter.coordinator.RfcommLink",
            side_effect=simulator.make_link,
        ),
    ):
        yield simulator


@dataclass
class BleSim:
    """The simulated TC66C behind the BLE stack."""

    in_range: bool = True
    clients: list[FakeBleClient] = field(default_factory=list)

    async def establish(self, *_args: object, **_kwargs: object) -> FakeBleClient:
        """Stand in for bleak_retry_connector.establish_connection."""
        client = ble_client(
            *meters.TC_BLE_CHARACTERISTICS[1], ["write-without-response"], tc_response()
        )
        self.clients.append(client)
        return client

    def lookup(self, _hass: object, address: str, *, connectable: bool) -> BLEDevice | None:
        """Stand in for bluetooth.async_ble_device_from_address."""
        assert connectable
        return BLEDevice(address, "TC66C", None) if self.in_range else None


@pytest.fixture
def ble_sim(monkeypatch: pytest.MonkeyPatch) -> BleSim:
    """Replace the BLE stack with a simulated TC66C."""
    simulator = BleSim()
    monkeypatch.setattr(meters, "establish_connection", simulator.establish)
    monkeypatch.setattr(meters, "close_stale_connections_by_address", _no_stale_connections)
    monkeypatch.setattr(
        "custom_components.ruideng_usb_meter.coordinator.bluetooth.async_ble_device_from_address",
        simulator.lookup,
    )
    return simulator


def tc66c_service_info(
    name: str = "TC66C", address: str = "AA:BB:CC:DD:EE:FF"
) -> BluetoothServiceInfoBleak:
    """Build an advertisement as the Bluetooth integration would hand it over."""
    device = BLEDevice(address, name, None)
    return BluetoothServiceInfoBleak(
        name=name,
        address=address,
        rssi=-60,
        manufacturer_data={},
        service_data={},
        service_uuids=["0000ffe0-0000-1000-8000-00805f9b34fb"],
        source="local",
        device=device,
        advertisement=AdvertisementData(
            local_name=name,
            manufacturer_data={},
            service_data={},
            service_uuids=["0000ffe0-0000-1000-8000-00805f9b34fb"],
            tx_power=None,
            rssi=-60,
            platform_data=(),
        ),
        connectable=True,
        time=0,
        tx_power=None,
    )


async def _no_stale_connections(_address: str) -> None:
    """Stand in for close_stale_connections_by_address; there is no BlueZ in tests."""


@pytest.fixture(autouse=True)
def entity_registry_enabled_by_default(request: pytest.FixtureRequest) -> Generator[None]:
    """Enable entities that are off by default, as Home Assistant core's fixture of that name.

    Most measurements are disabled by default, so tests that read states enable everything;
    tests marked ``real_entity_defaults`` see the integration's own defaults.
    """
    if request.node.get_closest_marker("real_entity_defaults"):
        yield
        return
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new_callable=PropertyMock,
        return_value=True,
    ):
        yield


def pytest_configure(config: pytest.Config) -> None:
    """Register the marker for tests that check default enablement."""
    config.addinivalue_line("markers", "real_entity_defaults: keep entity enabled defaults")


RDUSB_BASE = "http://nas:5010/"


@dataclass
class RdUsbSim:
    """A simulated rd-usb server: its start page and its Socket.IO connections."""

    sockets: SocketFactory
    http: AiohttpClientMocker

    def serve(
        self, version: str = "UM34C", status: str = "Connected", url: str = RDUSB_BASE
    ) -> None:
        self.http.clear_requests()
        self.http.get(url, text=index_html(version=version, status=status))


@pytest.fixture
def rdusb(aioclient_mock: AiohttpClientMocker) -> Generator[RdUsbSim]:
    factory = SocketFactory()
    with patch("custom_components.ruideng_usb_meter.protocol.rdusb.socketio.AsyncClient", factory):
        simulator = RdUsbSim(factory, aioclient_mock)
        simulator.serve()
        yield simulator


MAC = "00:16:A6:00:1C:E3"


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add ``entry`` and set it up."""
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def entity_id_of(hass: HomeAssistant, platform: str, entry: MockConfigEntry, key: str) -> str:
    """Return the entity ID of the entry's entity with unique-ID suffix ``key``."""
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.unique_id}_{key}")
    assert entity_id is not None, f"{platform} {key} missing"
    return entity_id


def state_of(hass: HomeAssistant, entity_id: str) -> str:
    """Return the state of ``entity_id``, which must exist."""
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def issue_of(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    """Return the entry's repair issue, if any."""
    return ir.async_get(hass).async_get_issue(DOMAIN, ownership.issue_id(entry))


async def use_rdusb(hass: HomeAssistant, entry: MockConfigEntry, url: str) -> dict[str, Any]:
    """Run options -> Read through an rd-usb server instead, with ``url``."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_rdusb"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: url}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return dict(result)
