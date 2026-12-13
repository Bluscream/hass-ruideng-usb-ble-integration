"""Options: poll interval, and switching an entry between a direct connection and rd-usb.

Switching changes only the entry's data. The entry, its unique ID and therefore every entity ID
and its history stay the same; the update listener reloads the entry with the new transport.
"""

from __future__ import annotations

from typing import Any

import probatio
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ADDRESS
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
)

from .const import (
    CONF_ADAPTER,
    CONF_DIRECT_TRANSPORT,
    CONF_FAMILY,
    CONF_RDUSB_URL,
    CONF_RELEASE_RDUSB,
    CONF_SCAN_INTERVAL,
    CONF_TRANSPORT,
    DEFAULT_RELEASE_RDUSB,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    Transport,
)
from .flow_helpers import family_of, normalize_mac, normalize_rdusb_url, probe_rdusb


class RdTechOptionsFlow(OptionsFlow):
    """Change the poll interval or the transport."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:  # noqa: ARG002 - menu step.
        """Offer the settings and whichever transport switch applies."""
        data = self.config_entry.data
        options = ["settings"]
        if data.get(CONF_TRANSPORT) != Transport.RDUSB:
            options.append("use_rdusb")
        elif CONF_DIRECT_TRANSPORT in data:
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
            elif self._url_in_use(str(url)):
                errors["base"] = "rdusb_in_use"
            else:
                return self._switch(
                    {
                        **data,
                        CONF_TRANSPORT: Transport.RDUSB,
                        CONF_DIRECT_TRANSPORT: data[CONF_TRANSPORT],
                        CONF_RDUSB_URL: str(url),
                    }
                )
        return self.async_show_form(
            step_id="use_rdusb",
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
        if user_input is not None:
            data = dict(self.config_entry.data)
            data[CONF_TRANSPORT] = data.pop(CONF_DIRECT_TRANSPORT)
            return self._switch(data)
        return self.async_show_form(step_id="use_direct")

    def _url_in_use(self, url: str) -> bool:
        """Whether another entry already reads through the rd-usb server at ``url``."""
        return any(
            entry.entry_id != self.config_entry.entry_id
            and entry.data.get(CONF_TRANSPORT) == Transport.RDUSB
            and entry.data.get(CONF_RDUSB_URL) == url
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    def _switch(self, data: dict[str, Any]) -> ConfigFlowResult:
        # The data change reloads the entry; the unchanged options do not reload it again.
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        return self.async_create_entry(data=dict(self.config_entry.options))
