"""Helpers shared by the config and options flows for rd-usb servers."""

from __future__ import annotations

import logging
import re

from homeassistant.core import HomeAssistant
from yarl import URL

from .const import Family
from .coordinator import build_rdusb_client
from .protocol.errors import RdTechError
from .protocol.rdusb import RdUsbServerInfo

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
    if url.scheme not in {"http", "https"} or not url.host:
        return None
    return url.with_path(url.path.rstrip("/") + "/").with_query(None).with_fragment(None)


MAC_PATTERN = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def normalize_mac(text: str) -> str | None:
    """Return ``AA:BB:CC:DD:EE:FF`` for a typed MAC address, or None when it is not one."""
    address = text.strip().upper().replace("-", ":")
    return address if MAC_PATTERN.match(address) else None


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


async def probe_rdusb(hass: HomeAssistant, url: URL) -> RdUsbServerInfo | None:
    """Read rd-usb's start page; None when the URL does not lead to rd-usb."""
    try:
        return await build_rdusb_client(hass, str(url)).fetch_info()
    except RdTechError as err:
        _LOGGER.debug("rd-usb probe of %s failed: %s", url, err)
        return None
