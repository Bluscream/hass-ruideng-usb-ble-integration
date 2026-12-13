"""One active path per meter: free the meter from rd-usb before connecting directly.

UM meters accept exactly one RFCOMM link and the TC66C one BLE link, so a direct connection and
an rd-usb session to the same meter would lock each other out. When a direct entry is set up
(also after a switch back from rd-usb), it asks every rd-usb server Home Assistant knows of
whether that server holds the meter, and closes the session first. A server that keeps holding
it is not fought: the entry stays unavailable and a repair issue names the holder.

After setup, failed polls only look for a holder and raise the repair issue: someone who starts
rd-usb on purpose keeps it until the entry is reloaded.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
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
from .protocol.rdusb import RdUsbClient, RdUsbServerInfo, RdUsbStatus, redact

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY: Final = f"{DOMAIN}.rdusb_servers"
STORAGE_VERSION: Final = 1
RELEASE_TIMEOUT: Final = 15.0
RELEASE_POLL: Final = 0.5
# All servers are asked at once; none may hold up setup or a failed poll for longer than this.
QUERY_BUDGET: Final = 5.0
# A discovered server unreachable for this long (seconds) is forgotten until rediscovered.
FORGET_AFTER: Final = 24 * 3600.0


@dataclass(slots=True)
class _Servers:
    """rd-usb servers announced by mDNS or the Supervisor, kept across restarts."""

    store: Store[list[str]]
    urls: set[str]
    # Servers seen unreachable, with when the outage began (the log says it once per outage).
    unreachable: dict[str, float] = field(default_factory=dict)

    def save(self) -> None:
        self.store.async_delay_save(lambda: sorted(self.urls), 1.0)


_SERVERS: HassKey[_Servers] = HassKey(f"{DOMAIN}_discovered_rdusb")


class MeterHeldError(RdTechError):
    """An rd-usb server holds the meter and did not let go."""

    def __init__(self, holder: str) -> None:
        """Name the holder (a redacted URL)."""
        super().__init__(f"rd-usb at {holder} holds the meter")
        self.holder = holder


async def _async_servers(hass: HomeAssistant) -> _Servers:
    if (servers := hass.data.get(_SERVERS)) is not None:
        return servers
    store: Store[list[str]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
    stored = await store.async_load() or []
    # Another caller may have loaded the store while this one waited.
    return hass.data.setdefault(_SERVERS, _Servers(store, {str(url) for url in stored}))


async def async_remember_server(hass: HomeAssistant, url: str) -> None:
    """Record an rd-usb server found by discovery; it survives a restart."""
    servers = await _async_servers(hass)
    if url not in servers.urls:
        servers.urls.add(url)
        servers.save()


def _entry_servers(hass: HomeAssistant) -> set[str]:
    return {
        str(url)
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (url := entry.data.get(CONF_RDUSB_URL))
    }


def issue_id(entry: ConfigEntry) -> str:
    """Repair issue ID for an entry whose meter is held elsewhere."""
    return f"meter_held_{entry.entry_id}"


@callback
def async_clear_issue(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the entry's repair issue, if any."""
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry))


def _address(entry: ConfigEntry) -> str | None:
    """Return the MAC to look for, or None when this entry does not release rd-usb sessions.

    Only direct Bluetooth entries can be matched: rd-usb's page shows MAC addresses, not which
    local serial port belongs to which meter.
    """
    address = entry.data.get(CONF_ADDRESS)
    if (
        entry.data.get(CONF_TRANSPORT) == Transport.RDUSB
        or not address
        or not entry.options.get(CONF_RELEASE_RDUSB, DEFAULT_RELEASE_RDUSB)
    ):
        return None
    return str(address)


async def async_release_meter(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Close any rd-usb session holding this direct entry's meter; MeterHeldError if one stays."""
    if (address := _address(entry)) is None:
        async_clear_issue(hass, entry)
        return
    try:
        await async_release_address(hass, address, _own_server(entry))
    except MeterHeldError as err:
        create_issue(hass, entry, err.holder, "meter_held")
        raise
    async_clear_issue(hass, entry)


def _own_server(entry: ConfigEntry) -> str | None:
    """Return the rd-usb server this entry reads, or read before switching to direct."""
    url = entry.data.get(CONF_RDUSB_URL)
    return str(url) if url else None


async def async_release_address(
    hass: HomeAssistant, address: str, own_server: str | None = None
) -> None:
    """Close every known rd-usb session on the meter at ``address``; MeterHeldError if one stays.

    ``own_server`` is the entry's own rd-usb server. It also counts as the holder when it is
    connected to a meter whose MAC its page does not show, e.g. the add-on's pty bridge
    ``/run/rd-usb/rfcomm0`` with ``UM34C-Serial``. Also used by the config and options flows
    before a direct probe, where no entry exists yet.
    """
    for url, client in await _async_holders(hass, address, own_server):
        holder = redact_url(url)
        _LOGGER.info("rd-usb at %s holds %s; closing its session first", holder, address)
        if not await _close_session(client):
            raise MeterHeldError(holder)


async def async_release_server(hass: HomeAssistant, url: str) -> None:
    """Close the session of the rd-usb server at ``url`` if it has one; MeterHeldError if it stays.

    For an entry without a MAC (serial) switching back from its own rd-usb server.
    """
    client = build_rdusb_client(hass, url)
    try:
        async with asyncio.timeout(QUERY_BUDGET):
            info = await client.fetch_info()
    except (RdTechError, TimeoutError) as err:
        _LOGGER.info("rd-usb at %s is unreachable: %s", redact_url(url), str(err) or "timed out")
        return
    if info.status in {RdUsbStatus.CONNECTED, RdUsbStatus.CONNECTING}:
        _LOGGER.info("rd-usb at %s has a session; closing it first", redact_url(url))
        if not await _close_session(client):
            raise MeterHeldError(redact_url(url))


async def async_check_holder(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """After failed polls: raise the repair issue and MeterHeldError if rd-usb holds the meter.

    The session is left alone; the user may be running rd-usb on purpose.
    """
    if (address := _address(entry)) is None:
        async_clear_issue(hass, entry)
        return
    if holders := await _async_holders(hass, address, _own_server(entry)):
        holder = redact_url(holders[0][0])
        create_issue(hass, entry, holder, "meter_in_use")
        raise MeterHeldError(holder)
    async_clear_issue(hass, entry)


def create_issue(hass: HomeAssistant, entry: ConfigEntry, holder: str, key: str) -> None:
    """Raise the entry's repair issue ``key``, naming the rd-usb server that holds the meter."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=key,
        translation_placeholders={"meter": entry.title, "holder": holder},
    )


async def _async_holders(
    hass: HomeAssistant, address: str, own_server: str | None = None
) -> list[tuple[str, RdUsbClient]]:
    """Ask every known server at once which of them holds ``address``.

    Known are the servers of entries (current or before a switch) and those from discovery.
    """
    servers = await _async_servers(hass)
    urls = sorted(servers.urls | _entry_servers(hass))
    clients = [build_rdusb_client(hass, url) for url in urls]
    results = await asyncio.gather(
        *(_fetch_within_budget(client) for client in clients),
        return_exceptions=True,
    )
    holders: list[tuple[str, RdUsbClient]] = []
    for url, client, result in zip(urls, clients, results, strict=True):
        if isinstance(result, RdUsbServerInfo):
            servers.unreachable.pop(url, None)
            if result.holds(address) or (url == own_server and result.holds_unidentified):
                holders.append((url, client))
        elif isinstance(result, RdTechError | TimeoutError):
            _unreachable(hass, servers, url, result)
        elif isinstance(result, BaseException):
            raise result
    return holders


async def _fetch_within_budget(client: RdUsbClient) -> RdUsbServerInfo:
    async with asyncio.timeout(QUERY_BUDGET):
        return await client.fetch_info()


def _unreachable(hass: HomeAssistant, servers: _Servers, url: str, err: BaseException) -> None:
    now = time.monotonic()
    if url not in servers.unreachable:
        servers.unreachable[url] = now
        _LOGGER.info("rd-usb at %s is unreachable: %s", redact_url(url), str(err) or "timed out")
    # A discovered server without an entry that stays away this long is gone for good; a short
    # outage (reboot, Wi-Fi) must not forget it, as mDNS may not announce it again soon.
    if (
        url in servers.urls
        and url not in _entry_servers(hass)
        and now - servers.unreachable[url] >= FORGET_AFTER
    ):
        servers.urls.discard(url)
        servers.save()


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
