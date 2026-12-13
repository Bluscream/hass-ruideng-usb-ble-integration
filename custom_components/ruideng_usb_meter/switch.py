"""Start and stop rd-usb's measurement from Home Assistant."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Final

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_RDUSB_URL, DOMAIN, RDUSB_SESSION_NAME
from .coordinator import RdTechConfigEntry, RdUsbRuntime
from .entity import RdTechEntity
from .ownership import async_clear_issue, create_issue, redact_url
from .protocol.rdusb import RdUsbClient, RdUsbReading, RdUsbStatus

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1

# How long rd-usb may take to report the close, and how long it must then stay off the meter.
CLOSE_TIMEOUT: Final = 10.0
RETAKE_WINDOW: Final = 3.0
_HOLDING: Final = frozenset({RdUsbStatus.CONNECTING, RdUsbStatus.CONNECTED})

RDUSB_CONNECTED = SwitchEntityDescription(key="rdusb_connected", translation_key="rdusb_connected")


async def async_setup_entry(
    hass: HomeAssistant,  # noqa: ARG001 - required platform signature.
    entry: RdTechConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the switch for entries that read through rd-usb."""
    runtime = entry.runtime_data
    if isinstance(runtime, RdUsbRuntime):
        async_add_entities([RdUsbConnectedSwitch(runtime)])


class RdUsbConnectedSwitch(RdTechEntity[RdUsbReading], SwitchEntity):
    """On while rd-usb is connected (or connecting) to the meter.

    Its state comes from the rd-usb client, not from the coordinator: the coordinator fails
    whenever rd-usb is idle, which is exactly when this switch matters.
    """

    def __init__(self, runtime: RdUsbRuntime) -> None:
        """Bind the rd-usb client."""
        super().__init__(runtime.coordinator, RDUSB_CONNECTED)
        self._client = runtime.client

    async def async_added_to_hass(self) -> None:
        """Follow the client's status pushes."""
        await super().async_added_to_hass()
        self.async_on_remove(self._client.add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        """Usable whenever rd-usb itself is reachable, whether or not it measures."""
        return self._client.server_connected

    @property
    def is_on(self) -> bool:
        """Return whether rd-usb is connected to the meter."""
        return self._client.status in _HOLDING

    async def async_turn_on(self, **_kwargs: Any) -> None:  # noqa: ANN401 - signature fixed by Home Assistant.
        """Ask rd-usb to connect to the meter."""
        async_clear_issue(self.hass, self.coordinator.config_entry)
        await self.coordinator.async_command(lambda: self._client.open_meter(RDUSB_SESSION_NAME))

    async def async_turn_off(self, **_kwargs: Any) -> None:  # noqa: ANN401 - signature fixed by Home Assistant.
        """Ask rd-usb to disconnect from the meter, and say so when it does not stay off.

        Something outside Home Assistant (a watchdog, another client) may reopen rd-usb's
        session right after the close. The meter then stays with rd-usb; that is not fought,
        but it is reported: a repair issue names the server and the service call fails.
        """
        entry = self.coordinator.config_entry
        async_clear_issue(self.hass, entry)
        if not self.is_on:
            # Nothing to close; do not wait out the retake window for nothing.
            return
        # Listen before sending: rd-usb may report the close and the retake in one burst.
        watch = _StatusWatch(self._client)
        try:
            await self.coordinator.async_command(self._client.close_meter)
            released = await watch.async_released()
        finally:
            watch.remove()
        if released is True:
            return
        holder = redact_url(str(entry.data[CONF_RDUSB_URL]))
        if released is None:
            _LOGGER.warning("rd-usb at %s did not report closing its session", holder)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="meter_held",
                translation_placeholders={"holder": holder},
            )
        _LOGGER.warning(
            "rd-usb at %s reconnected to %s right after Home Assistant closed its session; "
            "something else keeps reopening it, so the meter stays with rd-usb",
            holder,
            entry.title,
        )
        create_issue(self.hass, entry, holder, "meter_retaken")
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="meter_retaken",
            translation_placeholders={"holder": holder},
        )


class _StatusWatch:
    """Follows rd-usb's status pushes around a ``close``."""

    def __init__(self, client: RdUsbClient) -> None:
        self._client = client
        # A session that is already off needs no acknowledgement.
        self._closed = client.status not in _HOLDING
        self._changed = asyncio.Event()
        self.remove = client.add_listener(self._on_change)

    def _on_change(self) -> None:
        if self._client.status not in _HOLDING:
            self._closed = True
        self._changed.set()

    async def async_released(self) -> bool | None:
        """Wait for rd-usb to leave the meter and stay off it for ``RETAKE_WINDOW``.

        True when it did, False when it took the meter back, None when the close was never
        reported within ``CLOSE_TIMEOUT``.
        """
        deadline = time.monotonic() + CLOSE_TIMEOUT
        # The close counts once rd-usb reports it; "connected" before that is the old session.
        while not self._closed:
            if not await self._wait(deadline - time.monotonic()):
                return None
        settle = time.monotonic() + RETAKE_WINDOW
        while (remaining := settle - time.monotonic()) > 0:
            if self._client.status in _HOLDING:
                return False
            await self._wait(remaining)
        return self._client.status not in _HOLDING

    async def _wait(self, seconds: float) -> bool:
        """Wait up to ``seconds`` for a status push; False when none arrives."""
        if seconds <= 0:
            return False
        try:
            async with asyncio.timeout(seconds):
                await self._changed.wait()
        except TimeoutError:
            return False
        self._changed.clear()
        return True
