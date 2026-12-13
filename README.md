# RuiDeng USB Meter for Home Assistant

A Home Assistant integration (`ruideng_usb_meter`) for RuiDeng / RDTech USB power meters. It
talks to the meters **directly** over Bluetooth Low Energy, Bluetooth classic or a serial port. As
a fallback it can also read them **through an [rd-usb](https://github.com/kolinger/rd-usb)
server**. Each meter becomes one device with every value its protocol reports.

> Status: **untested on real hardware.** The protocol code is checked against synthesized frames
> built from the documented layouts, and the rd-usb client against a live rd-usb with no meter
> attached. See [Verification](#verification).

## Supported hardware and connections

| Meter | BLE (HA Bluetooth, ESPHome proxies) | Bluetooth classic (RFCOMM) | Serial port | via rd-usb |
| :--- | :---: | :---: | :---: | :---: |
| UM24C | – | yes | yes (SPP `/dev/rfcommN`, TTL) | yes |
| UM25C | – | yes | yes | yes |
| UM34C | – | yes | yes | yes |
| TC66C | yes, auto-discovered | – | yes (USB) | yes |
| TC66 (no BLE) | – | – | yes (USB, same protocol, untested) | yes (as "TC66C USB") |
| UM24 / UM25 / UM34 (no "C") | – | – | only with a soldered TTL adapter on the UM25/UM34 pads; the UM24 firmware does not talk | – |

- **Bluetooth classic** needs a BR/EDR adapter on the Home Assistant host and the kernel's
  `AF_BLUETOOTH` RFCOMM sockets. ESPHome Bluetooth proxies relay only BLE, so they cannot reach UM
  meters. On Home Assistant OS the core container runs with host networking, so RFCOMM sockets are
  available (checked on a Raspberry Pi 5 HAOS install). Pair the meter first if BlueZ asks for it;
  the PIN is usually `1234`. The RFCOMM channel is 1.
- **Serial** accepts any pyserial port or URL: `/dev/serial/by-id/…`, `/dev/rfcomm0`,
  `socket://host:port` (ser2net) or `rfc2217://`. UM meters run at 9600 baud and the TC66 at
  115200. The TC66's USB VID:PID is not documented anywhere, so there is no USB auto-discovery;
  pick the port in the config flow instead.
- **BLE** discovery matches the advertised names `TC66*` and `BT24-M`. A TC66C is probed with a real
  read before the entry is created, so an unrelated `BT24-M` module is rejected there. Both
  characteristic layouts are handled (`ffe9`/`ffe4`, and `ffe2`/`ffe1` on firmware 1.15). The
  connection stays open between polls.

## Entities

Entity names follow Home Assistant's translation keys. English and German translations are
included.

### UM24C / UM25C / UM34C (direct)

| Platform | Entities |
| :--- | :--- |
| sensor | Voltage, Current, Power, Load resistance, Temperature, Temperature (°F, disabled by default), D+ voltage, D− voltage, Charging mode (QC2/QC3/Apple/DCP/Samsung), Group 0–9 charge (mAh), Group 0–9 energy (mWh), Selected group charge/energy, Recorded charge/energy, Recording time, Screen (diagnostic); UM24C also: Selected data group |
| binary_sensor | Recording |
| button | Next screen, Rotate screen, Clear data group; UM25C/UM34C: Previous screen; UM24C: Next data group (`0xF3` means that on the UM24C) |
| number | Screen brightness (0–5), Screen timeout (0–9 min), Recording threshold (0.00–0.30 A) |
| select | Data group (UM25C/UM34C only; the UM24C cannot select a group directly) |

The UM25C reports mV and 0.1 mA; the UM24C and UM34C report 10 mV and mA. The integration scales
each model and sets the display precision to match.

### TC66 / TC66C (direct)

| Platform | Entities |
| :--- | :--- |
| sensor | Voltage, Current, Power, Load resistance, Temperature, D+ voltage, D− voltage, Group 0/1 charge, Group 0/1 energy |
| button | Next screen, Previous screen, Rotate screen |
| device info | Firmware version and serial number from the meter |

Charge and energy sensors use `state_class: total_increasing`, so clearing a group counts as a
meter reset. Energy has `device_class: energy` in mWh. Charge has no device class because HA does
not define one.

### Via rd-usb

rd-usb relays only part of the meter data. The integration creates:

| Platform | Entities |
| :--- | :--- |
| sensor | Voltage, Current, Power, Load resistance, Temperature, D+ voltage, D− voltage; UM: Recorded charge/energy, Charging mode; TC66: Group 0 charge/energy |
| switch | Connected via rd-usb: starts and stops rd-usb's measurement (rd-usb's Connect/Disconnect button) |

**Not available through rd-usb:** groups 1–9 (UM) and group 1 (TC66), the °F temperature,
selected group, recording time and flag, screen index, firmware and serial number, and every
button, number and select. rd-usb has no command channel to the meter. The sensors are keyed
exactly like their direct-mode counterparts. The integration follows the meter rd-usb is
configured for; pick the meter type and its address in rd-usb's own setup.

### Switching an entry between direct and rd-usb

Options → *Read through an rd-usb server instead* switches a directly connected entry to rd-usb.
*Switch back to the direct connection* returns it to the settings it had before. The entry, its
device, its entity IDs and their history all stay the same. Entities rd-usb cannot feed become
unavailable until the entry switches back. An entry created from an rd-usb server has no direct
settings to switch back to.

## rd-usb discovery contract

rd-usb itself advertises nothing. Discovery works when the rd-usb host or the add-on announces it
in one of these ways:

**mDNS:** service type `_rd-usb._tcp.local.`, on rd-usb's HTTP port, with these TXT records:

| Key | Value |
| :--- | :--- |
| `version` | rd-usb version, informational |
| `path` | the `--prefix` rd-usb runs with, e.g. `/` or `/rd-usb` (default `/`) |
| `ingress` | `1` if the server is reachable only through Home Assistant ingress. Such servers are skipped, because the integration needs a plain HTTP port. `0` or absent otherwise. |

A generic `_http._tcp.local.` service is accepted too if it carries the TXT record
`service=rd-usb`. Other web servers are ignored. The discovered entry's unique ID is
`rdusb_<hostname without .local>.local:<port>`, for example `rdusb_nas.local:5010`. A later
announcement with a new address updates the stored URL.

Example with Avahi (`/etc/avahi/services/rd-usb.service`):

```xml
<service-group>
  <name>rd-usb</name>
  <service>
    <type>_rd-usb._tcp</type>
    <port>5010</port>
    <txt-record>version=2.0</txt-record>
    <txt-record>path=/</txt-record>
    <txt-record>ingress=0</txt-record>
  </service>
</service-group>
```

**Supervisor discovery (add-on):** the sibling add-on
[`hass-ruideng-usb-ble-addon`](../hass-ruideng-usb-ble-addon) declares
`discovery: [ruideng_usb_meter]` and posts `{"host": "<add-on hostname>", "port": <port>,
"path": "/"}` (`path` is optional). The entry's unique ID is `rdusb_<host>:<port>`.

Discovery finds rd-usb **servers**. Each server measures one meter at a time, the one set up in
its UI, so one entry is created per server. TC66C BLE discovery is separate and unchanged.

## Installation

Through Marketplace (HACS) as a custom repository, or by copying
`custom_components/ruideng_usb_meter` into `/config/custom_components/`. Add the integration under
*Settings → Devices & services*. Options: poll interval (1–3600 s, default 5 s) and the transport
switch.

## Known limitations

- Not yet tested with a real meter.
- TC66 load resistance is divided by 10, following rd-usb. The sigrok wiki says 100.
- The UM34C frame checksum is not verified (its algorithm is not reliably documented). UM24C and
  UM25C frames are checked against the `0xFFF1` trailer.
- Bluetooth classic depends on the host's BlueZ pairing state. There is no in-app pairing.
- rd-usb mode: values arrive at rd-usb's own rate. Entities go unavailable when rd-usb disconnects
  from the meter or sends nothing for max(30 s, 5 × poll interval). Servers behind HA ingress are
  not supported.
- Only one client should talk to a meter at a time. Do not run rd-usb (or the vendor app) and a
  direct connection to the same meter together.

## Development

```bash
# Linux (or the container below): format, lint, strict typing, tests
docker run --rm -v "$PWD:/src" -v ruideng-venv:/venv python:3.14 bash /src/scripts/gate.sh
```

The gate runs `ruff format --check`, `ruff check` (all rules), `mypy --strict` and `pytest`
against HA 2026.10.4, the newest release the test harness supports. Home Assistant does not run on
Windows, so the tests need Linux. `custom_components/ruideng_usb_meter/protocol/` has no Home
Assistant imports and could become its own library.

## Credits and license

The protocol knowledge comes from [rd-usb](https://github.com/kolinger/rd-usb) by kolinger
(GPL-3.0): frame layouts, the TC66C AES key and BLE characteristics, and rd-usb's own Socket.IO
interface. Further sources are the [sigrok](https://sigrok.org/wiki/RDTech_UM_series) `rdtech-um`
and `rdtech-tc` drivers and wiki, [sebastianha/um34c](https://github.com/sebastianha/um34c),
[thijsputman/tc66c-mqtt](https://github.com/thijsputman/tc66c-mqtt) and
[jurgen2005/TC66C-Home-Assistant-integratie](https://github.com/jurgen2005/TC66C-Home-Assistant-integratie)
(the BLE advertisement names). Because it ports rd-usb's protocol code, this integration is
licensed under the **GNU GPL v3.0** (see `LICENSE`).
