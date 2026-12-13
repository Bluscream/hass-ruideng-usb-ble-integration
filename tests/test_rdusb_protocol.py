"""rd-usb page and payload parsing, against a recorded start page and rd-usb's update format."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast

import aiohttp
import pytest
from yarl import URL

from custom_components.ruideng_usb_meter.protocol.errors import FrameError
from custom_components.ruideng_usb_meter.protocol.rdusb import (
    MAX_PAGE_BYTES,
    RdUsbClient,
    RdUsbServerInfo,
    RdUsbStatus,
    parse_index,
    parse_update,
    socketio_path,
)
from custom_components.ruideng_usb_meter.protocol.um import ChargingMode

from .rdusb_fakes import INDEX_HTML, LIVE_INDEX, LIVE_UPDATES, index_html, update_payload


def test_recorded_start_page() -> None:
    # Captured from a live rd-usb (Docker image kolinger/rd-usb) with no meter connected.
    info = parse_index(INDEX_HTML)
    assert info.version == "UM34C"
    assert info.model == "UM34C"
    assert info.status is RdUsbStatus.DISCONNECTED
    assert info.prefix == "/"
    assert not info.is_tc66


@pytest.mark.parametrize(
    ("version", "model", "is_tc66"),
    [("TC66C-USB", "TC66C", True), ("UM25C-Serial", "UM25C", False), ("TC66C", "TC66C", True)],
)
def test_version_variants(version: str, model: str, *, is_tc66: bool) -> None:
    info = parse_index(index_html(version=version, status="Connected", prefix="/rd-usb"))
    assert info.version == version
    assert info.model == model
    assert info.is_tc66 is is_tc66
    assert info.status is RdUsbStatus.CONNECTED
    assert info.prefix == "/rd-usb"


def test_not_an_rd_usb_page() -> None:
    with pytest.raises(FrameError, match="not an rd-usb start page"):
        parse_index("<html><body>Hello</body></html>")


def test_unknown_status() -> None:
    with pytest.raises(FrameError, match="Unknown rd-usb status"):
        parse_index(index_html(status="Exploding"))


def test_um_update() -> None:
    reading = parse_update(update_payload(), "UM34C")
    assert reading.model == "UM34C"
    assert reading.voltage == pytest.approx(5.12)
    assert reading.current == pytest.approx(1.234)
    assert reading.power == pytest.approx(6.318)
    assert reading.temperature_c == 31
    assert reading.resistance == pytest.approx(4.1)
    assert reading.accumulated_charge_mah == 150
    assert reading.accumulated_energy_mwh == 760
    assert reading.data_plus == pytest.approx(0.60)
    assert reading.data_minus == pytest.approx(0.59)
    assert reading.charging_mode is ChargingMode.QC2


def test_unmapped_um_mode_is_unknown() -> None:
    assert (
        parse_update(update_payload(mode="id: 42"), "UM24C").charging_mode is ChargingMode.UNKNOWN
    )


def test_tc66_has_no_charging_mode() -> None:
    # For the TC66, rd-usb's mode column is a guess from the data line voltages.
    assert parse_update(update_payload(mode="Apple 2.4A"), "TC66C").charging_mode is None


def test_unparseable_data_lines() -> None:
    reading = parse_update(update_payload(data_line="garbage"), "UM34C")
    assert reading.data_plus is None
    assert reading.data_minus is None


def test_dict_payload_accepted() -> None:
    assert parse_update(json.loads(update_payload()), "UM34C").voltage == pytest.approx(5.12)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("{not json", "not JSON"),
        ('{"table": []}', "no graph object"),
        ('{"graph": {"voltage": "5 V"}}', "no numeric 'voltage'"),
        ('{"graph": {"voltage": true}}', "no numeric 'voltage'"),
        ("[]", "no graph object"),
    ],
)
def test_bad_updates(payload: str, message: str) -> None:
    with pytest.raises(FrameError, match=message):
        parse_update(payload, "UM34C")


@pytest.mark.parametrize(
    ("url", "prefix", "expected"),
    [
        ("http://nas:5000/", "/", "socket.io"),
        ("http://nas:5000/", "/rd-usb", "rd-usb/socket.io"),
        ("http://proxy/meters/rd-usb/", "/rd-usb", "meters/rd-usb/socket.io"),
    ],
)
def test_socketio_path(url: str, prefix: str, expected: str) -> None:
    assert socketio_path(URL(url), prefix) == expected


@pytest.mark.parametrize("version", ["UM34C Serial", "UM34C-Serial", "um34c", " UM34C "])
def test_serial_label_maps_to_model(version: str) -> None:
    # rd-usb on the NAS was configured with the option's label, "UM34C Serial".
    info = RdUsbServerInfo(version=version, status=RdUsbStatus.CONNECTED, prefix="/")
    assert info.model == "UM34C"
    assert not info.is_tc66


def test_live_page_without_selected_version() -> None:
    info = parse_index(LIVE_INDEX)
    assert info.version is None
    assert info.model == ""
    assert info.status is RdUsbStatus.CONNECTED
    assert info.rate == 1.0


def test_live_updates_decode() -> None:
    readings = [parse_update(payload, "UM34C") for payload in LIVE_UPDATES]
    first = readings[0]
    assert first.voltage == pytest.approx(5.07)
    assert first.current == pytest.approx(1.037)
    assert first.power == pytest.approx(5.257)
    assert first.temperature_c == 24
    assert first.resistance == pytest.approx(4.8)
    assert first.accumulated_charge_mah == 61
    assert first.accumulated_energy_mwh == 307
    assert (first.data_plus, first.data_minus) == (0.0, 0.0)
    assert first.charging_mode is ChargingMode.DCP_1_5A
    assert [r.accumulated_energy_mwh for r in readings] == sorted(
        r.accumulated_energy_mwh for r in readings
    )


@pytest.mark.parametrize("bad", ["NaN", "Infinity"])
def test_non_finite_values_rejected(bad: str) -> None:
    payload = json.loads(update_payload())
    payload["graph"]["voltage"] = bad
    text = json.dumps(payload).replace(f'"{bad}"', bad)
    with pytest.raises(FrameError, match="non-finite"):
        parse_update(text, "UM34C")


class _PieceStream:
    """aiohttp's StreamReader as seen by the client, delivering a body in small pieces."""

    def __init__(self, body: bytes, piece: int) -> None:
        self._pieces = [body[i : i + piece] for i in range(0, len(body), piece)]

    def read(self, _n: int = -1) -> None:
        msg = "read(n) returns only what is buffered; the client must iterate"
        raise AssertionError(msg)

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece


class _PieceSession:
    """Just enough of aiohttp.ClientSession for RdUsbClient.fetch_info."""

    closed = False

    def __init__(self, body: bytes, piece: int) -> None:
        self._body = body
        self._piece = piece

    @asynccontextmanager
    async def get(self, _url: object, **_kwargs: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(
            raise_for_status=lambda: None, content=_PieceStream(self._body, self._piece)
        )


def _piece_client(body: bytes, piece: int = 1400) -> RdUsbClient:
    session = cast("aiohttp.ClientSession", _PieceSession(body, piece))
    return RdUsbClient(URL("http://nas:5010/"), session, stale_after=30)


async def test_page_arriving_in_pieces_is_read_whole() -> None:
    # The live page is ~31 KB and arrives in TCP-sized pieces.
    body = LIVE_INDEX.encode()
    assert len(body) > 30_000
    assert len(body) < MAX_PAGE_BYTES
    info = await _piece_client(body).fetch_info()
    assert info.status is RdUsbStatus.CONNECTED


async def test_page_over_cap_in_pieces_is_rejected() -> None:
    with pytest.raises(FrameError, match="too large"):
        await _piece_client(b"x" * (MAX_PAGE_BYTES + 1), piece=8192).fetch_info()
