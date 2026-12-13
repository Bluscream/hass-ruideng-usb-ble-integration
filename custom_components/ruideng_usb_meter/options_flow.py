"""Options: poll interval, and switching an entry between a direct connection and rd-usb.

Switching changes only the entry's data. The entry, its unique ID and therefore every entity ID
and its history stay the same; the update listener reloads the entry with the new transport.
"""

import asyncio
import logging
from typing import Any, Final

import probatio
from homeassistant.components.usb import get_serial_by_id
from homeassistant.config_entries import ConfigEntryState, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT, CONF_SCAN_INTERVAL
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
)
from yarl import URL

from .const import (
    CONF_ADAPTER,
    CONF_CHANNEL,
    CONF_DIRECT_TRANSPORT,
    CONF_FAMILY,
    CONF_RDUSB_URL,
    CONF_RELEASE_RDUSB,
    CONF_TRANSPORT,
    DEFAULT_CHANNEL,
    DEFAULT_RELEASE_RDUSB,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    RDUSB_SESSION_NAME,
    Family,
    Transport,
)
from .coordinator import RdUsbRuntime, build_rdusb_client
from .flow_helpers import (
    async_same_server,
    family_of,
    normalize_mac,
    normalize_rdusb_url,
    probe_direct,
    probe_rdusb,
)
from .protocol.errors import RdTechError
from .protocol.rdusb import RdUsbStatus
from .protocol.um import UmReading

_LOGGER = logging.getLogger(__name__)

# How long rd-usb may take to connect to the meter when an entry is switched to it.
OPEN_TIMEOUT: Final = 30.0

# Direct transports per meter family, the usual one first.
DIRECT_TRANSPORTS: Final = {
    Family.UM: (Transport.RFCOMM, Transport.SERIAL),
    Family.TC66: (Transport.BLE, Transport.SERIAL),
}


class RdTechOptionsFlow(OptionsFlow):
    """Change the poll interval or the transport."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:  # noqa: ARG002 - menu step.
        """Offer the settings and whichever transport switch applies."""
        data = self.config_entry.data
        options = ["settings"]
        if data.get(CONF_TRANSPORT) != Transport.RDUSB:
            options.append("use_rdusb")
        else:
            # Also for entries created via rd-usb: they pick a direct transport first.
            options.append("use_direct")
        return self.async_show_menu(step_id="init", menu_options=options)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show or store the poll interval and, for Bluetooth classic, the local adapter."""
        options = self.config_entry.options
        transport = self.config_entry.data.get(CONF_TRANSPORT)
        rfcomm = transport == Transport.RFCOMM
        bluetooth = transport in {Transport.RFCOMM, Transport.BLE}
        errors: dict[str, str] = {}
        if user_input is not None:
            new: dict[str, Any] = {
                **options,
                CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
            }
            if bluetooth:
                new[CONF_RELEASE_RDUSB] = bool(
                    user_input.get(CONF_RELEASE_RDUSB, DEFAULT_RELEASE_RDUSB)
                )
            if not rfcomm:
                # The field is hidden; keep the adapter for when the entry switches back.
                return self.async_create_entry(data=new)
            new.pop(CONF_ADAPTER, None)
            adapter_text = str(user_input.get(CONF_ADAPTER) or "").strip()
            adapter = normalize_mac(adapter_text) if adapter_text else None
            if adapter_text and adapter is None:
                errors[CONF_ADAPTER] = "invalid_address"
            else:
                if adapter is not None:
                    new[CONF_ADAPTER] = adapter
                return self.async_create_entry(data=new)
        schema: dict[Any, Any] = {
            probatio.Required(
                CONF_SCAN_INTERVAL,
                default=options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL,
                    max=MAX_SCAN_INTERVAL,
                    step=1,
                    unit_of_measurement="s",
                    mode=NumberSelectorMode.BOX,
                )
            )
        }
        if bluetooth:
            schema[
                probatio.Required(
                    CONF_RELEASE_RDUSB,
                    default=options.get(CONF_RELEASE_RDUSB, DEFAULT_RELEASE_RDUSB),
                )
            ] = bool
        if rfcomm:
            schema[probatio.Optional(CONF_ADAPTER)] = str
        return self.async_show_form(
            step_id="settings",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema),
                user_input or {CONF_ADAPTER: options.get(CONF_ADAPTER, "")},
            ),
            errors=errors,
        )

    async def async_step_use_rdusb(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Read this meter through an rd-usb server from now on."""
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        data = self.config_entry.data
        if user_input is not None:
            url = normalize_rdusb_url(str(user_input[CONF_RDUSB_URL]))
            info = await probe_rdusb(self.hass, url) if url else None
            if url is None:
                errors[CONF_RDUSB_URL] = "invalid_url"
            elif info is None:
                errors["base"] = "cannot_connect_rdusb"
            elif (info.model and family_of(info) != data[CONF_FAMILY]) or (
                info.meter_address is not None
                and data.get(CONF_ADDRESS)
                and info.meter_address != str(data[CONF_ADDRESS]).upper()
            ):
                # A page naming no model or MAC is trusted to read this entry's meter.
                errors["base"] = "rdusb_wrong_meter"
            elif await self._url_in_use(str(url)):
                errors["base"] = "rdusb_in_use"
            elif (error := await self._async_hand_over(str(url))) is not None:
                errors["base"] = "rdusb_open_failed"
                placeholders["error"] = error
            else:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data={
                        **data,
                        CONF_TRANSPORT: Transport.RDUSB,
                        CONF_DIRECT_TRANSPORT: data[CONF_TRANSPORT],
                        CONF_RDUSB_URL: str(url),
                    },
                )
                # The entry was unloaded for the hand-over, so no update listener reloads it.
                self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
                return self.async_create_entry(data=dict(self.config_entry.options))
        return self.async_show_form(
            step_id="use_rdusb",
            description_placeholders=placeholders,
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_RDUSB_URL): str}),
                user_input or {CONF_RDUSB_URL: data.get(CONF_RDUSB_URL, "http://")},
            ),
            errors=errors,
        )

    async def async_step_use_direct(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Go back to the direct connection this entry used before rd-usb."""
        if CONF_DIRECT_TRANSPORT not in self.config_entry.data:
            return await self.async_step_direct_setup()
        errors: dict[str, str] = {}
        placeholders = {"holder": ""}
        if user_input is not None:
            data = dict(self.config_entry.data)
            data[CONF_TRANSPORT] = data.pop(CONF_DIRECT_TRANSPORT)
            # Free the meter from rd-usb (its own server too) and read it once directly
            # before saving, so a failed switch never leaves a dead entry.
            probe = await probe_direct(self.hass, data, self.config_entry.options)
            if probe.reading is not None:
                return self._switch(data)
            errors["base"] = probe.error
            placeholders.update(probe.placeholders)
            await self._async_reopen_rdusb()
        return self.async_show_form(
            step_id="use_direct", errors=errors, description_placeholders=placeholders
        )

    async def _async_reopen_rdusb(self) -> None:
        """Give the meter back to rd-usb after a failed switch to direct."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        if not isinstance(runtime, RdUsbRuntime) or not runtime.client.server_connected:
            return
        try:
            await runtime.client.open_meter(RDUSB_SESSION_NAME)
        except RdTechError as err:
            _LOGGER.warning("Could not reopen rd-usb after a failed switch: %s", err)

    async def async_step_direct_setup(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Connect an entry created via rd-usb directly: pick the transport, free, probe."""
        data = self.config_entry.data
        family = Family(data[CONF_FAMILY])
        transports = DIRECT_TRANSPORTS[family]
        errors: dict[str, str] = {}
        placeholders = {"holder": ""}
        if user_input is not None:
            direct, error = await self._direct_data(user_input)
            if direct is None:
                errors[error] = "invalid_address" if error == CONF_ADDRESS else "invalid_port"
            elif self._meter_in_other_entry(direct.get(CONF_ADDRESS)):
                errors[CONF_ADDRESS] = "meter_configured"
            else:
                probe = await probe_direct(self.hass, {**data, **direct}, self.config_entry.options)
                reading = probe.reading
                if reading is None:
                    errors["base"] = probe.error
                    placeholders.update(probe.placeholders)
                    # The probe may have closed rd-usb's session; give the meter back.
                    await self._async_reopen_rdusb()
                else:
                    # build_meter picks the protocol by family, so the reading matches it.
                    model = reading.model.name if isinstance(reading, UmReading) else reading.model
                    new = {**data, **direct, CONF_MODEL: model or data[CONF_MODEL]}
                    new.pop(CONF_DIRECT_TRANSPORT, None)
                    return self._switch(new)
        suggested = user_input or {
            CONF_TRANSPORT: transports[0],
            CONF_ADDRESS: data.get(CONF_ADDRESS) or await self._rdusb_meter_address() or "",
            CONF_CHANNEL: DEFAULT_CHANNEL,
        }
        return self.async_show_form(
            step_id="direct_setup",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Required(CONF_TRANSPORT): SelectSelector(
                            SelectSelectorConfig(
                                options=[t.value for t in transports],
                                translation_key="direct_transport",
                            )
                        ),
                        probatio.Optional(CONF_ADDRESS): str,
                        probatio.Optional(CONF_CHANNEL): NumberSelector(
                            NumberSelectorConfig(min=1, max=30, mode=NumberSelectorMode.BOX)
                        ),
                        probatio.Optional(CONF_PORT): str,
                    }
                ),
                suggested,
            ),
            description_placeholders=placeholders,
            errors=errors,
        )

    async def _direct_data(self, user_input: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """Return the direct transport fields from the form, or None and the faulty field."""
        transport = Transport(user_input[CONF_TRANSPORT])
        if transport is Transport.SERIAL:
            port = str(user_input.get(CONF_PORT) or "").strip()
            if not port:
                return None, CONF_PORT
            if self.config_entry.data[CONF_FAMILY] == Family.UM:
                # As in the config flow: the by-id path survives the adapter moving ports.
                port = await self.hass.async_add_executor_job(get_serial_by_id, port)
            return {CONF_TRANSPORT: transport, CONF_PORT: port}, ""
        address = normalize_mac(str(user_input.get(CONF_ADDRESS) or ""))
        if address is None:
            return None, CONF_ADDRESS
        direct: dict[str, Any] = {CONF_TRANSPORT: transport, CONF_ADDRESS: address}
        if transport is Transport.RFCOMM:
            direct[CONF_CHANNEL] = int(user_input.get(CONF_CHANNEL) or DEFAULT_CHANNEL)
        return direct, ""

    async def _rdusb_meter_address(self) -> str | None:
        """Return the MAC rd-usb is configured for, to prefill the form."""
        url = self.config_entry.data.get(CONF_RDUSB_URL)
        info = await probe_rdusb(self.hass, URL(str(url))) if url else None
        return info.meter_address if info else None

    async def _async_hand_over(self, url: str) -> str | None:
        """Hand the meter to rd-usb: drop the direct link, ``open`` it there, wait for data.

        Returns None once rd-usb reports Connected, else the reason; the entry is then set up
        again with its direct connection, so a failed switch never leaves a dead entry.
        """
        entry = self.config_entry
        hass = self.hass
        if entry.state in {
            ConfigEntryState.SETUP_IN_PROGRESS,
            ConfigEntryState.UNLOAD_IN_PROGRESS,
        }:
            return "the entry is being set up or unloaded; try again in a moment"
        # Set up again after a failure if it was meant to run (loaded, or retrying).
        was_active = entry.state in {ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY}
        # Unloading closes the RFCOMM/BLE/serial link; the meter accepts only one connection.
        await hass.config_entries.async_unload(entry.entry_id)
        client = build_rdusb_client(hass, url, model_hint=str(entry.data.get(CONF_MODEL, "")))
        connected = asyncio.Event()

        def on_status() -> None:
            if client.status is RdUsbStatus.CONNECTED:
                connected.set()

        remove = client.add_listener(on_status)
        try:
            async with asyncio.timeout(OPEN_TIMEOUT):
                await client.start()
                on_status()
                if not connected.is_set():
                    await client.open_meter(RDUSB_SESSION_NAME)
                await connected.wait()
        except TimeoutError:
            error = f"rd-usb did not connect to the meter within {OPEN_TIMEOUT:.0f} s"
        except RdTechError as err:
            error = str(err)
        else:
            return None
        finally:
            remove()
            await client.stop()
        _LOGGER.warning("Could not hand %s to rd-usb: %s", entry.title, error)
        if was_active:
            await hass.config_entries.async_setup(entry.entry_id)
        return error

    async def _url_in_use(self, url: str) -> bool:
        """Whether another entry already reads through the rd-usb server at ``url``."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            other = entry.data.get(CONF_RDUSB_URL)
            if (
                entry.entry_id != self.config_entry.entry_id
                and entry.data.get(CONF_TRANSPORT) == Transport.RDUSB
                and other
                and await async_same_server(self.hass, str(other), url)
            ):
                return True
        return False

    def _meter_in_other_entry(self, address: object) -> bool:
        """Whether another entry already reads the meter at ``address`` (any transport)."""
        if not address:
            return False
        mac = str(address).upper()
        return any(
            entry.entry_id != self.config_entry.entry_id
            and mac in {str(entry.unique_id).upper(), str(entry.data.get(CONF_ADDRESS, "")).upper()}
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    def _switch(self, data: dict[str, Any]) -> ConfigFlowResult:
        # The data change reloads the entry; the unchanged options do not reload it again.
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        return self.async_create_entry(data=dict(self.config_entry.options))
