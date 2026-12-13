"""Builders for synthesized meter frames, laid out exactly as the protocol modules decode them."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from custom_components.ruideng_usb_meter.protocol import tc, um


def encrypt(plain: bytes | bytearray) -> bytes:
    """Encrypt a 192-byte payload the way the meter does, to build test frames."""
    encryptor = Cipher(algorithms.AES(tc.AES_KEY), modes.ECB()).encryptor()  # noqa: S305 - the meter's fixed protocol.
    return encryptor.update(bytes(plain)) + encryptor.finalize()


@dataclass(slots=True)
class UmFields:
    """Raw (unscaled) UM frame fields."""

    model: um.UmModel = um.UmModel.UM25C
    voltage: int = 5123
    current: int = 12345
    power_mw: int = 6324
    temp_c: int = 27
    temp_f: int = 80
    group: int = 3
    groups: list[tuple[int, int]] = field(
        default_factory=lambda: [(index * 10, index * 100) for index in range(10)]
    )
    data_plus: int = 270
    data_minus: int = 265
    mode: int = 2
    record_mah: int = 1500
    record_mwh: int = 7500
    threshold: int = 15
    record_time: int = 3725
    recording: int = 1
    timeout: int = 3
    brightness: int = 4
    resistance: int = 41
    screen: int = 2
    # None: 0xFFF1, or a valid checksum on the UM34C.
    trailer: int | None = None


def um_frame(fields: UmFields | None = None) -> bytes:
    """Encode a 130-byte UM frame."""
    f = fields or UmFields()
    head = struct.pack(
        ">HHHIHHH", f.model, f.voltage, f.current, f.power_mw, f.temp_c, f.temp_f, f.group
    )
    groups = b"".join(struct.pack(">II", mah, mwh) for mah, mwh in f.groups)
    tail = struct.pack(
        ">HHHIIHIHHHIHH",
        f.data_plus,
        f.data_minus,
        f.mode,
        f.record_mah,
        f.record_mwh,
        f.threshold,
        f.record_time,
        f.recording,
        f.timeout,
        f.brightness,
        f.resistance,
        f.screen,
        f.trailer if f.trailer is not None else um.FRAME_TRAILER,
    )
    frame = bytearray(head + groups + tail)
    if f.model is um.UmModel.UM34C and f.trailer is None:
        frame[129] = um.um34c_checksum(frame)
    assert len(frame) == um.FRAME_LENGTH
    return bytes(frame)


@dataclass(slots=True)
class TcFields:
    """Raw (unscaled) TC66 payload fields."""

    model: bytes = b"TC66"
    firmware: bytes = b"1.14"
    serial_number: int = 123456
    voltage: int = 51234
    current: int = 123456
    power: int = 63250
    resistance: int = 415
    groups: tuple[tuple[int, int], ...] = ((120, 610), (5, 25))
    temp_sign: int = 0
    temperature: int = 29
    data_plus: int = 60
    data_minus: int = 59


def _seal(block: bytearray) -> bytes:
    struct.pack_into("<I", block, 60, tc.crc16_modbus(block[:60]))
    return bytes(block)


def tc_plain(fields: TcFields | None = None) -> bytes:
    """Build the decrypted 192-byte payload with valid headers and CRCs."""
    f = fields or TcFields()
    pac1 = bytearray(64)
    pac1[0:4] = b"pac1"
    pac1[4:8] = f.model
    pac1[8:12] = f.firmware
    struct.pack_into("<IIII", pac1, 12, f.serial_number, 0, 0, 0)
    struct.pack_into("<III", pac1, 48, f.voltage, f.current, f.power)
    pac2 = bytearray(64)
    pac2[0:4] = b"pac2"
    struct.pack_into("<I", pac2, 4, f.resistance)
    for index, (mah, mwh) in enumerate(f.groups):
        struct.pack_into("<II", pac2, 8 + index * 8, mah, mwh)
    struct.pack_into("<IIII", pac2, 24, f.temp_sign, f.temperature, f.data_plus, f.data_minus)
    pac3 = bytearray(64)
    pac3[0:4] = b"pac3"
    return _seal(pac1) + _seal(pac2) + _seal(pac3)


def tc_response(fields: TcFields | None = None) -> bytes:
    """Build the encrypted response as the meter sends it."""
    return encrypt(tc_plain(fields))
