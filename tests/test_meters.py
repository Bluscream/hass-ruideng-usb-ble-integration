"""Meter clients against scripted links and BLE clients."""

from __future__ import annotations

import asyncio
import gc
import threading
from collections.abc import Callable
from typing import Any

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from custom_components.ruideng_usb_meter.protocol import meters
from custom_components.ruideng_usb_meter.protocol.errors import TransportError
from custom_components.ruideng_usb_meter.protocol.meters import (
    TC_BLE_CHARACTERISTICS,
    TcBleMeter,
    TcSerialMeter,
    UmMeter,
)
from custom_components.ruideng_usb_meter.protocol.tc import TcCommand
from custom_components.ruideng_usb_meter.protocol.um import UmCommand, UmModel

from .fakes import FakeBleClient, FakeLink, ble_client
from .frames import TcFields, UmFields, tc_response, um_frame


def _replies(frame: bytes) -> FakeLink:
    return FakeLink(respond=lambda data: frame if data == UmCommand.REQUEST_DATA else b"")


async def test_um_read_polls_and_parses() -> None:
    link = _replies(um_frame())
    reading = await UmMeter(link).read()
    assert reading.model is UmModel.UM25C
    assert link.writes == [b"\xf0"]


async def test_um_stale_input_is_discarded_before_polling() -> None:
    link = _replies(um_frame())
    link.open()
    link.pending += b"\x09\xc9stale half frame"
    assert (await UmMeter(link).read()).voltage == pytest.approx(5.123)


async def test_um_resyncs_after_garbage_split_into_chunks() -> None:
    link = FakeLink(respond=lambda _: b"\x00\x13\x37" + um_frame(), chunk=7)
    assert (await UmMeter(link).read()).selected_group == 3


async def test_um_skips_corrupted_frame() -> None:
    bad = um_frame(UmFields(trailer=0))
    link = FakeLink(respond=lambda _: bad + um_frame(UmFields(group=7)))
    assert (await UmMeter(link).read()).selected_group == 7


async def test_um_silence_raises_and_closes_link() -> None:
    link = FakeLink()
    with pytest.raises(TransportError, match="No complete UM frame"):
        await UmMeter(link).read()
    assert not link.is_open
    assert link.closes == 1


async def test_um_reconnects_after_failure() -> None:
    link = _replies(um_frame())
    link.fail_open = True
    meter = UmMeter(link)
    with pytest.raises(TransportError):
        await meter.read()
    link.fail_open = False
    await meter.read()
    assert link.opens == 1


async def test_um_send_writes_command() -> None:
    link = FakeLink()
    await UmMeter(link).send(UmCommand.set_brightness(2))
    assert link.writes == [b"\xd2"]


async def test_um_close() -> None:
    link = _replies(um_frame())
    meter = UmMeter(link)
    await meter.read()
    await meter.close()
    assert not link.is_open


async def test_tc_serial_read() -> None:
    response = tc_response(TcFields(serial_number=42))
    link = FakeLink(respond=lambda data: response if data == b"getva" else b"", chunk=64)
    reading = await TcSerialMeter(link).read()
    assert reading.serial_number == 42
    assert link.writes == [b"getva"]


async def test_tc_serial_partial_response_raises() -> None:
    response = tc_response()
    link = FakeLink(respond=lambda _: response[:100])
    with pytest.raises(TransportError, match="100 of 192"):
        await TcSerialMeter(link).read()


async def test_tc_serial_send() -> None:
    link = FakeLink()
    await TcSerialMeter(link).send(TcCommand.ROTATE_SCREEN)
    assert link.writes == [b"rotat"]


DEVICE = BLEDevice("AA:BB:CC:DD:EE:FF", "TC66C", None)
# Addresses passed to close_stale_connections_by_address by the latest _patch_connect.
STALE_CLOSES: list[str] = []


def _patch_connect(
    monkeypatch: pytest.MonkeyPatch, clients: list[FakeBleClient]
) -> list[tuple[object, ...]]:
    """Make establish_connection hand out ``clients`` in order; return the call log."""
    calls: list[tuple[object, ...]] = []
    stale = STALE_CLOSES
    stale.clear()

    async def establish(*args: object, **_kwargs: object) -> FakeBleClient:
        calls.append(args)
        return clients[len(calls) - 1]

    async def close_stale(address: str) -> None:
        stale.append(address)

    monkeypatch.setattr(meters, "establish_connection", establish)
    monkeypatch.setattr(meters, "close_stale_connections_by_address", close_stale)
    return calls


@pytest.mark.parametrize(
    ("pair", "properties", "expect_response"),
    [
        # Like rd-usb: a characteristic that supports acknowledged writes gets them.
        (TC_BLE_CHARACTERISTICS[0], ["write", "write-without-response"], True),
        (TC_BLE_CHARACTERISTICS[1], ["write-without-response"], False),
        (TC_BLE_CHARACTERISTICS[0], ["write"], True),
    ],
)
async def test_tc_ble_read(
    monkeypatch: pytest.MonkeyPatch,
    pair: tuple[str, str],
    properties: list[str],
    *,
    expect_response: bool,
) -> None:
    client = ble_client(pair[0], pair[1], properties, tc_response())
    _patch_connect(monkeypatch, [client])
    reading = await TcBleMeter(lambda: DEVICE, "TC66C").read()
    assert reading.voltage == pytest.approx(5.1234)
    assert client.writes == [(pair[0], b"bgetva\r\n", expect_response)]


async def test_tc_ble_keeps_connection_between_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    calls = _patch_connect(monkeypatch, [client])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    await meter.read()
    await meter.read()
    assert len(calls) == 1


async def test_tc_ble_reconnects_after_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    first = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    second = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    calls = _patch_connect(monkeypatch, [first, second])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    await meter.read()
    first.is_connected = False
    await meter.read()
    assert len(calls) == 2
    assert second.writes


async def test_tc_ble_out_of_range() -> None:
    with pytest.raises(TransportError, match="not in range"):
        await TcBleMeter(lambda: None, "TC66C").read()


async def test_tc_ble_unknown_characteristics(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ble_client(
        "0000aaaa-0000-1000-8000-00805f9b34fb",
        "0000bbbb-0000-1000-8000-00805f9b34fb",
        ["write"],
        None,
    )
    _patch_connect(monkeypatch, [client])
    with pytest.raises(TransportError, match="none of the known"):
        await TcBleMeter(lambda: DEVICE, "TC66C").read()
    assert client.disconnects == 1


async def test_tc_ble_no_answer_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], None)
    _patch_connect(monkeypatch, [client])
    with pytest.raises(TransportError, match="0 of 192"):
        await TcBleMeter(lambda: DEVICE, "TC66C").read()


async def test_tc_ble_send_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], None)
    _patch_connect(monkeypatch, [client])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    await meter.send(TcCommand.NEXT_PAGE)
    await meter.close()
    assert client.writes == [(TC_BLE_CHARACTERISTICS[1][0], b"bnextp\r\n", True)]
    assert client.disconnects == 1


async def test_tc_ble_closes_stale_connection_once(monkeypatch: pytest.MonkeyPatch) -> None:
    first = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    second = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    _patch_connect(monkeypatch, [first, second])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    await meter.read()
    first.is_connected = False
    await meter.read()
    # Only before the very first connection; later ones must not tear down our own link.
    assert [DEVICE.address] == STALE_CLOSES


async def test_tc_ble_timeout_drops_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    silent = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], None)
    fresh = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    calls = _patch_connect(monkeypatch, [silent, fresh])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    with pytest.raises(TransportError):
        await meter.read()
    assert silent.disconnects == 1
    await meter.read()
    assert len(calls) == 2


@pytest.mark.parametrize("error", [asyncio.CancelledError(), EOFError("link gone")])
async def test_tc_ble_subscribe_failure_disconnects(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    client = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], None)
    client.subscribe_error = error
    _patch_connect(monkeypatch, [client])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    # Cancellation propagates as itself; EOFError (a bleak retry error) becomes TransportError.
    expected = (
        asyncio.CancelledError if isinstance(error, asyncio.CancelledError) else TransportError
    )
    with pytest.raises(expected):
        await meter.read()
    assert client.disconnects == 1


async def test_tc_ble_failed_disconnect_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    client.disconnect_error = EOFError("already gone")
    _patch_connect(monkeypatch, [client])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    await meter.read()
    await meter.close()
    assert client.disconnects == 1


async def test_cancelled_exchange_retrieves_worker_error() -> None:
    unhandled: list[dict[str, object]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))
    started = threading.Event()
    release = threading.Event()

    def respond(_data: bytes) -> bytes:
        started.set()
        release.wait(5)
        msg = "meter vanished"
        raise TransportError(msg)

    meter = UmMeter(FakeLink(respond=respond))
    task = asyncio.ensure_future(meter.read())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    gc.collect()
    await asyncio.sleep(0)
    assert unhandled == []


async def test_tc_ble_write_failure_drops_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    first = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    first.write_error = BleakError("GATT write failed")
    second = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    calls = _patch_connect(monkeypatch, [first, second])
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    with pytest.raises(TransportError, match="BLE write to TC66C failed"):
        await meter.read()
    assert first.disconnects == 1
    # The next poll starts over with a fresh connection.
    assert (await meter.read()).voltage == pytest.approx(5.1234)
    assert len(calls) == 2


async def test_tc_ble_disconnect_callback_forgets_client(monkeypatch: pytest.MonkeyPatch) -> None:
    first = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    second = ble_client(*TC_BLE_CHARACTERISTICS[1], ["write"], tc_response())
    callbacks: list[Callable[[object], None]] = []
    clients = [first, second]

    async def establish(*_args: object, **kwargs: Any) -> FakeBleClient:  # noqa: ANN401 - bleak-retry-connector kwargs.
        callbacks.append(kwargs["disconnected_callback"])
        return clients[len(callbacks) - 1]

    async def close_stale(_address: str) -> None:
        pass

    monkeypatch.setattr(meters, "establish_connection", establish)
    monkeypatch.setattr(meters, "close_stale_connections_by_address", close_stale)
    meter = TcBleMeter(lambda: DEVICE, "TC66C")
    await meter.read()
    # A callback for some other client is ignored.
    callbacks[0](second)
    await meter.read()
    assert len(callbacks) == 1
    # BlueZ reports our client gone, although bleak still says connected.
    callbacks[0](first)
    await meter.read()
    assert len(callbacks) == 2
