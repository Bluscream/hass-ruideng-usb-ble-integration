"""TC66 / TC66C protocol.

``getva`` (over USB serial) or ``bgetva`` plus CRLF (over BLE) returns 192 bytes encrypted with
AES-256-ECB under a fixed key. Decrypted, they are three 64-byte blocks headed ``pac1``,
``pac2`` and ``pac3``, each ending in a CRC-16/MODBUS of its first 60 bytes stored as a
little-endian u32. Offsets follow rd-usb (kolinger/rd-usb, ``interfaces/tc.py``, GPL-3.0) and the
sigrok ``rdtech-tc`` driver.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .errors import FrameError

RESPONSE_LENGTH: Final = 192
BLOCK_LENGTH: Final = 64
GROUP_COUNT: Final = 2

# The key ships in the vendor's Android app as signed Java bytes.
AES_KEY: Final = bytes(
    value & 0xFF
    for value in (
        88, 33, -6, 86, 1, -78, -16, 38, -121, -1, 18, 4, 98, 42, 79, -80,
        -122, -12, 2, 96, -127, 111, -102, 11, -89, -15, 6, 97, -102, -72, 114, -120,
    )
)  # fmt: skip

_U32 = struct.Struct("<I")


class TcCommand(StrEnum):
    """ASCII commands. Over BLE they are sent with a ``b`` prefix and CRLF suffix."""

    GET_VALUES = "getva"
    NEXT_PAGE = "nextp"
    PREVIOUS_PAGE = "lastp"
    ROTATE_SCREEN = "rotat"

    def serial_bytes(self) -> bytes:
        """Encode for the USB serial port."""
        return self.value.encode("ascii")

    def ble_bytes(self) -> bytes:
        """Encode for the BLE write characteristic."""
        return f"b{self.value}\r\n".encode("ascii")


@dataclass(frozen=True, slots=True)
class TcGroup:
    """Accumulated charge and energy of one data group."""

    charge_mah: int
    energy_mwh: int


@dataclass(frozen=True, slots=True)
class TcReading:
    """One decoded TC66 response."""

    model: str
    firmware: str
    serial_number: int
    voltage: float
    current: float
    power: float
    resistance: float
    groups: tuple[TcGroup, ...]
    temperature_c: int
    data_plus: float
    data_minus: float


def crc16_modbus(data: bytes | bytearray) -> int:
    """CRC-16/MODBUS (poly 0xA001 reflected, init 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def decrypt(raw: bytes | bytearray) -> bytes:
    """Decrypt a 192-byte response."""
    if len(raw) != RESPONSE_LENGTH:
        msg = f"TC66 response must be {RESPONSE_LENGTH} bytes, got {len(raw)}"
        raise FrameError(msg)
    decryptor = Cipher(algorithms.AES(AES_KEY), modes.ECB()).decryptor()  # noqa: S305 - the meter's own fixed protocol, not a security choice.
    return decryptor.update(bytes(raw)) + decryptor.finalize()


def encrypt(plain: bytes | bytearray) -> bytes:
    """Encrypt a 192-byte payload the way the meter does; used to build test frames."""
    encryptor = Cipher(algorithms.AES(AES_KEY), modes.ECB()).encryptor()  # noqa: S305 - see decrypt().
    return encryptor.update(bytes(plain)) + encryptor.finalize()


def _u32(data: bytes, offset: int) -> int:
    value: int = _U32.unpack_from(data, offset)[0]
    return value


def _check_blocks(data: bytes) -> None:
    for index in range(3):
        block = data[index * BLOCK_LENGTH : (index + 1) * BLOCK_LENGTH]
        header = f"pac{index + 1}".encode("ascii")
        if block[:4] != header:
            msg = f"TC66 block {index + 1} does not start with {header!r}"
            raise FrameError(msg)
        if crc16_modbus(block[:60]) != _u32(block, 60):
            msg = f"TC66 block {header.decode()} failed its CRC check"
            raise FrameError(msg)


def _ascii(data: bytes) -> str:
    return data.decode("ascii", errors="replace").strip("\x00 ")


def parse_response(raw: bytes | bytearray) -> TcReading:
    """Decrypt, validate and decode one 192-byte response.

    Raises:
        FrameError: when the response has the wrong length or fails a header or CRC check.

    """
    data = decrypt(raw)
    _check_blocks(data)
    sign = -1 if _u32(data, 88) == 1 else 1
    return TcReading(
        model=_ascii(data[4:8]),
        firmware=_ascii(data[8:12]),
        serial_number=_u32(data, 12),
        voltage=_u32(data, 48) / 10000,
        current=_u32(data, 52) / 100000,
        power=_u32(data, 56) / 10000,
        # rd-usb divides by 10, the sigrok wiki by 100; rd-usb has the field-tested value.
        resistance=_u32(data, 68) / 10,
        groups=tuple(
            TcGroup(_u32(data, 72 + index * 8), _u32(data, 76 + index * 8))
            for index in range(GROUP_COUNT)
        ),
        temperature_c=sign * _u32(data, 92),
        data_plus=_u32(data, 96) / 100,
        data_minus=_u32(data, 100) / 100,
    )
