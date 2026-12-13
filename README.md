<p align="center">
  <img src="assets/brand/banner.png" alt="RuiDeng USB Meter for Home Assistant" width="100%">
</p>

<p align="center">
  <a href="https://hacs.xyz/docs/faq/custom_repositories/"><img alt="HACS Custom" src="https://img.shields.io/badge/HACS-Custom-41BDF5?logo=homeassistantcommunitystore&logoColor=white"></a>
  <a href="https://github.com/Bluscream/hass-ruideng-usb-ble-integration/releases"><img alt="GitHub release" src="https://img.shields.io/github/v/release/Bluscream/hass-ruideng-usb-ble-integration?sort=semver"></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/github/license/Bluscream/hass-ruideng-usb-ble-integration"></a>
  <img alt="Home Assistant 2026.10+" src="https://img.shields.io/badge/Home%20Assistant-2026.10%2B-18BCF2?logo=homeassistant&logoColor=white">
  <a href="https://github.com/Bluscream/hass-ruideng-usb-ble-integration/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/Bluscream/hass-ruideng-usb-ble-integration"></a>
</p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/hacs_repository/?owner=Bluscream&repository=hass-ruideng-usb-ble-integration&category=integration"><img alt="Open your Home Assistant instance and open a repository inside the Home Assistant Community Store." src="https://my.home-assistant.io/badges/hacs_repository.svg"></a>
</p>

A Home Assistant integration (`ruideng_usb_meter`) for RuiDeng / RDTech USB power meters. It talks
to the meters **directly** over Bluetooth Low Energy, Bluetooth classic or a serial port, or reads
them **through an [rd-usb](https://github.com/kolinger/rd-usb) server**. Each meter becomes one
device with every value its protocol reports.

> [!TIP]
> **Companion add-on / Unraid template:**
> [RD-USB for Home Assistant & Unraid](https://github.com/Bluscream/hass-ruideng-usb-ble-addon)
> runs rd-usb as a Home Assistant add-on (UM meters work through its built-in RFCOMM bridge),
> as an Unraid template or with Docker Compose, and announces itself to this integration.
>
> [![Add add-on repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FBluscream%2Fhass-ruideng-usb-ble-addon)

## Features

- Direct connections: TC66C over BLE (also through ESPHome Bluetooth proxies), UM24C/UM25C/UM34C
  over Bluetooth classic (RFCOMM), and any meter over a serial port, `ser2net` or `rfc2217`.
- rd-usb as an alternative path, with live push updates over Socket.IO and a switch that starts
  and stops rd-usb's measurement.
- Auto-discovery: TC66C BLE advertisements, rd-usb servers over mDNS, and the rd-usb add-on over
  Supervisor discovery.
- Buttons, numbers and selects for the meter's screen, brightness, timeout, data groups and
  recording threshold (direct connections).
- One active path per meter: rd-usb sessions are released before a direct connection, and
  repair issues name whoever holds the meter when that fails.
- Switch an entry between direct and rd-usb in its options; entity IDs and history stay.
- English and German translations.

## Supported meters

| Meter | BLE (HA Bluetooth, ESPHome proxies) | Bluetooth classic (RFCOMM) | Serial port | via rd-usb |
| :--- | :---: | :---: | :---: | :---: |
| UM24C | – | yes | yes (SPP `/dev/rfcommN`, TTL) | yes |
| UM25C | – | yes | yes | yes |
| UM34C | – | yes | yes | yes |
| TC66C | yes, auto-discovered | – | yes (USB) | yes |
| TC66 (no BLE) | – | – | yes (USB, same protocol, untested) | yes (as "TC66C USB") |
| UM24 / UM25 / UM34 (no "C") | – | – | only with a soldered TTL adapter on the UM25/UM34 pads; the UM24 firmware does not talk | – |

## Installation

**HACS (recommended):** use the button above, or in HACS open *⋮ → Custom repositories*, add
`https://github.com/Bluscream/hass-ruideng-usb-ble-integration` as type *Integration*, install
*RuiDeng USB Meter* and restart Home Assistant.

**Manual:** copy `custom_components/ruideng_usb_meter` into `/config/custom_components/` and
restart Home Assistant.

Then add the integration under *Settings → Devices & services*, or accept a discovered meter or
rd-usb server there. Requires Home Assistant 2026.10 or newer.

## Configuration

Options for every entry: poll interval (1–3600 s, default 5 s) and the transport switch (see
[Switching](#switching-an-entry-between-direct-and-rd-usb)).

### TC66C over Bluetooth Low Energy

Discovered automatically by the advertised names `TC66*` and `BT24-M`, or pick it under *TC66C
over Bluetooth Low Energy*. The meter is probed with a real read before the entry is created, so
an unrelated `BT24-M` module is rejected. Both characteristic layouts are handled (`ffe9`/`ffe4`,
and `ffe2`/`ffe1` on firmware 1.15). The connection stays open between polls.

### UM series over Bluetooth classic (RFCOMM)

Enter the meter's MAC address; the RFCOMM channel is 1.

- Needs a BR/EDR adapter on the Home Assistant host and the kernel's `AF_BLUETOOTH` RFCOMM
  sockets. ESPHome Bluetooth proxies relay only BLE, so they cannot reach UM meters. On Home
  Assistant OS the core container runs with host networking, so RFCOMM sockets are available
  (checked on a Raspberry Pi 5 HAOS install).
- Pair the meter first if BlueZ asks for it; the PIN is usually `1234` (a UM34C tested here
  connected without pairing).
- The meters publish **no SDP records**, so the channel is never looked up; the stored channel is
  used as entered.
- After a failed connect the integration waits 5 s, doubling up to 60 s, before paging the meter
  again, so a switched-off meter does not keep the adapter busy.
- On hosts with several adapters, the options can pin the local adapter by its MAC.

### Serial port

Accepts any pyserial port or URL: `/dev/serial/by-id/…`, `/dev/rfcomm0`, `socket://host:port`
(ser2net) or `rfc2217://`. UM meters run at 9600 baud and the TC66 at 115200. The TC66's USB
VID:PID is not documented anywhere, so there is no USB auto-discovery; pick the port in the
config flow. UM entries are keyed by the port's `/dev/serial/by-id/…` path when one exists, so
they survive renumbering. Ports are opened exclusively, so picking one another integration holds
fails with *cannot connect*.

### Through rd-usb

Enter rd-usb's URL (for example `http://192.168.1.10:5000/`, or behind a reverse proxy
`http://host/rd-usb/`), or accept a discovered server. The integration follows the meter rd-usb is
configured for; pick the meter type and its address in rd-usb's own setup. rd-usb versions such as
`UM34C`, `UM34C-Serial` and `UM34C Serial` all map to the UM34C. If rd-usb's start page marks no
meter type, setup asks which meter it is.

The *Connected via rd-usb* switch sends rd-usb's `open` with the meter type, session name and rate
currently on rd-usb's page, and **rd-usb stores what it receives**. A rate below 2 s is raised to
2 s (at 1 s, rd-usb timed out continuously on a weak RFCOMM link). When rd-usb's page marks no
meter type, the entry's model is sent, as its `-Serial` variant when rd-usb has a serial port set
(so rd-usb stays on that port); if rd-usb offers no such option, the switch refuses. Turning the switch off closes rd-usb's session; if something outside
Home Assistant reopens it within 3 s, the service call fails and a repair issue names the server.

## Entities

Values that change with every poll (live measurements and counters) are **disabled by default**,
so a new meter does not flood the recorder. Enable the ones you want per entity (*Settings →
Entities*, or the device page → *entities not shown*). Controls and values that rarely change are
enabled. Existing installs keep each entity's current state: Home Assistant only applies these
defaults when an entity is first registered.

| Platform | Entity | Meters / path | Default |
| :--- | :--- | :--- | :---: |
| sensor | Voltage, Current, Power, Load resistance, Temperature | all | disabled |
| sensor | Data plus voltage, Data minus voltage | all | disabled |
| sensor | Temperature (°F) | UM direct | disabled |
| sensor | Group 0–9 charge (mAh) / energy (mWh) | UM direct | disabled |
| sensor | Group 0–1 charge / energy | TC66 direct (group 0 also via rd-usb) | disabled |
| sensor | Selected group charge / energy | UM direct | disabled |
| sensor | Recorded charge / energy | UM (direct and rd-usb) | disabled |
| sensor | Recording time | UM direct | disabled |
| sensor | Charging mode (QC2/QC3/Apple/DCP/Samsung) | UM (direct and rd-usb) | enabled |
| sensor | Screen (diagnostic) | UM direct | enabled |
| sensor | Selected data group | UM24C direct | enabled |
| binary_sensor | Recording | UM direct | enabled |
| button | Next screen, Rotate screen | all direct | enabled |
| button | Previous screen | UM25C/UM34C, TC66 direct | enabled |
| button | Clear data group | UM direct | enabled |
| button | Next data group | UM24C direct | enabled |
| number | Screen brightness (0–5), Screen timeout (0–9 min), Recording threshold (0.00–0.30 A) | UM direct | enabled |
| select | Data group | UM25C/UM34C direct | enabled |
| switch | Connected via rd-usb (starts and stops rd-usb's measurement) | rd-usb | enabled |

TC66 direct entries also report firmware version and serial number in the device info.

The UM25C reports mV and 0.1 mA; the UM24C and UM34C report 10 mV and mA. The integration scales
each model and sets the display precision to match. Group and recorded charge and energy sensors
use `state_class: total_increasing`, so clearing a group counts as a meter reset. *Selected
group* charge/energy has no state class. Energy has `device_class: energy` in mWh; charge has no
device class because HA does not define one.
**Not available through rd-usb:** groups 1–9 (UM) and group 1 (TC66), the °F temperature,
selected group, recording time and flag, screen index, firmware and serial number, and every
button, number and select. rd-usb has no command channel to the meter. The sensors are keyed
exactly like their direct-mode counterparts.

## Switching an entry between direct and rd-usb

- *Read through an rd-usb server instead* switches a directly connected entry to rd-usb, after
  checking that the server is configured for the same meter and no other entry uses it. It then
  hands the meter over: the direct link is closed, rd-usb is told to `open` the meter (its marked
  type, or the entry's model; the `-Serial` variant when rd-usb has a serial port set) and must
  report *Connected* within 30 s. If it does not, the step fails with the reason and the entry
  stays direct.
- *Connect directly instead* on an entry that was direct before returns it to the settings it
  had then. It first
  closes rd-usb's session, including on the entry's own server when its page shows no MAC (the
  add-on's serial bridge), and reads the meter once directly. If that fails, the step shows why
  and rd-usb is asked to reopen the meter.
- *Connect directly instead* on an entry created from an rd-usb server asks for the direct
  connection (Bluetooth classic, BLE or serial; the MAC is prefilled from rd-usb), frees the meter
  from rd-usb, checks that it answers and then switches.

*Reconfigure* (entry menu) changes the details of the current connection instead: the rd-usb
URL, the Bluetooth address and RFCOMM channel, or the serial port. The meter is checked first
(a TC66 must report the same serial number) and nothing is saved if it does not answer.

A TC66 is recognised by its serial number across BLE and USB: adding it over the other
connection aborts and points to the existing entry. The same rd-usb server reached as `nas`,
`nas.local` or by IP is recognised as one server.

The entry, its device, its entity IDs and their history all stay the same. Entities rd-usb cannot
feed become unavailable while the entry reads through rd-usb.

## One connection per meter

UM meters accept exactly one RFCOMM link and the TC66C one BLE link, so the integration keeps one
active path per meter:

- **One entry per meter.** Adding a meter that another entry already reads, directly or through
  rd-usb, aborts with *already configured* (matched by MAC). Discovered rd-usb servers whose
  announced meters are all configured are not offered.
- **rd-usb is released before a direct connect.** On setup, reload, a switch to direct, and before
  every direct probe in the config flow, the integration asks every rd-usb server it knows
  (entries, and servers found by mDNS or the Supervisor, remembered across restarts) whether it
  holds the meter, all at once for at most 5 s. A holder gets `close` and must report
  *Disconnected* within 15 s. If it does not, the integration does not fight: setup shows *held by
  rd-usb at …*, or the entry stays unavailable with a repair issue naming the holder. Bluetooth
  entries can turn this off (*Release rd-usb sessions before connecting directly*).
- **After setup**, failed polls (at most once a minute) only *look* for a holder: if rd-usb holds
  the meter, for example because you started it there on purpose, a repair issue says so and the
  session is left alone. Reload the entry to take the meter back.
- rd-usb's start page shows the configured RFCOMM and BLE addresses, so `-Serial` sessions are
  matched by the RFCOMM address rd-usb has configured. Serial-port entries have no MAC and are not
  matched.
- **Busy detection.** A direct RFCOMM connect refused with `EBUSY`, `ECONNREFUSED` or host-down
  within 10 minutes of a working connection logs one warning that another client probably holds
  the meter.

## rd-usb discovery contract

rd-usb itself advertises nothing. Discovery works when the rd-usb host or the add-on announces it.

**mDNS:** service type `_rd-usb._tcp.local.` on rd-usb's HTTP port. The discovery card shows the
service instance name (for example *rd-usb on nas*). TXT records:

| Key | Value |
| :--- | :--- |
| `version` | rd-usb version, informational |
| `path` | the `--prefix` rd-usb runs with, e.g. `/` or `/rd-usb` (default `/`) |
| `ingress` | `1` if `path` is the add-on's ingress path, `/api/hassio_ingress/<token>/`. The token then identifies the server. `0` or absent otherwise. |
| `meters` | optional, comma-separated MACs of the meters the server reads (other text around each MAC is ignored). When all are configured already, the server is not offered. |

A generic `_http._tcp.local.` service is accepted too if it carries `service=rd-usb`. The unique ID
is `rdusb_<hostname>:<port>` plus `/<path>` when the path is not `/`, or `rdusb_ingress_<token>`
behind ingress. A later announcement with a new address updates only the host and port, and only
of entries that discovery created.

Example with Avahi (`/etc/avahi/services/rd-usb.service`):

```xml
<service-group>
  <name replace-wildcards="yes">rd-usb on %h</name>
  <service>
    <type>_rd-usb._tcp</type>
    <port>5010</port>
    <txt-record>version=2.0</txt-record>
    <txt-record>path=/</txt-record>
    <txt-record>ingress=0</txt-record>
  </service>
</service-group>
```

**Supervisor discovery (add-on):** the add-on declares `discovery: [ruideng_usb_meter]` and posts
`{"host": "<host>", "port": <port>, "path": "/", "meters": ["<MAC>", …]}` (the companion add-on
announces `127.0.0.1:45010`, since it and Core share the host network; `path` and
`meters` optional). The announced URL must be reachable from Home Assistant Core: the integration
probes it and drops the discovery if it does not answer. An ingress path does not work there,
because ingress admits only the Supervisor's proxy (it answered 403); announce a port the add-on
serves rd-usb on directly.

## Troubleshooting

- **Setup says *held by rd-usb at …*:** rd-usb kept the meter after `close`. Disconnect it in
  rd-usb (or stop whatever restarts it) and try again.
- **Repair issue *in use by rd-usb* / *taken back by rd-usb*:** another client reconnected rd-usb
  to the meter. Stop it, then reload the entry or turn the rd-usb switch off again.
- **Bluetooth classic does not connect:** check `bluetoothctl info <MAC>`, pair with PIN `1234` if
  required, make sure no phone app or rd-usb is connected, and keep the meter within range.
- **Serial *cannot connect*:** another integration or process holds the port, or the baud rate
  does not match the meter (UM 9600, TC66 115200).
- **rd-usb entities unavailable:** rd-usb is disconnected from the meter or sent nothing for
  max(30 s, 5 × poll interval). Check rd-usb's own page.
- Debug logging: add `custom_components.ruideng_usb_meter: debug` under `logger:`.

## Known limitations

- Verified with real UM34C frames (fixtures in `tests/fixtures/`) and a live rd-usb session.
- TC66 load resistance is divided by 10, following rd-usb. The sigrok wiki says 100.
- The TC66 reports temperature in the unit set on the meter; if it is set to °F the Temperature
  sensor shows that number as °C.
- Bluetooth classic depends on the host's BlueZ pairing state. There is no in-app pairing.

## Development

```bash
# Linux (or the container below): format, lint, strict typing, tests
docker run --rm -v "$PWD:/src" -v ruideng-venv:/venv python:3.14 bash /src/scripts/gate.sh
# Brand artwork: regenerates assets/brand/*.svg and all PNGs
docker run --rm -v "$PWD:/src" -w /src python:3.14 bash scripts/brand.sh
```

The gate runs `ruff format --check`, `ruff check` (all rules), `mypy --strict` and `pytest`.
`custom_components/ruideng_usb_meter/protocol/` has no Home Assistant imports. Brand images for
Home Assistant live in `custom_components/ruideng_usb_meter/brand/`, which Home Assistant serves
for custom integrations.

## Credits and license

- [rd-usb](https://github.com/kolinger/rd-usb) by kolinger (GPL-3.0): frame layouts, the TC66C AES
  key and BLE characteristics, and rd-usb's Socket.IO interface.
- [sigrok](https://sigrok.org/wiki/RDTech_UM_series): the `rdtech-um` and `rdtech-tc` drivers and
  wiki.
- [sebastianha/um34c](https://github.com/sebastianha/um34c),
  [thijsputman/tc66c-mqtt](https://github.com/thijsputman/tc66c-mqtt) and
  [jurgen2005/TC66C-Home-Assistant-integratie](https://github.com/jurgen2005/TC66C-Home-Assistant-integratie)
  (the BLE advertisement names).

Because it ports rd-usb's protocol code, this integration is licensed under the **GNU GPL v3.0**
(see `LICENSE`).
