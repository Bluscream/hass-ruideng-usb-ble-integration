"""Constants for the RDTech USB meter integration."""

from enum import StrEnum
from typing import Final

DOMAIN: Final = "ruideng_usb_meter"
MANUFACTURER: Final = "RuiDeng (RDTech)"

CONF_TRANSPORT: Final = "transport"
CONF_FAMILY: Final = "family"
CONF_CHANNEL: Final = "channel"
# Local Bluetooth adapter address an RFCOMM link binds to (option; empty = kernel's choice).
CONF_ADAPTER: Final = "adapter"
# Close an rd-usb session holding the meter before connecting to it directly.
CONF_RELEASE_RDUSB: Final = "release_rdusb"
DEFAULT_RELEASE_RDUSB: Final = True

DEFAULT_CHANNEL: Final = 1
DEFAULT_SCAN_INTERVAL: Final = 5
MIN_SCAN_INTERVAL: Final = 1
MAX_SCAN_INTERVAL: Final = 3600

UM_BAUDRATE: Final = 9600
TC_BAUDRATE: Final = 115200

CONF_RDUSB_URL: Final = "rdusb_url"
# The direct transport an entry used before it was switched to rd-usb, so it can switch back.
CONF_DIRECT_TRANSPORT: Final = "direct_transport"
# A TC66's serial number: its identity across BLE and USB serial.
CONF_SERIAL: Final = "serial_number"
RDUSB_SESSION_NAME: Final = "Home Assistant"
# rd-usb pushes at its own rate; data older than this marks the entities unavailable.
RDUSB_MIN_STALE_AFTER: Final = 30.0
# ... or after this many poll intervals without data, whichever is longer.
RDUSB_STALE_POLLS: Final = 5
RDUSB_SERVICE_TYPE: Final = "_rd-usb._tcp.local."


class Transport(StrEnum):
    """How Home Assistant reaches the meter."""

    BLE = "ble"
    RFCOMM = "rfcomm"
    SERIAL = "serial"
    RDUSB = "rdusb"


class Family(StrEnum):
    """Protocol family."""

    UM = "um"
    TC66 = "tc66"
