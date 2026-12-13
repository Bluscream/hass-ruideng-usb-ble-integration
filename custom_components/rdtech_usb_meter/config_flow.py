"""Config and options flows."""

from __future__ import annotations

import logging
import re
from fnmatch import fnmatch
from typing import Any

import probatio
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from serial.tools import list_ports

from .const import (
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_MODEL,
    CONF_SCAN_INTERVAL,
    CONF_TRANSPORT,
    DEFAULT_CHANNEL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    Family,
    Transport,
)
from .coordinator import build_meter
from .protocol.errors import RdTechError
from .protocol.tc import TcReading
from .protocol.um import UmReading

_LOGGER = logging.getLogger(__name__)

# Advertised names of the TC66C's BLE module; keep in step with manifest.json.
BLE_NAME_PATTERNS = ("TC66*", "BT24-M")
MAC_PATTERN = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def is_tc66c_advertisement(info: BluetoothServiceInfoBleak) -> bool:
    """Whether an advertisement looks like a TC66C."""
    return any(fnmatch(info.name, pattern) for pattern in BLE_NAME_PATTERNS)


def _list_serial_ports() -> list[SelectOptionDict]:
    """Return the serial ports present; blocking, runs in the executor."""
    return [
        SelectOptionDict(value=port.device, label=f"{port.device} - {port.description}")
        for port in sorted(list_ports.comports(), key=lambda port: port.device)
    ]


class RdTechConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a meter over BLE, Bluetooth classic or a serial port."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with nothing discovered."""
        self._discovery: BluetoothServiceInfoBleak | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RdTechOptionsFlow:  # noqa: ARG004 - signature fixed by Home Assistant.
        """Return the options flow."""
        return RdTechOptionsFlow()

    async def _probe(self, data: dict[str, Any]) -> UmReading | TcReading | None:
        """Read once from the meter; None when it does not answer."""
        meter = build_meter(self.hass, data)
        try:
            return await meter.read()
        except RdTechError as err:
            _LOGGER.debug("Probe of %s failed: %s", data, err)
            return None
        finally:
            await meter.close()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:  # noqa: ARG002 - menu step.
        """Choose how the meter is connected."""
        return self.async_show_menu(step_id="user", menu_options=["ble", "rfcomm", "serial"])

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a TC66C found by the Bluetooth integration."""
        if not is_tc66c_advertisement(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._discovery = discovery_info
        self.context["title_placeholders"] = {"name": discovery_info.name}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered TC66C and check that it answers."""
        if self._discovery is None:
            return self.async_abort(reason="no_devices_found")
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._create_ble_entry(self._discovery)
            if result is not None:
                return result
            errors["base"] = "cannot_connect"
        self._set_confirm_only()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._discovery.name},
            errors=errors,
        )

    async def async_step_ble(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a TC66C from the devices the Bluetooth integration currently sees."""
        errors: dict[str, str] = {}
        configured = self._async_current_ids(include_ignore=False)
        found = {
            info.address: info
            for info in async_discovered_service_info(self.hass, connectable=True)
            if is_tc66c_advertisement(info) and info.address not in configured
        }
        if user_input is not None:
            info = found.get(user_input[CONF_ADDRESS])
            if info is None:
                errors["base"] = "no_devices_found"
            else:
                await self.async_set_unique_id(info.address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                result = await self._create_ble_entry(info)
                if result is not None:
                    return result
                errors["base"] = "cannot_connect"
        if not found:
            return self.async_abort(reason="no_devices_found")
        options = [
            SelectOptionDict(value=address, label=f"{info.name} ({address})")
            for address, info in found.items()
        ]
        return self.async_show_form(
            step_id="ble",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ADDRESS): SelectSelector(
                        SelectSelectorConfig(options=options)
                    )
                }
            ),
            errors=errors,
        )

    async def _create_ble_entry(self, info: BluetoothServiceInfoBleak) -> ConfigFlowResult | None:
        data: dict[str, Any] = {
            CONF_TRANSPORT: Transport.BLE,
            CONF_FAMILY: Family.TC66,
            CONF_ADDRESS: info.address,
            CONF_MODEL: "TC66C",
        }
        if await self._probe(data) is None:
            return None
        return self.async_create_entry(title=f"TC66C {info.address}", data=data)

    async def async_step_rfcomm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Connect to a UM24C/UM25C/UM34C over Bluetooth classic."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address = str(user_input[CONF_ADDRESS]).strip().upper().replace("-", ":")
            if not MAC_PATTERN.match(address):
                errors[CONF_ADDRESS] = "invalid_address"
            else:
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                data: dict[str, Any] = {
                    CONF_TRANSPORT: Transport.RFCOMM,
                    CONF_FAMILY: Family.UM,
                    CONF_ADDRESS: address,
                    CONF_CHANNEL: int(user_input[CONF_CHANNEL]),
                }
                reading = await self._probe(data)
                if isinstance(reading, UmReading):
                    data[CONF_MODEL] = reading.model.name
                    return self.async_create_entry(
                        title=f"{reading.model.name} {address}", data=data
                    )
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="rfcomm",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Required(CONF_ADDRESS): str,
                        probatio.Required(CONF_CHANNEL, default=DEFAULT_CHANNEL): NumberSelector(
                            NumberSelectorConfig(min=1, max=30, mode=NumberSelectorMode.BOX)
                        ),
                    }
                ),
                user_input,
            ),
            errors=errors,
        )

    async def async_step_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Connect over a serial port: TC66 USB, or a UM meter's SPP/TTL port."""
        errors: dict[str, str] = {}
        if user_input is not None:
            family = Family(user_input[CONF_FAMILY])
            data: dict[str, Any] = {
                CONF_TRANSPORT: Transport.SERIAL,
                CONF_FAMILY: family,
                CONF_PORT: str(user_input[CONF_PORT]).strip(),
            }
            reading = await self._probe(data)
            if reading is None:
                errors["base"] = "cannot_connect"
            else:
                return await self._create_serial_entry(data, reading)
        ports = await self.hass.async_add_executor_job(_list_serial_ports)
        return self.async_show_form(
            step_id="serial",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(
                    {
                        probatio.Required(CONF_PORT): SelectSelector(
                            SelectSelectorConfig(
                                options=ports,
                                custom_value=True,
                                mode=SelectSelectorMode.DROPDOWN,
                            )
                        ),
                        probatio.Required(CONF_FAMILY, default=Family.TC66): SelectSelector(
                            SelectSelectorConfig(
                                options=[family.value for family in Family],
                                translation_key="family",
                            )
                        ),
                    }
                ),
                user_input,
            ),
            errors=errors,
        )

    async def _create_serial_entry(
        self, data: dict[str, Any], reading: UmReading | TcReading
    ) -> ConfigFlowResult:
        port = data[CONF_PORT]
        if isinstance(reading, TcReading):
            # The serial number survives the port being renumbered.
            await self.async_set_unique_id(f"tc66_{reading.serial_number}", raise_on_progress=False)
            data[CONF_MODEL] = reading.model or "TC66"
        else:
            await self.async_set_unique_id(f"serial_{port}", raise_on_progress=False)
            data[CONF_MODEL] = reading.model.name
        self._abort_if_unique_id_configured(updates={CONF_PORT: port})
        return self.async_create_entry(title=f"{data[CONF_MODEL]} {port}", data=data)


class RdTechOptionsFlow(OptionsFlow):
    """Change the poll interval."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show or store the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL])}
            )
        current = self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_SCAN_INTERVAL, default=current): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_SCAN_INTERVAL,
                            max=MAX_SCAN_INTERVAL,
                            step=1,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    )
                }
            ),
        )
