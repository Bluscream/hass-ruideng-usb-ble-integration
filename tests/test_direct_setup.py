"""Options step direct_setup (entries created via rd-usb going direct) and server identity."""

import socket
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ruideng_usb_meter import flow_helpers
from custom_components.ruideng_usb_meter.const import (
    CONF_ADAPTER,
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_RDUSB_URL,
    CONF_TRANSPORT,
    DOMAIN,
    Family,
    Transport,
)
from custom_components.ruideng_usb_meter.flow_helpers import async_same_server, same_server

MAC = "00:16:A6:00:1C:E3"
SERVER = "http://nas:5010/"


def _rdusb_born(hass: HomeAssistant) -> MockConfigEntry:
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
        options={CONF_ADAPTER: "11:22:33:44:55:66"},
    )
    entry.add_to_hass(hass)
    return entry


async def _submit(hass: HomeAssistant, entry: MockConfigEntry, form: dict[str, Any]) -> Any:  # noqa: ANN401 - flow result.
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "use_direct"}
    )
    assert result["step_id"] == "direct_setup"
    return await hass.config_entries.options.async_configure(result["flow_id"], form)


@pytest.mark.parametrize(
    ("form", "errors"),
    [
        (
            {CONF_TRANSPORT: Transport.RFCOMM, CONF_ADDRESS: "nope"},
            {CONF_ADDRESS: "invalid_address"},
        ),
        ({CONF_TRANSPORT: Transport.SERIAL, CONF_PORT: "  "}, {CONF_PORT: "invalid_port"}),
    ],
)
async def test_direct_setup_rejects_bad_fields(
    hass: HomeAssistant, form: dict[str, Any], errors: dict[str, str]
) -> None:
    entry = _rdusb_born(hass)
    result = await _submit(hass, entry, form)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == errors
    assert entry.data[CONF_TRANSPORT] == Transport.RDUSB


async def test_direct_setup_rejects_meter_of_other_entry(hass: HomeAssistant) -> None:
    entry = _rdusb_born(hass)
    other = "AA:BB:CC:DD:EE:FF"
    MockConfigEntry(domain=DOMAIN, unique_id=other, data={CONF_ADDRESS: other}).add_to_hass(hass)
    result = await _submit(
        hass, entry, {CONF_TRANSPORT: Transport.RFCOMM, CONF_ADDRESS: other.lower()}
    )
    assert result["errors"] == {CONF_ADDRESS: "meter_configured"}


async def test_direct_setup_probe_uses_entry_options(hass: HomeAssistant) -> None:
    entry = _rdusb_born(hass)
    seen: list[object] = []

    async def probe(
        _hass: HomeAssistant, data: dict[str, Any], options: object = None
    ) -> flow_helpers.DirectProbe:
        seen.append((data[CONF_TRANSPORT], data.get(CONF_CHANNEL), options))
        return flow_helpers.DirectProbe()

    with patch("custom_components.ruideng_usb_meter.options_flow.probe_direct", probe):
        result = await _submit(
            hass, entry, {CONF_TRANSPORT: Transport.RFCOMM, CONF_ADDRESS: MAC, CONF_CHANNEL: 3}
        )
    assert result["errors"] == {"base": "cannot_connect"}
    # The pinned local adapter reaches the probe.
    assert seen == [(Transport.RFCOMM, 3, {CONF_ADAPTER: "11:22:33:44:55:66"})]


def test_same_server_ignores_case_port_and_slash() -> None:
    assert same_server("http://NAS:80/rd-usb", "http://nas/rd-usb/")
    assert same_server("nas:5010", "http://nas:5010/")
    assert not same_server("http://nas:5010/", "http://nas:5011/")
    assert not same_server("http://nas:5010/a/", "http://nas:5010/b/")


@pytest.fixture
def dns(hass: HomeAssistant) -> Generator[list[str]]:
    """Resolve nas/nas.local to 192.0.2.11; record every lookup."""
    lookups: list[str] = []
    table = {"nas": "192.0.2.11", "nas.local": "192.0.2.11"}

    async def getaddrinfo(host: str, *_args: object, **_kwargs: object) -> list[Any]:
        lookups.append(host)
        if host not in table:
            raise socket.gaierror
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (table[host], 0))]

    with patch.object(hass.loop, "getaddrinfo", getaddrinfo):
        yield lookups


async def test_aliases_of_one_server_match(hass: HomeAssistant, dns: list[str]) -> None:
    assert await async_same_server(hass, "http://nas:5010/", "http://192.0.2.11:5010/")
    assert await async_same_server(hass, "http://nas.local:5010/", "nas:5010")
    assert not await async_same_server(hass, "http://nas:5010/", "http://nas:5011/")
    assert not await async_same_server(hass, "http://nas:5010/", "http://unknown:5010/")
    # Each name is resolved once per run.
    assert await async_same_server(hass, "http://nas:5010/", "http://nas.local:5010/")
    assert sorted(dns) == ["nas", "nas.local", "unknown"]


@pytest.mark.usefixtures("dns")
async def test_manual_rdusb_url_alias_of_configured_server_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="rdusb_192.0.2.11:5010",
        data={CONF_TRANSPORT: Transport.RDUSB, CONF_RDUSB_URL: "http://192.0.2.11:5010/"},
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "rdusb"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_RDUSB_URL: "nas.local:5010"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
