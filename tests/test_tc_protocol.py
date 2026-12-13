"""TC66 response decryption, validation and decoding."""

from __future__ import annotations

import pytest

from custom_components.ruideng_usb_meter.protocol import tc
from custom_components.ruideng_usb_meter.protocol.errors import FrameError

from .frames import TcFields, tc_plain, tc_response


def test_crc16_modbus_check_value() -> None:
    # The catalogued check value of CRC-16/MODBUS for "123456789".
    assert tc.crc16_modbus(b"123456789") == 0x4B37


def test_key_matches_published_key() -> None:
    assert tc.AES_KEY.hex() == ("5821fa5601b2f02687ff1204622a4fb086f40260816f9a0ba7f106619ab87288")


def test_decrypt_round_trip() -> None:
    plain = tc_plain()
    assert tc.decrypt(tc.encrypt(plain)) == plain
    assert tc.encrypt(plain) != plain


def test_decode_all_fields() -> None:
    reading = tc.parse_response(tc_response())
    assert reading.model == "TC66"
    assert reading.firmware == "1.14"
    assert reading.serial_number == 123456
    assert reading.voltage == pytest.approx(5.1234)
    assert reading.current == pytest.approx(1.23456)
    assert reading.power == pytest.approx(6.325)
    assert reading.resistance == pytest.approx(41.5)
    assert reading.groups == (tc.TcGroup(120, 610), tc.TcGroup(5, 25))
    assert reading.temperature_c == 29
    assert reading.data_plus == pytest.approx(0.60)
    assert reading.data_minus == pytest.approx(0.59)


def test_negative_temperature() -> None:
    reading = tc.parse_response(tc_response(TcFields(temp_sign=1, temperature=5)))
    assert reading.temperature_c == -5


def test_crc_mismatch_rejected() -> None:
    plain = bytearray(tc_plain())
    plain[50] ^= 0xFF
    with pytest.raises(FrameError, match="CRC"):
        tc.parse_response(tc.encrypt(plain))


def test_wrong_header_rejected() -> None:
    plain = bytearray(tc_plain())
    plain[64:68] = b"pacX"
    with pytest.raises(FrameError, match="does not start with"):
        tc.parse_response(tc.encrypt(plain))


@pytest.mark.parametrize("length", [0, 191, 193])
def test_wrong_length_rejected(length: int) -> None:
    with pytest.raises(FrameError, match="must be 192 bytes"):
        tc.parse_response(bytes(length))


def test_command_encodings() -> None:
    assert tc.TcCommand.GET_VALUES.serial_bytes() == b"getva"
    assert tc.TcCommand.GET_VALUES.ble_bytes() == b"bgetva\r\n"
    assert tc.TcCommand.ROTATE_SCREEN.ble_bytes() == b"brotat\r\n"
    assert tc.TcCommand.PREVIOUS_PAGE.serial_bytes() == b"lastp"
    assert tc.TcCommand.NEXT_PAGE.serial_bytes() == b"nextp"
