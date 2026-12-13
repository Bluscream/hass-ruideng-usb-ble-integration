"""Helpers shared by the config and options flows for rd-usb servers."""

import asyncio
import logging
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, Final

from homeassistant.const import CONF_ADDRESS
from homeassistant.core import HomeAssistant
from homeassistant.util.hass_dict import HassKey
from yarl import URL

from .const import CONF_RDUSB_URL, CONF_TRANSPORT, DOMAIN, Family
from .coordinator import build_meter, build_rdusb_client
from .ownership import MeterHeldError, async_release_address, async_release_server
from .protocol.errors import RdTechError
from .protocol.rdusb import RdUsbServerInfo, redact
from .protocol.tc import TcReading
from .protocol.um import UmReading

_LOGGER = logging.getLogger(__name__)


def normalize_rdusb_url(text: str) -> URL | None:
    """Parse a user-typed server address; ``nas:5010`` becomes ``http://nas:5010/``."""
    text = text.strip()
    if "://" not in text:
        text = f"http://{text}"
    try:
        url = URL(text)
    except ValueError:
        return None
    # Credentials would pass the page probe but never reach Socket.IO (it connects to origin()).
    if url.scheme not in {"http", "https"} or not url.host or url.user or url.password:
        return None
    return url.with_path(url.path.rstrip("/") + "/").with_query(None).with_fragment(None)


def same_server(first: str, second: str) -> bool:
    """Whether two rd-usb URLs name the same server, ignoring case, default ports and slashes.

    Synchronous and name-based; :func:`async_same_server` also matches aliases of one host.
    """
    a, b = normalize_rdusb_url(first), normalize_rdusb_url(second)
    if a is None or b is None:
        return first == second
    return (a.scheme, a.host, a.port, a.path) == (b.scheme, b.host, b.port, b.path)


# Host name -> its addresses, resolved once per Home Assistant run (see async_same_server).
_RESOLVED: HassKey[dict[str, frozenset[str]]] = HassKey(f"{DOMAIN}_resolved_hosts")
RESOLVE_BUDGET: Final = 2.0


async def _async_addresses(hass: HomeAssistant, host: str) -> frozenset[str]:
    """Return the IP addresses of ``host``, resolved once and cached; the name if it fails."""
    try:
        return frozenset({str(ip_address(host))})
    except ValueError:
        pass
    cache = hass.data.setdefault(_RESOLVED, {})
    if (known := cache.get(host)) is not None:
        return known
    try:
        async with asyncio.timeout(RESOLVE_BUDGET):
            infos = await hass.loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        addresses = frozenset(str(info[4][0]) for info in infos) or frozenset({host})
    except OSError, TimeoutError:
        addresses = frozenset({host})
    cache[host] = addresses
    return addresses


async def async_same_server(hass: HomeAssistant, first: str, second: str) -> bool:
    """Whether two rd-usb URLs reach the same server, also under different host names.

    ``nas``, ``nas.local`` and the NAS's IP are one server: each host name is resolved once
    (at most 2 s, cached for the run), and two URLs match when port and path are equal and the
    addresses overlap. Resolving per comparison would stall flows on slow or missing DNS; the
    server itself offers no stable ID to compare instead. Port-mapped aliases (an add-on's
    container port vs the host port) cannot be told apart this way; the meter identity
    (configured MAC, announced ``meters``) covers those.
    """
    if same_server(first, second):
        return True
    a, b = normalize_rdusb_url(first), normalize_rdusb_url(second)
    if a is None or b is None or a.host is None or b.host is None:
        return False
    if (a.scheme, a.port, a.path) != (b.scheme, b.port, b.path):
        return False
    return bool(await _async_addresses(hass, a.host) & await _async_addresses(hass, b.host))


MAC_PATTERN = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def normalize_mac(text: str) -> str | None:
    """Return ``AA:BB:CC:DD:EE:FF`` for a typed MAC address, or None when it is not one."""
    address = text.strip().upper().replace("-", ":")
    return address if MAC_PATTERN.match(address) else None


_MAC_IN_TEXT = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")


def meter_macs(value: object) -> set[str]:
    """Return the MACs in a discovery ``meters`` field (a list or a comma-separated string).

    Entries may carry more than the MAC (e.g. ``UM34C@00:16:A6:00:1C:E3``); only MACs count.
    """
    items = value if isinstance(value, list | tuple) else [value or ""]
    return {
        mac.upper().replace("-", ":") for item in items for mac in _MAC_IN_TEXT.findall(str(item))
    }


INGRESS_PATH = re.compile(r"^/api/hassio_ingress/([^/]+)/")


def ingress_token(path: str) -> str | None:
    """Return the Supervisor ingress token in a URL path, if it is an ingress path."""
    match = INGRESS_PATH.match(path)
    return match.group(1) if match else None


def rdusb_unique_id(host: str, port: int | None, path: str = "/") -> str:
    """Build the unique ID of an rd-usb entry.

    Behind ingress the token identifies the add-on wherever it is reached from; otherwise
    host, port and path do. The plain ``/`` path keeps the format of earlier versions.
    """
    token = ingress_token(path)
    if token is not None:
        return f"rdusb_ingress_{token}"
    base = f"rdusb_{host.rstrip('.').lower()}:{port or 80}"
    clean = path.strip("/")
    return f"{base}/{clean}" if clean else base


def family_of(info: RdUsbServerInfo) -> Family:
    """Return the protocol family of the meter rd-usb is configured for."""
    return Family.TC66 if info.is_tc66 else Family.UM


@dataclass(slots=True)
class DirectProbe:
    """Outcome of a direct probe: the reading, or the form error and its placeholders."""

    reading: UmReading | TcReading | None = None
    error: str = "cannot_connect"
    placeholders: dict[str, str] = field(default_factory=dict)


async def probe_direct(
    hass: HomeAssistant, data: dict[str, Any], options: Mapping[str, Any] | None = None
) -> DirectProbe:
    """Free the meter from rd-usb, then read it once over the direct transport in ``data``.

    A meter accepts one connection, so a Bluetooth address held by a known rd-usb server is
    released first, as at entry setup. ``data``'s own rd-usb URL (an entry switching back from
    rd-usb) is released even when its page shows no MAC, e.g. the add-on's pty bridge.
    """
    own = str(data[CONF_RDUSB_URL]) if data.get(CONF_RDUSB_URL) else None
    try:
        if address := data.get(CONF_ADDRESS):
            await async_release_address(hass, str(address), own)
        elif own is not None:
            await async_release_server(hass, own)
    except MeterHeldError as err:
        return DirectProbe(error="held_by_rdusb", placeholders={"holder": err.holder})
    # `options` carries e.g. the pinned local Bluetooth adapter of an existing entry.
    meter = build_meter(hass, data, options)
    try:
        return DirectProbe(reading=await meter.read())
    except RdTechError as err:
        _LOGGER.debug("Probe over %s failed: %s", data.get(CONF_TRANSPORT), err)
        return DirectProbe()
    finally:
        await meter.close()


async def probe_rdusb(hass: HomeAssistant, url: URL) -> RdUsbServerInfo | None:
    """Read rd-usb's start page; None when the URL does not lead to rd-usb."""
    try:
        return await build_rdusb_client(hass, str(url)).fetch_info()
    except RdTechError as err:
        _LOGGER.debug("rd-usb probe of %s failed: %s", redact(url), err)
        return None
