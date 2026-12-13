"""UM24C / UM25C / UM34C protocol.

The meters answer a single ``0xF0`` byte with a 130-byte big-endian frame. Field offsets follow
rd-usb (kolinger/rd-usb, ``interfaces/um.py``, GPL-3.0), the sigrok ``rdtech-um`` driver and the
sigrok wiki page "RDTech UM series".
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Final

from .errors import FrameError

FRAME_LENGTH: Final = 130
GROUP_COUNT: Final = 10
FRAME_TRAILER: Final = 0xFFF1

MAX_BRIGHTNESS: Final = 5
MAX_SCREEN_TIMEOUT: Final = 9
MAX_THRESHOLD_CENTIAMPS: Final = 30


class UmModel(IntEnum):
    """Model identifier sent in the first two bytes of every frame."""

    UM24C = 0x0963
    UM25C = 0x09C9
    UM34C = 0x0D4C

    @property
    def has_previous_screen(self) -> bool:
        """Whether ``0xF3`` means "previous screen" (it means "next group" on the UM24C)."""
        return self is not UmModel.UM24C

    @property
    def has_group_select(self) -> bool:
        """Whether ``0xA0 + n`` selects a data group directly."""
        return self is not UmModel.UM24C

    @property
    def high_resolution(self) -> bool:
        """The UM25C reports millivolts and 0.1 mA instead of centivolts and milliamps."""
        return self is UmModel.UM25C


class ChargingMode(StrEnum):
    """Charging protocol detected on the data lines."""

    UNKNOWN = "unknown"
    QC2 = "qc2"
    QC3 = "qc3"
    APPLE_2_4A = "apple_2_4a"
    APPLE_2_1A = "apple_2_1a"
    APPLE_1_0A = "apple_1_0a"
    APPLE_0_5A = "apple_0_5a"
    DCP_1_5A = "dcp_1_5a"
    SAMSUNG = "samsung"


_CHARGING_MODES: Final[dict[int, ChargingMode]] = {
    1: ChargingMode.QC2,
    2: ChargingMode.QC3,
    3: ChargingMode.APPLE_2_4A,
    4: ChargingMode.APPLE_2_1A,
    5: ChargingMode.APPLE_1_0A,
    6: ChargingMode.APPLE_0_5A,
    7: ChargingMode.DCP_1_5A,
    8: ChargingMode.SAMSUNG,
}

_MODEL_IDS: Final = frozenset(model.value for model in UmModel)


@dataclass(frozen=True, slots=True)
class DataGroup:
    """Accumulated charge and energy of one data group."""

    charge_mah: int
    energy_mwh: int


@dataclass(frozen=True, slots=True)
class UmReading:
    """One decoded UM frame."""

    model: UmModel
    voltage: float
    current: float
    power: float
    temperature_c: int
    temperature_f: int
    selected_group: int
    groups: tuple[DataGroup, ...]
    data_plus: float
    data_minus: float
    charging_mode: ChargingMode
    record_charge_mah: int
    record_energy_mwh: int
    record_threshold: float
    record_time: int
    recording: bool
    screen_timeout: int
    brightness: int
    resistance: float
    screen: int


_HEADER = struct.Struct(">HHHIHHH")
_GROUP = struct.Struct(">II")
_TAIL = struct.Struct(">HHHIIHIHHHIHH")


def find_frame_start(buffer: bytes | bytearray) -> int:
    """Return the offset of the first plausible frame start, or -1.

    Used to resynchronise when a stream starts mid-frame. A start is plausible when two bytes form a
    known model identifier.
    """
    for offset in range(len(buffer) - 1):
        if (buffer[offset] << 8 | buffer[offset + 1]) in _MODEL_IDS:
            return offset
    return -1


# Bytes the UM34C XORs into its checksum byte 129, from libsigrok rdtech-um ``csum_ok_um34c``.
UM34C_CHECKSUM_POSITIONS: Final = (
    1, 3, 7, 9, 15, 17, 19, 23, 31, 39, 41, 45, 49, 53, 55, 57,
    59, 63, 67, 69, 73, 79, 83, 89, 97, 99, 109, 111, 113, 119, 121, 127,
)  # fmt: skip


def um34c_checksum(frame: bytes | bytearray) -> int:
    """XOR of the bytes the UM34C covers with its checksum."""
    checksum = 0
    for position in UM34C_CHECKSUM_POSITIONS:
        checksum ^= frame[position]
    return checksum


def _check_trailer(model: UmModel, frame: bytes | bytearray) -> None:
    if model is UmModel.UM34C:
        if um34c_checksum(frame) != frame[129]:
            msg = f"UM34C checksum 0x{frame[129]:02x} != 0x{um34c_checksum(frame):02x}"
            raise FrameError(msg)
        return
    trailer = int.from_bytes(frame[128:130], "big")
    if trailer != FRAME_TRAILER:
        msg = f"UM frame trailer 0x{trailer:04x} is not 0x{FRAME_TRAILER:04x}"
        raise FrameError(msg)


def parse_frame(frame: bytes | bytearray) -> UmReading:
    """Decode one 130-byte frame.

    Raises:
        FrameError: when the frame is too short, from an unknown model, or fails its trailer check.

    """
    if len(frame) < FRAME_LENGTH:
        msg = f"UM frame too short: {len(frame)} of {FRAME_LENGTH} bytes"
        raise FrameError(msg)
    model_id, raw_voltage, raw_current, power_mw, temp_c, temp_f, group = _HEADER.unpack_from(frame)
    try:
        model = UmModel(model_id)
    except ValueError as err:
        msg = f"Unknown UM model identifier 0x{model_id:04x}"
        raise FrameError(msg) from err
    _check_trailer(model, frame)

    groups = tuple(
        DataGroup(*_GROUP.unpack_from(frame, 16 + index * _GROUP.size))
        for index in range(GROUP_COUNT)
    )
    (
        data_plus,
        data_minus,
        mode,
        record_mah,
        record_mwh,
        threshold,
        record_time,
        recording,
        timeout,
        brightness,
        resistance,
        screen,
        _trailer,
    ) = _TAIL.unpack_from(frame, 96)

    voltage_divisor, current_divisor = (1000, 10000) if model.high_resolution else (100, 1000)
    return UmReading(
        model=model,
        voltage=raw_voltage / voltage_divisor,
        current=raw_current / current_divisor,
        power=power_mw / 1000,
        temperature_c=temp_c,
        temperature_f=temp_f,
        selected_group=group,
        groups=groups,
        data_plus=data_plus / 100,
        data_minus=data_minus / 100,
        charging_mode=_CHARGING_MODES.get(mode, ChargingMode.UNKNOWN),
        record_charge_mah=record_mah,
        record_energy_mwh=record_mwh,
        record_threshold=threshold / 100,
        record_time=record_time,
        recording=recording == 1,
        screen_timeout=timeout,
        brightness=brightness,
        resistance=resistance / 10,
        screen=screen,
    )


class UmCommand:
    """Single-byte commands. The meters send no acknowledgement for any of them."""

    REQUEST_DATA: Final = b"\xf0"
    NEXT_SCREEN: Final = b"\xf1"
    ROTATE_SCREEN: Final = b"\xf2"
    # 0xF3 is "previous screen" on the UM25C/UM34C and "next data group" on the UM24C.
    PREVIOUS_SCREEN_OR_NEXT_GROUP: Final = b"\xf3"
    CLEAR_GROUP: Final = b"\xf4"

    @staticmethod
    def select_group(group: int) -> bytes:
        """Select data group 0-9."""
        _check_range("group", group, GROUP_COUNT - 1)
        return bytes([0xA0 + group])

    @staticmethod
    def set_threshold(centiamps: int) -> bytes:
        """Set the recording threshold in 10 mA steps, 0-30 (0.00-0.30 A)."""
        _check_range("threshold", centiamps, MAX_THRESHOLD_CENTIAMPS)
        return bytes([0xB0 + centiamps])

    @staticmethod
    def set_brightness(level: int) -> bytes:
        """Set the backlight level, 0-5."""
        _check_range("brightness", level, MAX_BRIGHTNESS)
        return bytes([0xD0 + level])

    @staticmethod
    def set_screen_timeout(minutes: int) -> bytes:
        """Set the screen-off timeout in minutes, 0-9 (0 disables it)."""
        _check_range("screen timeout", minutes, MAX_SCREEN_TIMEOUT)
        return bytes([0xE0 + minutes])


def _check_range(name: str, value: int, maximum: int) -> None:
    if not 0 <= value <= maximum:
        msg = f"{name} must be between 0 and {maximum}, got {value}"
        raise ValueError(msg)
