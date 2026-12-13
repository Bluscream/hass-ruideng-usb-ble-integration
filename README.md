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
  the PIN is usually `1234` (a UM34C tested here connected without pairing). The RFCOMM channel
  is 1. The meters publish **no SDP records** (`sdptool browse` returns nothing), so the
  integration never looks the channel up; it connects to the channel stored in the entry. After a
  failed connect it waits 5 s, doubling up to 60 s, before paging the meter again, so a switched-off
  meter does not keep the adapter busy. On hosts with several adapters, the options can pin the
  local adapter by its MAC.
- **Serial** accepts any pyserial port or URL: `/dev/serial/by-id/…`, `/dev/rfcomm0`,
  `socket://host:port` (ser2net) or `rfc2217://`. UM meters run at 9600 baud and the TC66 at
  115200. The TC66's USB VID:PID is not documented anywhere, so there is no USB auto-discovery;
  pick the port in the config flow instead. UM entries are keyed by the port's
  `/dev/serial/by-id/…` path when one exists, so they survive renumbering. The port list cannot tell
  which ports other integrations already hold; ports are opened exclusively, so picking a busy one
  fails with *cannot connect*.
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
| sensor | Voltage, Current, Power, Load resistance, Temperature, Temperature (°F, disabled by default), D+ voltage, D− voltage, Charging mode (QC2/QC3/Apple/DCP/Samsung), Group 0–9 charge (mAh), Group 0–9 energy (mWh) (groups 1–9 disabled by default), Selected group charge/energy, Recorded charge/energy, Recording time, Screen (diagnostic); UM24C also: Selected data group |
| binary_sensor | Recording |
| button | Next screen, Rotate screen, Clear data group; UM25C/UM34C: Previous screen; UM24C: Next data group (`0xF3` means that on the UM24C) |
| number | Screen brightness (0–5), Screen timeout (0–9 min), Recording threshold (0.00–0.30 A) |
| select | Data group (UM25C/UM34C only; the UM24C cannot select a group directly) |

The UM25C reports mV and 0.1 mA; the UM24C and UM34C report 10 mV and mA. The integration scales
each model and sets the display precision to match.

### TC66 / TC66C (direct)

| Platform | Entities |
| :--- | :--- |
| sensor | Voltage, Current, Power, Load resistance, Temperature, D+ voltage, D− voltage, Group 0/1 charge, Group 0/1 energy (group 1 disabled by default) |
| button | Next screen, Previous screen, Rotate screen |
| device info | Firmware version and serial number from the meter |

Group and recorded charge and energy sensors use `state_class: total_increasing`, so clearing a
group counts as a meter reset. *Selected group* charge/energy has no state class: switching groups
makes it jump both ways. Charging mode is unknown (no state) for mode IDs the integration does
not recognise. Energy has `device_class: energy` in mWh. Charge has no device class because HA does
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
configured for; pick the meter type and its address in rd-usb's own setup. rd-usb versions such
as `UM34C`, `UM34C-Serial` and `UM34C Serial` all map to the UM34C. If rd-usb's start page marks
no meter type (seen live when its config holds the label `UM34C Serial` rather than the option
value), setup asks which meter it is, and the switch refuses to start a session rather than guess
the type rd-usb should open.

### Switching an entry between direct and rd-usb

Options → *Read through an rd-usb server instead* switches a directly connected entry to rd-usb.
*Switch back to the direct connection* returns it to the settings it had before. The entry, its
device, its entity IDs and their history all stay the same. Entities rd-usb cannot feed become
unavailable until the entry switches back. An entry created from an rd-usb server has no direct
settings to switch back to.

### One connection per meter

UM meters accept exactly one RFCOMM link and the TC66C one BLE link, so the integration makes
sure each meter has exactly one active path:

- **One entry per meter.** Adding a meter that another entry already reads, directly or through
  rd-usb, aborts with *already configured* (matched by MAC; rd-usb entries store the MAC their
  server shows). Use the transport switch in the entry's options instead.
- **rd-usb is released before a direct connect** (option *Release rd-usb sessions before
  connecting directly*, on by default, Bluetooth entries). On setup, reload and a switch back to
  direct, the integration asks every rd-usb server it knows (entries, also from before a switch,
  and servers found by mDNS or the Supervisor, remembered across restarts) whether it holds the
  meter. All servers are asked at once, for at most 5 s; a discovered server without an entry
  that does not answer is forgotten until discovery finds it again. A holder gets `close` and
  must report *Disconnected* within 15 s. If it does not, the integration does not fight: the
  entry stays unavailable and a repair issue names the holder.
  - After setup, failed polls (at most once a minute) only *look* for a holder: if rd-usb holds
    the meter, for example because you started it there on purpose, a repair issue says so and
    the session is left alone. Reload the entry to take the meter back.
  - The repair issue is removed once the meter is free, when the entry switches to rd-usb, when
    the release option is turned off, and when the entry is deleted.
  - rd-usb's start page shows the configured RFCOMM and BLE addresses, even for the `-Serial`
    variants. It does not show which MAC a `/dev/rfcommN` port is bound to, so a `-Serial` session
    is matched by the RFCOMM address rd-usb has configured. Serial-port entries have no MAC and
    are not matched.
- **Switching to rd-usb** reloads the entry, which disconnects the direct link before the rd-usb
  client connects. The *Connected via rd-usb* switch only exists in rd-usb mode, so it never
  competes with a direct link of the same entry. The switch sends rd-usb's `open` with the meter
  type, session name and rate currently on rd-usb's page, and **rd-usb stores what it receives**.
  A rate below 2 s is raised to 2 s, so turning the switch on changes rd-usb's saved rate from
  1 s to 2 s (at 1 s, rd-usb timed out continuously on a weak, -80 dBm RFCOMM link); slower rates
  are sent unchanged. When rd-usb's page marks no meter type, the entry's model is sent, unless
  rd-usb has a serial port set (a `-Serial` variant): then the switch refuses and asks you to
  select the model in rd-usb, because sending the plain model would move rd-usb to Bluetooth.
  The transport switch also checks that the server's configured MAC matches the entry and that
  no other entry already reads through that server.
- **Busy detection.** A direct RFCOMM connect refused with `EBUSY`, `ECONNREFUSED` or host-down
  within 10 minutes of a working connection logs one warning that another client probably holds
  the meter. Retries keep the normal backoff.

## rd-usb discovery contract

rd-usb itself advertises nothing. Discovery works when the rd-usb host or the add-on announces it
in one of these ways:

**mDNS:** service type `_rd-usb._tcp.local.`, on rd-usb's HTTP port, with these TXT records:

| Key | Value |
| :--- | :--- |
| `version` | rd-usb version, informational |
| `path` | the `--prefix` rd-usb runs with, e.g. `/` or `/rd-usb` (default `/`) |
| `ingress` | `1` if `path` is the add-on's ingress path, `/api/hassio_ingress/<token>/`, served on the advertised address and port. The token then identifies the server. `0` or absent otherwise. |

A generic `_http._tcp.local.` service is accepted too if it carries the TXT record
`service=rd-usb`. Other web servers are ignored. The discovered entry's unique ID is
`rdusb_<hostname>:<port>` plus `/<path>` when the path is not `/`, for example
`rdusb_nas.local:5010` or `rdusb_nas.local:5010/rd-usb`. Behind ingress it is
`rdusb_ingress_<token>`, whichever way the server was found. A later announcement with a new
address updates only the host and port, and only of entries that discovery created; a URL typed in
by hand is never rewritten.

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
"path": "/"}` (`path` is optional; an ingress path is allowed). The unique ID follows the same
rules as mDNS: `rdusb_<host>:<port>[/<path>]`, or `rdusb_ingress_<token>` for an ingress path.

Discovery finds rd-usb **servers**. Each server measures one meter at a time, the one set up in
its UI, so one entry is created per server. TC66C BLE discovery is separate and unchanged.

## Installation

Through Marketplace (HACS) as a custom repository, or by copying
`custom_components/ruideng_usb_meter` into `/config/custom_components/`. Add the integration under
*Settings → Devices & services*. Options: poll interval (1–3600 s, default 5 s) and the transport
switch. For Bluetooth classic entries also the local adapter MAC.

## Known limitations

- Verified with real UM34C frames (fixtures in `tests/fixtures/`) and a live rd-usb session; the
  integration itself has not yet run against real hardware inside Home Assistant.
- TC66 load resistance is divided by 10, following rd-usb. The sigrok wiki says 100.
- UM34C frames are checked with their XOR checksum (byte 129 over 32 fixed byte positions),
  confirmed on three frames from a real UM34C. UM24C and UM25C frames are checked against the
  `0xFFF1` trailer.
- The TC66 reports temperature in the unit set on the meter; if it is set to °F the Temperature
  sensor shows that number as °C.
- Bluetooth classic depends on the host's BlueZ pairing state. There is no in-app pairing.
- rd-usb mode: values arrive at rd-usb's own rate. Entities go unavailable when rd-usb disconnects
  from the meter or sends nothing for max(30 s, 5 × poll interval). Ingress-only servers are
  accepted and identified by their token, but this path is untested: Home Assistant's ingress
  proxy normally requires an authenticated session, so an unauthenticated request to the ingress
  path may be refused. Expose rd-usb's own port when you can.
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
