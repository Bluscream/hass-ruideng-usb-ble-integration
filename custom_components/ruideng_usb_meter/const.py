"""Constants for the RDTech USB meter integration."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

DOMAIN: Final = "ruideng_usb_meter"
MANUFACTURER: Final = "RuiDeng (RDTech)"

CONF_TRANSPORT: Final = "transport"
CONF_FAMILY: Final = "family"
CONF_CHANNEL: Final = "channel"
CONF_MODEL: Final = "model"
CONF_SCAN_INTERVAL: Final = "scan_interval"

DEFAULT_CHANNEL: Final = 1
DEFAULT_SCAN_INTERVAL: Final = 5
MIN_SCAN_INTERVAL: Final = 1
MAX_SCAN_INTERVAL: Final = 3600

UM_BAUDRATE: Final = 9600
TC_BAUDRATE: Final = 115200


class Transport(StrEnum):
    """How Home Assistant reaches the meter."""

    BLE = "ble"
    RFCOMM = "rfcomm"
    SERIAL = "serial"


class Family(StrEnum):
    """Protocol family."""

    UM = "um"
    TC66 = "tc66"
