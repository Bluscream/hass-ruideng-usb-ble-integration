"""One active path per meter: free the meter from rd-usb before connecting directly.

UM meters accept exactly one RFCOMM link and the TC66C one BLE link, so a direct connection and
an rd-usb session to the same meter would lock each other out. Before a direct entry connects, it
asks every rd-usb server Home Assistant knows of whether that server holds the meter, and closes
the session first. A server that keeps holding it is not fought: the entry stays unavailable
and a repair issue names the holder.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.hass_dict import HassKey
from yarl import URL

from .const import (
    CONF_RDUSB_URL,
    CONF_RELEASE_RDUSB,
    CONF_TRANSPORT,
    DEFAULT_RELEASE_RDUSB,
    DOMAIN,
    Transport,
)
from .coordinator import build_rdusb_client
from .protocol.errors import RdTechError
from .protocol.rdusb import RdUsbClient, RdUsbStatus, redact

_LOGGER = logging.getLogger(__name__)

# rd-usb servers announced by mDNS or the Supervisor, whether or not an entry was made for them.
DISCOVERED_SERVERS: HassKey[set[str]] = HassKey(f"{DOMAIN}_discovered_rdusb")
RELEASE_TIMEOUT: Final = 15.0
RELEASE_POLL: Final = 0.5


class MeterHeldError(RdTechError):
    """An rd-usb server holds the meter and did not let go."""

    def __init__(self, holder: str) -> None:
        """Name the holder (a redacted URL)."""
        super().__init__(f"rd-usb at {holder} holds the meter and did not release it")
        self.holder = holder


@callback
def remember_server(hass: HomeAssistant, url: str) -> None:
    """Record an rd-usb server found by discovery."""
    hass.data.setdefault(DISCOVERED_SERVERS, set()).add(url)


@callback
def known_servers(hass: HomeAssistant) -> set[str]:
    """Every rd-usb URL known from entries (current or before a switch) and from discovery."""
    discovered: set[str] = hass.data.get(DISCOVERED_SERVERS) or set()
    urls = set(discovered)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if url := entry.data.get(CONF_RDUSB_URL):
            urls.add(str(url))
    return urls


def issue_id(entry: ConfigEntry) -> str:
    """Repair issue ID for an entry whose meter is held elsewhere."""
    return f"meter_held_{entry.entry_id}"


async def async_release_meter(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Make sure no rd-usb server holds this direct entry's meter; raise MeterHeldError if one does.

    Only Bluetooth entries can be matched: rd-usb's page shows MAC addresses, not which local
    serial port belongs to which meter.
    """
    address = entry.data.get(CONF_ADDRESS)
    if (
        entry.data.get(CONF_TRANSPORT) == Transport.RDUSB
        or not address
        or not entry.options.get(CONF_RELEASE_RDUSB, DEFAULT_RELEASE_RDUSB)
    ):
        return
    for url in sorted(known_servers(hass)):
        client = build_rdusb_client(hass, url)
        try:
            info = await client.fetch_info()
        except RdTechError as err:
            _LOGGER.debug("Skipping rd-usb at %s: %s", redact_url(url), err)
            continue
        if not info.holds(str(address)):
            continue
        holder = redact_url(url)
        _LOGGER.info("rd-usb at %s holds %s; closing its session first", holder, address)
        if not await _close_session(client):
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id(entry),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="meter_held",
                translation_placeholders={"meter": entry.title, "holder": holder},
            )
            raise MeterHeldError(holder)
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry))


def redact_url(url: str) -> str:
    """Return ``url`` without credentials, for logs and the repair issue."""
    return str(redact(URL(url)))


async def _close_session(client: RdUsbClient) -> bool:
    """Send ``close`` and wait until rd-usb reports the meter disconnected."""
    try:
        await client.start()
        await client.close_meter()
        deadline = time.monotonic() + RELEASE_TIMEOUT
        while time.monotonic() < deadline:
            await asyncio.sleep(RELEASE_POLL)
            info = await client.fetch_info()
            if info.status is RdUsbStatus.DISCONNECTED:
                return True
    except RdTechError as err:
        _LOGGER.warning("Could not close the rd-usb session: %s", err)
    finally:
        await client.stop()
    return False
