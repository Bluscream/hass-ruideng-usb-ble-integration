"""UM frame parsing and command encoding."""

from __future__ import annotations

from pathlib import Path

import pytest

from custom_components.ruideng_usb_meter.protocol.errors import FrameError
from custom_components.ruideng_usb_meter.protocol.um import (
    ChargingMode,
    DataGroup,
    UmCommand,
    UmModel,
    find_frame_start,
    parse_frame,
    um34c_checksum,
)

from .frames import UmFields, um_frame


def test_um25c_uses_millivolts_and_tenth_milliamps() -> None:
    reading = parse_frame(um_frame(UmFields(model=UmModel.UM25C, voltage=5123, current=12345)))
    assert reading.model is UmModel.UM25C
    assert reading.voltage == pytest.approx(5.123)
    assert reading.current == pytest.approx(1.2345)


@pytest.mark.parametrize("model", [UmModel.UM24C, UmModel.UM34C])
def test_um24c_um34c_use_centivolts_and_milliamps(model: UmModel) -> None:
    reading = parse_frame(um_frame(UmFields(model=model, voltage=512, current=1234)))
    assert reading.voltage == pytest.approx(5.12)
    assert reading.current == pytest.approx(1.234)


def test_all_fields_decoded() -> None:
    reading = parse_frame(um_frame())
    assert reading.power == pytest.approx(6.324)
    assert reading.temperature_c == 27
    assert reading.temperature_f == 80
    assert reading.selected_group == 3
    assert reading.groups[0] == DataGroup(0, 0)
    assert reading.groups[9] == DataGroup(90, 900)
    assert len(reading.groups) == 10
    assert reading.data_plus == pytest.approx(2.70)
    assert reading.data_minus == pytest.approx(2.65)
    assert reading.charging_mode is ChargingMode.QC3
    assert reading.record_charge_mah == 1500
    assert reading.record_energy_mwh == 7500
    assert reading.record_threshold == pytest.approx(0.15)
    assert reading.record_time == 3725
    assert reading.recording is True
    assert reading.screen_timeout == 3
    assert reading.brightness == 4
    assert reading.resistance == pytest.approx(4.1)
    assert reading.screen == 2


@pytest.mark.parametrize("raw_mode", [0, 9, 0xFFFF])
def test_unmapped_charging_mode_is_unknown(raw_mode: int) -> None:
    assert parse_frame(um_frame(UmFields(mode=raw_mode))).charging_mode is ChargingMode.UNKNOWN


def test_bad_trailer_rejected_for_um25c() -> None:
    with pytest.raises(FrameError, match="trailer"):
        parse_frame(um_frame(UmFields(trailer=0x1234)))


def test_um34c_checksum_accepted() -> None:
    reading = parse_frame(um_frame(UmFields(model=UmModel.UM34C)))
    assert reading.model is UmModel.UM34C


def test_um34c_bad_checksum_rejected() -> None:
    frame = bytearray(um_frame(UmFields(model=UmModel.UM34C)))
    frame[129] ^= 0x01
    with pytest.raises(FrameError, match="UM34C checksum"):
        parse_frame(frame)


def test_um34c_checksum_covers_listed_bytes_only() -> None:
    frame = bytearray(um_frame(UmFields(model=UmModel.UM34C)))
    # Byte 2 (voltage high byte) is outside the checksum, byte 3 inside it.
    frame[2] ^= 0xFF
    assert um34c_checksum(frame) == frame[129]
    frame[3] ^= 0xFF
    assert um34c_checksum(frame) != frame[129]


LIVE_FRAMES = [
    bytes.fromhex(line.removeprefix("raw ").strip())
    for line in (Path(__file__).parent / "fixtures" / "um34c_live_frames.txt")
    .read_text(encoding="utf-8")
    .splitlines()
    if line.startswith("raw ")
]


def test_live_frames_present() -> None:
    assert len(LIVE_FRAMES) == 3


@pytest.mark.parametrize("frame", LIVE_FRAMES)
def test_real_um34c_frame(frame: bytes) -> None:
    # Captured from the owner's UM34C over RFCOMM: no load, 5.45 V, 22 °C, group 9.
    assert um34c_checksum(frame) == frame[129] == 0xB0
    reading = parse_frame(frame)
    assert reading.model is UmModel.UM34C
    assert reading.voltage == pytest.approx(5.45)
    assert reading.current == 0
    assert reading.temperature_c == 22
    assert reading.selected_group == 9
    assert reading.resistance == pytest.approx(9999.9)


def test_um34c_checksum_known_value() -> None:
    frame = bytearray(130)
    frame[1] = 0x4C
    frame[127] = 0x0F
    assert um34c_checksum(frame) == 0x43


def test_unknown_model_rejected() -> None:
    frame = bytearray(um_frame())
    frame[0:2] = b"\x12\x34"
    with pytest.raises(FrameError, match="Unknown UM model"):
        parse_frame(frame)


def test_short_frame_rejected() -> None:
    with pytest.raises(FrameError, match="too short"):
        parse_frame(um_frame()[:129])


def test_find_frame_start_skips_garbage() -> None:
    assert find_frame_start(b"\x00\x01\x02" + um_frame()) == 3
    assert find_frame_start(b"\x00\x01\x02") == -1


def test_model_capabilities() -> None:
    assert not UmModel.UM24C.has_previous_screen
    assert not UmModel.UM24C.has_group_select
    assert UmModel.UM25C.has_group_select
    assert UmModel.UM34C.has_previous_screen
    assert UmModel.UM25C.high_resolution
    assert not UmModel.UM34C.high_resolution


def test_command_bytes() -> None:
    assert UmCommand.select_group(0) == b"\xa0"
    assert UmCommand.select_group(9) == b"\xa9"
    assert UmCommand.set_threshold(30) == b"\xce"
    assert UmCommand.set_brightness(5) == b"\xd5"
    assert UmCommand.set_screen_timeout(9) == b"\xe9"


@pytest.mark.parametrize(
    ("builder", "value"),
    [
        (UmCommand.select_group, 10),
        (UmCommand.set_threshold, 31),
        (UmCommand.set_brightness, 6),
        (UmCommand.set_screen_timeout, -1),
    ],
)
def test_command_range_checked(builder: object, value: int) -> None:
    assert callable(builder)
    with pytest.raises(ValueError, match="must be between"):
        builder(value)
