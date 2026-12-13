"""rd-usb transport switching: hand-over, hand-back, registry and rollback."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import ANY, patch

import pytest
from homeassistant.config_entries import (
    ConfigEntryState,
)
from homeassistant.const import CONF_ADDRESS, CONF_PORT, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ruideng_usb_meter import ownership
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
from custom_components.ruideng_usb_meter.protocol.um import UmModel

from .conftest import MAC, MeterSim, RdUsbSim, entity_id_of, setup_entry, state_of, use_rdusb
from .rdusb_fakes import (
    LIVE_INDEX,
    FakeSocket,
    update_payload,
)
from .test_rdusb import BASE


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
    await setup_entry(hass, entry)
    voltage = entity_id_of(hass, "sensor", entry, "voltage")
    group = entity_id_of(hass, "sensor", entry, "group_5_energy")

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
    assert entity_id_of(hass, "sensor", entry, "voltage") == voltage
    assert float(state_of(hass, voltage)) == pytest.approx(5.2)
    assert state_of(hass, group) == STATE_UNAVAILABLE

    # rd-usb has let go of the meter (the release itself is covered by the hand-back tests).
    rdusb.serve(status="Disconnected")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "use_direct"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TRANSPORT] == Transport.SERIAL
    assert CONF_DIRECT_TRANSPORT not in entry.data
    assert float(state_of(hass, voltage)) == pytest.approx(5.123)
    assert state_of(hass, group) == "500"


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
    await setup_entry(hass, entry)
    registry = er.async_get(hass)
    mode = entity_id_of(hass, "sensor", entry, "charging_mode")
    registry.async_update_entity(mode, disabled_by=er.RegistryEntryDisabler.USER)
    voltage = entity_id_of(hass, "sensor", entry, "voltage")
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
    switch = entity_id_of(hass, "switch", entry, "rdusb_connected")
    assert registry.async_get(switch) is not None
    assert registry.async_get(switch).disabled_by is None  # type: ignore[union-attr]
    assert state_of(hass, switch) == STATE_ON

    rdusb.serve(status="Disconnected")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM
    assert snapshot() == before
    # In direct mode nothing provides the switch any more.
    assert state_of(hass, switch) == STATE_UNAVAILABLE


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


async def test_use_rdusb_hands_meter_to_idle_server(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    """Live: rd-usb idle with `UM34C Serial` on /dev/rfcomm0; nothing ever sent `open`."""
    rdusb.http.clear_requests()
    page = LIVE_INDEX.replace('id="status">Connected<', 'id="status">Disconnected<')
    assert page != LIVE_INDEX
    rdusb.http.get(BASE, text=page)
    entry = _rfcomm_entry(sim)
    await setup_entry(hass, entry)
    links_open: list[bool] = []
    rdusb.sockets.replies = {"open": ["connecting", "connected"]}

    real_connect = FakeSocket.connect

    async def connect(self: FakeSocket, url: str, **options: Any) -> None:  # noqa: ANN401 - pass-through.
        links_open.append(any(link.is_open for link in sim.links))
        await real_connect(self, url, **options)

    with patch.object(FakeSocket, "connect", connect):
        result = await use_rdusb(hass, entry, BASE)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The direct link was closed before rd-usb was contacted.
    assert links_open == [False, False]
    hand_over = next(socket for socket in rdusb.sockets.sockets if socket.emitted)
    assert hand_over.emitted == [("open", {"version": "UM34C-Serial", "name": ANY, "rate": 2.0})]
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB
    assert entry.state is ConfigEntryState.LOADED

    switch = entity_id_of(hass, "switch", entry, "rdusb_connected")
    await rdusb.sockets.last.fire("connected")
    await rdusb.sockets.last.fire("update", update_payload(voltage=5.31))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state_of(hass, switch) == STATE_ON
    assert float(state_of(hass, entity_id_of(hass, "sensor", entry, "voltage"))) == pytest.approx(
        5.31
    )


def _switched_entry(sim: MeterSim) -> MockConfigEntry:
    """Return an RFCOMM entry now reading through the add-on, whose page shows no MAC."""
    sim.um.model = UmModel.UM34C
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=MAC,
        title="UM34C",
        data={
            CONF_TRANSPORT: Transport.RDUSB,
            CONF_DIRECT_TRANSPORT: Transport.RFCOMM,
            CONF_FAMILY: Family.UM,
            CONF_ADDRESS: MAC,
            CONF_CHANNEL: 1,
            CONF_MODEL: "UM34C",
            CONF_RDUSB_URL: BASE,
        },
    )


async def _use_direct(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    return dict(result)


@pytest.fixture
def quick_release() -> Generator[None]:
    with (
        patch.object(ownership, "RELEASE_POLL", 0),
        patch.object(ownership, "RELEASE_TIMEOUT", 0.05),
    ):
        yield


@pytest.mark.usefixtures("quick_release")
async def test_use_direct_closes_own_server_without_mac(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    """Live: the add-on's pty bridge (UM34C-Serial, no MAC on its page) kept the meter."""
    rdusb.serve(version="UM34C-Serial", status="Connected")
    entry = _switched_entry(sim)
    await setup_entry(hass, entry)
    real_emit = FakeSocket.emit

    async def emit(self: FakeSocket, event: str, data: object = None) -> None:
        await real_emit(self, event, data)
        if event == "close":
            rdusb.serve(version="UM34C-Serial", status="Disconnected")

    with patch.object(FakeSocket, "emit", emit):
        result = await _use_direct(hass, entry)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert any(("close", None) in socket.emitted for socket in rdusb.sockets.sockets)
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM
    assert entry.state is ConfigEntryState.LOADED
    assert float(state_of(hass, entity_id_of(hass, "sensor", entry, "voltage"))) > 0


@pytest.mark.usefixtures("quick_release")
async def test_use_direct_rolls_back_when_server_keeps_meter(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    rdusb.serve(version="UM34C-Serial", status="Connected")
    entry = _switched_entry(sim)
    await setup_entry(hass, entry)
    result = await _use_direct(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "held_by_rdusb"}
    assert result["description_placeholders"] == {"holder": BASE}
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB
    assert sim.links == []
    # The meter is handed back to rd-usb through the entry's own client.
    assert rdusb.sockets.sockets[0].emitted[-1][0] == "open"


async def test_use_rdusb_failure_keeps_direct_entry(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    rdusb.serve(status="Disconnected")
    entry = _rfcomm_entry(sim)
    await setup_entry(hass, entry)
    # rd-usb never reports Connected.
    with patch("custom_components.ruideng_usb_meter.options_flow.OPEN_TIMEOUT", 0.1):
        result = await use_rdusb(hass, entry, BASE)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "rdusb_open_failed"}
    assert "did not connect" in result["description_placeholders"]["error"]
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM
    assert entry.state is ConfigEntryState.LOADED
    assert float(state_of(hass, entity_id_of(hass, "sensor", entry, "voltage"))) > 0


async def test_use_rdusb_failure_sets_up_retrying_entry_again(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    rdusb.serve(status="Disconnected")
    sim.silent = True
    entry = _rfcomm_entry(sim)
    await setup_entry(hass, entry)
    assert entry.state.name == "SETUP_RETRY"
    sim.silent = False
    with patch("custom_components.ruideng_usb_meter.options_flow.OPEN_TIMEOUT", 0.1):
        result = await use_rdusb(hass, entry, BASE)
    assert result["errors"] == {"base": "rdusb_open_failed"}
    # Not left NOT_LOADED: it was meant to run, so it is set up again (and now reads).
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM


async def test_use_rdusb_refuses_while_entry_busy(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    entry = _rfcomm_entry(sim)
    await setup_entry(hass, entry)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    result = await use_rdusb(hass, entry, BASE)
    assert result["errors"] == {"base": "rdusb_open_failed"}
    assert "being set up" in result["description_placeholders"]["error"]
    assert rdusb.sockets.sockets == [] or all(not s.emitted for s in rdusb.sockets.sockets)
    assert entry.data[CONF_TRANSPORT] == Transport.RFCOMM


async def test_direct_setup_failure_gives_meter_back_to_rdusb(
    hass: HomeAssistant, sim: MeterSim, rdusb: RdUsbSim
) -> None:
    sim.um.model = UmModel.UM34C
    sim.silent = True
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_nas:5010",
        title="UM34C via rd-usb (nas)",
        data={
            CONF_TRANSPORT: Transport.RDUSB,
            CONF_FAMILY: Family.UM,
            CONF_MODEL: "UM34C",
            CONF_RDUSB_URL: BASE,
            CONF_ADDRESS: MAC,
        },
    )
    await setup_entry(hass, entry)
    own = rdusb.sockets.sockets[0]
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    with (
        patch.object(ownership, "RELEASE_TIMEOUT", 0.05),
        patch.object(ownership, "RELEASE_POLL", 0),
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_TRANSPORT: Transport.RFCOMM, CONF_ADDRESS: MAC, CONF_CHANNEL: 1},
        )
    assert (result["errors"] or {}).get("base") in {"cannot_connect", "held_by_rdusb"}
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB
    # The entry's own client asked rd-usb to take the meter again.
    assert own.emitted[-1][0] == "open"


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
    await setup_entry(hass, entry)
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
