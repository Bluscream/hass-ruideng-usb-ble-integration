"""Reconfigure: change where an entry finds its meter without deleting it.

The rd-usb URL, the RFCOMM address and channel, the BLE address or the serial port can change.
The entry, its unique ID and its entities stay. Nothing is saved before a probe succeeds, and
the one-connection rule holds: the entry's own link is closed first and rd-usb holders are
released before a direct probe (probe_direct).
"""

from typing import Any

import probatio
from homeassistant.components.usb import get_serial_by_id
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_ADDRESS, CONF_PORT
from homeassistant.helpers.selector import NumberSelector, NumberSelectorConfig, NumberSelectorMode
from yarl import URL

from .const import (
    CONF_CHANNEL,
    CONF_RDUSB_URL,
    CONF_SERIAL,
    CONF_TRANSPORT,
    DEFAULT_CHANNEL,
    Transport,
)
from .flow_helpers import normalize_mac, normalize_rdusb_url, probe_direct, probe_rdusb
from .protocol.tc import TcReading
from .protocol.um import UmReading


class ReconfigureMixin(ConfigFlow):
    """The reconfigure step of the config flow."""

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the new connection details of the entry's current transport."""
        entry = self._get_reconfigure_entry()
        transport = Transport(entry.data[CONF_TRANSPORT])
        errors: dict[str, str] = {}
        placeholders = {"holder": ""}
        if user_input is not None:
            new, field_error = await self._reconfigured_data(entry, transport, user_input)
            if new is None:
                errors.update(field_error)
            else:
                check = self._check_rdusb if transport is Transport.RDUSB else self._check_direct
                error = await check(entry, new, placeholders)
                if error is None:
                    return self.async_update_reload_and_abort(entry, data=new)
                errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(_schema(transport)), user_input or dict(entry.data)
            ),
            description_placeholders=placeholders,
            errors=errors,
        )

    async def _reconfigured_data(
        self, entry: ConfigEntry, transport: Transport, user_input: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Return the entry data with the form applied, or None and the field errors."""
        new = dict(entry.data)
        if transport is Transport.RDUSB:
            url = normalize_rdusb_url(str(user_input.get(CONF_RDUSB_URL, "")))
            if url is None:
                return None, {CONF_RDUSB_URL: "invalid_url"}
            new[CONF_RDUSB_URL] = str(url)
        elif transport is Transport.SERIAL:
            port = str(user_input.get(CONF_PORT, "")).strip()
            if not port:
                return None, {CONF_PORT: "invalid_port"}
            new[CONF_PORT] = await self.hass.async_add_executor_job(get_serial_by_id, port)
        else:
            address = normalize_mac(str(user_input.get(CONF_ADDRESS, "")))
            if address is None:
                return None, {CONF_ADDRESS: "invalid_address"}
            if self._address_in_other_entry(entry, address):
                return None, {CONF_ADDRESS: "meter_configured"}
            new[CONF_ADDRESS] = address
            if transport is Transport.RFCOMM:
                new[CONF_CHANNEL] = int(user_input.get(CONF_CHANNEL) or DEFAULT_CHANNEL)
        return new, {}

    async def _check_rdusb(
        self, entry: ConfigEntry, new: dict[str, Any], _placeholders: dict[str, str]
    ) -> str | None:
        info = await probe_rdusb(self.hass, URL(new[CONF_RDUSB_URL]))
        if info is None:
            return "cannot_connect_rdusb"
        address = entry.data.get(CONF_ADDRESS)
        if info.meter_address and address and info.meter_address != str(address).upper():
            return "rdusb_wrong_meter"
        return None

    async def _check_direct(
        self, entry: ConfigEntry, new: dict[str, Any], placeholders: dict[str, str]
    ) -> str | None:
        """Free the meter (our own link included), probe it, and restore the entry on failure."""
        was_active = entry.state in {ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY}
        await self.hass.config_entries.async_unload(entry.entry_id)
        probe = await probe_direct(self.hass, new, entry.options)
        reading = probe.reading
        error: str | None = None
        if reading is None:
            error = probe.error
            placeholders.update(probe.placeholders)
        elif not _same_meter(entry, reading):
            error = "wrong_meter"
        if error is not None and was_active:
            await self.hass.config_entries.async_setup(entry.entry_id)
        return error

    def _address_in_other_entry(self, entry: ConfigEntry, address: str) -> bool:
        return any(
            other.entry_id != entry.entry_id
            and address in {str(other.unique_id).upper(), str(other.data.get(CONF_ADDRESS, ""))}
            for other in self._async_current_entries(include_ignore=False)
        )


def _same_meter(entry: ConfigEntry, reading: UmReading | TcReading) -> bool:
    """Whether ``reading`` comes from the kind of meter (and TC66 unit) the entry reads."""
    if isinstance(reading, TcReading):
        serial = entry.data.get(CONF_SERIAL)
        return serial is None or str(serial) == str(reading.serial_number)
    return True


def _schema(transport: Transport) -> dict[Any, Any]:
    if transport is Transport.RDUSB:
        return {probatio.Required(CONF_RDUSB_URL): str}
    if transport is Transport.SERIAL:
        return {probatio.Required(CONF_PORT): str}
    schema: dict[Any, Any] = {probatio.Required(CONF_ADDRESS): str}
    if transport is Transport.RFCOMM:
        schema[probatio.Required(CONF_CHANNEL, default=DEFAULT_CHANNEL)] = NumberSelector(
            NumberSelectorConfig(min=1, max=30, mode=NumberSelectorMode.BOX)
        )
    return schema
