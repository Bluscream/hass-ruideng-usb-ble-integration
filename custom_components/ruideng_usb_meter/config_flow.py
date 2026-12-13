"""Config and options flows."""

import logging
from fnmatch import fnmatch
from typing import Any

import probatio
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.components.usb import get_serial_by_id
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlowResult,
)
from homeassistant.const import CONF_ADDRESS, CONF_MODEL, CONF_PORT
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from serial.tools import list_ports
from yarl import URL

from .const import (
    CONF_CHANNEL,
    CONF_FAMILY,
    CONF_RDUSB_URL,
    CONF_SERIAL,
    CONF_TRANSPORT,
    DEFAULT_CHANNEL,
    DOMAIN,
    RDUSB_SERVICE_TYPE,
    Family,
    Transport,
)
from .flow_helpers import (
    MAC_PATTERN,
    async_same_server,
    meter_macs,
    normalize_mac,
    normalize_rdusb_url,
    probe_direct,
    probe_rdusb,
    rdusb_unique_id,
)
from .options_flow import RdTechOptionsFlow
from .ownership import async_remember_server
from .protocol.rdusb import RdUsbServerInfo, is_tc_model
from .protocol.tc import TcReading
from .protocol.um import UmReading
from .reconfigure import ReconfigureMixin

_LOGGER = logging.getLogger(__name__)

# Advertised names of the TC66C's BLE module; keep in step with manifest.json.
BLE_NAME_PATTERNS = ("TC66*", "BT24-M")
# Meters rd-usb can read, for servers whose start page does not name one.
RDUSB_MODELS = ("UM24C", "UM25C", "UM34C", "TC66C")


def is_tc66c_advertisement(info: BluetoothServiceInfoBleak) -> bool:
    """Whether an advertisement looks like a TC66C."""
    return any(fnmatch(info.name, pattern) for pattern in BLE_NAME_PATTERNS)


def _list_serial_ports() -> list[SelectOptionDict]:
    """Return the serial ports present; blocking, runs in the executor."""
    return [
        SelectOptionDict(value=port.device, label=f"{port.device} - {port.description}")
        for port in sorted(list_ports.comports(), key=lambda port: port.device)
    ]


class RdTechConfigFlow(ReconfigureMixin, domain=DOMAIN):
    """Set up a meter over BLE, Bluetooth classic or a serial port."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with nothing discovered."""
        self._discovery: BluetoothServiceInfoBleak | None = None
        self._rdusb_url: URL | None = None
        self._rdusb_address: str | None = None
        self._rdusb_info: RdUsbServerInfo | None = None
        # Form placeholders, e.g. the rd-usb server named by a held_by_rdusb error.
        self._placeholders: dict[str, str] = {"holder": ""}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RdTechOptionsFlow:  # noqa: ARG004 - signature fixed by Home Assistant.
        """Return the options flow."""
        return RdTechOptionsFlow()

    async def _probe(
        self, data: dict[str, Any], errors: dict[str, str]
    ) -> UmReading | TcReading | None:
        """Release the meter from rd-usb and read it once; on failure fill ``errors``."""
        probe = await probe_direct(self.hass, data)
        if probe.reading is None:
            errors["base"] = probe.error
            self._placeholders.update(probe.placeholders)
        return probe.reading

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:  # noqa: ARG002 - menu step.
        """Choose how the meter is connected."""
        return self.async_show_menu(
            step_id="user", menu_options=["ble", "rfcomm", "serial", "rdusb"]
        )

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a TC66C found by the Bluetooth integration."""
        if not is_tc66c_advertisement(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        # Also read through rd-usb under another unique ID: no confirm form for a known meter.
        self._abort_if_meter_configured(discovery_info.address)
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
            result = await self._create_ble_entry(self._discovery, errors)
            if result is not None:
                return result
        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": self._discovery.name, **self._placeholders},
            errors=errors,
        )

    async def async_step_ble(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick a TC66C from the devices the Bluetooth integration currently sees."""
        errors: dict[str, str] = {}
        configured = self._async_current_ids(include_ignore=False) | {
            str(entry.data[CONF_ADDRESS])
            for entry in self._async_current_entries(include_ignore=False)
            if entry.data.get(CONF_ADDRESS)
        }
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
                result = await self._create_ble_entry(info, errors)
                if result is not None:
                    return result
        if not found:
            return self.async_abort(reason="no_devices_found")
        options = [
            SelectOptionDict(value=address, label=f"{info.name} ({address})")
            for address, info in found.items()
        ]
        return self.async_show_form(
            step_id="ble",
            description_placeholders=self._placeholders,
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ADDRESS): SelectSelector(
                        SelectSelectorConfig(options=options)
                    )
                }
            ),
            errors=errors,
        )

    async def _create_ble_entry(
        self, info: BluetoothServiceInfoBleak, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        self._abort_if_meter_configured(info.address)
        data: dict[str, Any] = {
            CONF_TRANSPORT: Transport.BLE,
            CONF_FAMILY: Family.TC66,
            CONF_ADDRESS: info.address,
            CONF_MODEL: "TC66C",
        }
        reading = await self._probe(data, errors)
        if reading is None:
            return None
        if isinstance(reading, TcReading):
            data[CONF_SERIAL] = str(reading.serial_number)
            self._abort_if_tc66_configured(data[CONF_SERIAL], Transport.BLE, info.address)
        return self.async_create_entry(title=f"TC66C {info.address}", data=data)

    async def async_step_rfcomm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Connect to a UM24C/UM25C/UM34C over Bluetooth classic."""
        errors: dict[str, str] = {}
        if user_input is not None:
            address = normalize_mac(str(user_input[CONF_ADDRESS]))
            if address is None:
                errors[CONF_ADDRESS] = "invalid_address"
            else:
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                self._abort_if_meter_configured(address)
                data: dict[str, Any] = {
                    CONF_TRANSPORT: Transport.RFCOMM,
                    CONF_FAMILY: Family.UM,
                    CONF_ADDRESS: address,
                    CONF_CHANNEL: int(user_input[CONF_CHANNEL]),
                }
                reading = await self._probe(data, errors)
                if isinstance(reading, UmReading):
                    data[CONF_MODEL] = reading.model.name
                    return self.async_create_entry(
                        title=f"{reading.model.name} {address}", data=data
                    )
                errors.setdefault("base", "cannot_connect")
        return self.async_show_form(
            step_id="rfcomm",
            description_placeholders=self._placeholders,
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
            # Check for an existing entry before probing: its own exclusive lock on the port
            # would make the probe fail with a misleading "cannot connect".
            self._async_abort_entries_match({CONF_PORT: data[CONF_PORT]})
            if family is Family.UM:
                # UM entries are keyed by the by-id path, known without talking to the meter.
                port = await self.hass.async_add_executor_job(get_serial_by_id, data[CONF_PORT])
                data[CONF_PORT] = port
                await self.async_set_unique_id(f"serial_{port}", raise_on_progress=False)
                self._abort_if_unique_id_configured()
                self._async_abort_entries_match({CONF_PORT: port})
            reading = await self._probe(data, errors)
            if reading is not None:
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
            data[CONF_SERIAL] = str(reading.serial_number)
            self._abort_if_tc66_configured(data[CONF_SERIAL], Transport.SERIAL, None)
        else:
            # The by-id path stays the same when the adapter is plugged into another port.
            port = await self.hass.async_add_executor_job(get_serial_by_id, port)
            data[CONF_PORT] = port
            await self.async_set_unique_id(f"serial_{port}", raise_on_progress=False)
            data[CONF_MODEL] = reading.model.name
        self._abort_if_unique_id_configured(updates={CONF_PORT: port}, reload_on_update=False)
        return self.async_create_entry(title=f"{data[CONF_MODEL]} {port}", data=data)

    async def async_step_rdusb(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Read a meter through an rd-usb server reached by URL."""
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_rdusb_url(str(user_input[CONF_RDUSB_URL]))
            if url is None or url.host is None:  # host: narrows the type for mypy
                errors[CONF_RDUSB_URL] = "invalid_url"
            else:
                await self.async_set_unique_id(
                    rdusb_unique_id(url.host, url.port, url.path), raise_on_progress=False
                )
                await self._async_abort_if_server_configured(url)
                # Probe first: a typo must not overwrite the working URL of an existing entry.
                info = await probe_rdusb(self.hass, url)
                if info is not None:
                    self._abort_if_unique_id_configured(
                        updates={CONF_RDUSB_URL: str(url)}, reload_on_update=False
                    )
                    return await self._finish_rdusb(url, info)
                errors["base"] = "cannot_connect_rdusb"
        return self.async_show_form(
            step_id="rdusb",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema({probatio.Required(CONF_RDUSB_URL): str}),
                user_input or {CONF_RDUSB_URL: "http://"},
            ),
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """Handle an rd-usb server advertising itself over mDNS."""
        properties = discovery_info.properties
        if discovery_info.type != RDUSB_SERVICE_TYPE and properties.get("service") != "rd-usb":
            return self.async_abort(reason="not_supported")
        # With ingress=1 the path is the add-on's ingress path; the token in it is the identity.
        path = _url_path(properties.get("path"))
        url = URL.build(
            scheme="http",
            host=str(discovery_info.ip_address),
            port=discovery_info.port,
            path=path,
        )
        hostname = discovery_info.hostname.rstrip(".")
        # The identity stays the host; the card shows the service instance ("rd-usb on nas").
        instance = discovery_info.name.removesuffix(f".{discovery_info.type}").strip(".")
        return await self._async_discovered_rdusb(
            url,
            rdusb_unique_id(hostname, discovery_info.port, path),
            instance or hostname,
            meter_macs(properties.get("meters")),
        )

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """Handle the rd-usb add-on announced by the Supervisor."""
        config = discovery_info.config
        try:
            host = str(config["host"])
            port = int(config["port"])
        except KeyError, TypeError, ValueError:
            return self.async_abort(reason="not_supported")
        path = _url_path(config.get("path"))
        url = URL.build(scheme="http", host=host, port=port, path=path)
        return await self._async_discovered_rdusb(
            url,
            rdusb_unique_id(host, port, path),
            discovery_info.name,
            meter_macs(config.get("meters")),
            probe=True,
        )

    async def _async_discovered_rdusb(
        self,
        url: URL,
        unique_id: str,
        name: str,
        meters: set[str],
        *,
        probe: bool = False,
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(unique_id)
        # Discovery may only move an entry it created itself, and only its host and port:
        # a URL the user typed, or one from another source, is left alone.
        updates: dict[str, Any] | None = None
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
        if existing is not None and existing.source == self.source and url.host is not None:
            current = URL(str(existing.data[CONF_RDUSB_URL]))
            updates = {CONF_RDUSB_URL: str(current.with_host(url.host).with_port(url.port))}
        # Known even if no entry is made, so direct entries can ask it to release a meter.
        await async_remember_server(self.hass, str(url))
        self._abort_if_unique_id_configured(updates=updates, reload_on_update=False)
        await self._async_abort_if_server_configured(url)
        # Nothing to add when every meter the server announces is already set up.
        if meters and meters <= self._configured_macs():
            return self.async_abort(reason="already_configured")
        # The add-on's announced URL must work from Home Assistant itself: an ingress path
        # answered 403 live, because ingress only admits the Supervisor's proxy.
        if probe and await probe_rdusb(self.hass, url) is None:
            return self.async_abort(reason="cannot_connect_rdusb")
        self._rdusb_url = url
        self.context["title_placeholders"] = {"name": name}
        return await self.async_step_rdusb_confirm()

    async def async_step_rdusb_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a discovered rd-usb server and check that it answers."""
        url = self._rdusb_url
        if url is None:
            return self.async_abort(reason="no_devices_found")
        errors: dict[str, str] = {}
        if user_input is not None:
            info = await probe_rdusb(self.hass, url)
            if info is not None:
                return await self._finish_rdusb(url, info)
            errors["base"] = "cannot_connect_rdusb"
        return self.async_show_form(
            step_id="rdusb_confirm",
            description_placeholders={"url": str(url)},
            errors=errors,
        )

    async def _finish_rdusb(self, url: URL, info: RdUsbServerInfo) -> ConfigFlowResult:
        self._rdusb_address = info.meter_address
        if self._rdusb_address is not None:
            # One entry per meter: switch an existing entry to rd-usb in its options instead.
            self._abort_if_meter_configured(self._rdusb_address)
        if info.model:
            return self._create_rdusb_entry(url, info.model)
        # The start page names no meter type, so the user says which meter rd-usb reads.
        self._rdusb_url = url
        self._rdusb_info = info
        return await self.async_step_rdusb_model()

    async def async_step_rdusb_model(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask which meter an rd-usb server reads when its page does not say."""
        if self._rdusb_url is None:
            return self.async_abort(reason="no_devices_found")
        if user_input is not None:
            model = str(user_input[CONF_MODEL])
            if self._rdusb_info is not None:
                # The address rd-usb uses depends on the meter type the user just named.
                self._rdusb_address = self._rdusb_info.address_for(model)
                if self._rdusb_address is not None:
                    self._abort_if_meter_configured(self._rdusb_address)
            return self._create_rdusb_entry(self._rdusb_url, model)
        return self.async_show_form(
            step_id="rdusb_model",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_MODEL): SelectSelector(
                        SelectSelectorConfig(options=list(RDUSB_MODELS))
                    )
                }
            ),
        )

    def _create_rdusb_entry(self, url: URL, model: str) -> ConfigFlowResult:
        return self.async_create_entry(
            title=f"{model} via rd-usb ({url.host})",
            data={
                CONF_TRANSPORT: Transport.RDUSB,
                CONF_FAMILY: Family.TC66 if is_tc_model(model) else Family.UM,
                CONF_MODEL: model,
                CONF_RDUSB_URL: str(url),
                **({CONF_ADDRESS: self._rdusb_address} if self._rdusb_address else {}),
            },
        )

    async def _async_abort_if_server_configured(self, url: URL) -> None:
        """Abort when an entry already reads through this server, under any of its names."""
        for entry in self._async_current_entries(include_ignore=False):
            other = entry.data.get(CONF_RDUSB_URL)
            if other and await async_same_server(self.hass, str(other), str(url)):
                reason = "already_configured"
                raise AbortFlow(reason)

    def _configured_macs(self) -> set[str]:
        """Return the MACs of every meter an entry reads, by any transport."""
        return {
            str(value).upper()
            for entry in self._async_current_entries(include_ignore=False)
            for value in (entry.unique_id, entry.data.get(CONF_ADDRESS))
            if value and MAC_PATTERN.match(str(value).upper())
        }

    def _abort_if_tc66_configured(
        self, serial: str, transport: Transport, address: str | None
    ) -> None:
        """Abort when a TC66 with this serial number is already set up over another transport.

        The serial number is the meter's identity across BLE and USB (entries created before
        it was stored learn it at their next setup). The BLE address is recorded on the existing
        entry, so the next Bluetooth discovery of the meter aborts without asking.
        """
        for entry in self._async_current_entries(include_ignore=False):
            if serial != entry.data.get(CONF_SERIAL) and entry.unique_id != f"tc66_{serial}":
                continue
            if entry.data.get(CONF_TRANSPORT) == transport:
                continue  # Same transport: the unique-ID checks handle it.
            if address and not entry.data.get(CONF_ADDRESS):
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_ADDRESS: address}
                )
            reason = "already_configured_other_transport"
            raise AbortFlow(reason, description_placeholders={"title": entry.title})

    def _abort_if_meter_configured(self, address: str) -> None:
        """Abort when any entry, direct or via rd-usb, already reads the meter at ``address``."""
        for entry in self._async_current_entries(include_ignore=False):
            if address in {entry.unique_id, entry.data.get(CONF_ADDRESS)}:
                reason = "already_configured"
                raise AbortFlow(reason)


def _url_path(path: object) -> str:
    """Normalise an advertised URL prefix to ``/prefix/``."""
    text = str(path or "").strip("/")
    return f"/{text}/" if text else "/"
