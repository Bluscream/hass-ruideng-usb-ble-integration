"""Helpers shared by the config and options flows for rd-usb servers."""

from __future__ import annotations

import logging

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


def rdusb_unique_id(host: str, port: int | None) -> str:
    """Build the unique ID of an entry created for an rd-usb server from host and port."""
    return f"rdusb_{host.rstrip('.').lower()}:{port or 80}"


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
