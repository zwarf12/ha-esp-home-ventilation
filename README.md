# ha-esp-home-ventilation

## Overview

`ha-esp-home-ventilation` provides local four-fan ventilation control with
ESP8266 firmware and a Home Assistant HACS integration. The firmware uses the
MQTT prefix `homevent`; the integration domain is `home_ventilation`. Fan
control, local panel input, state reporting, and firmware updates are designed
for a trusted local installation rather than a cloud service.

## Features

- **OFF / VENT / COOL** modes. VENT runs both sides and switches the airflow
  side every 90 seconds; COOL keeps a fixed, selectable orientation.
- Four fan levels: **1-4 = 60/80/90/100 %** of the calibrated controller duty.
- A local mode button, rotary level control, and an HT16K33 alphanumeric
  display provide operation without Home Assistant.
- MQTT discovery, retained state, availability via LWT, voltage telemetry, and
  fault reporting.
- Push-only ArduinoOTA updates initiated by the Home Assistant integration;
  the ESP does not poll a web server for firmware.

## Hardware requirements

- NodeMCU V2 ESP8266.
- A four-fan controller board with two fans on side A and two on side B.
- A 12 V supply and a suitably rated, calibrated divider that keeps A0 at or
  below 3.3 V.
- An HT16K33 display, a mode button, and a rotary encoder.

See [Wiring and calibration](docs/wiring.md) for the verified pin map, safety
checks, and per-controller adjustment procedure.

## Architecture

```text
 four fans <- -> fan controller <- -> NodeMCU V2 ESP8266
                                      ^
                                      | local button / rotary / HT16K33
                                      |
                                      | Wi-Fi
                                      v
                              MQTT broker <----> Home Assistant
                                                     |
                                                     | HTTPS metadata/image downloads
                                                     v
                                             tagged GitHub releases

 Home Assistant host --- ArduinoOTA UDP 8266 / reverse TCP from ESP --- ESP
```

The integration alone makes HTTPS downloads from tagged GitHub releases when
update discovery is enabled. ArduinoOTA uses UDP port 8266 and a reverse TCP
connection from the ESP to the Home Assistant host. In normal operation,
application telemetry and commands use the **configured MQTT broker**, and the
ESP has no HTTP pull updater; ArduinoOTA also generates reverse-TCP traffic.
The firmware does **not** enforce local-only or no-internet isolation: it joins
the configured Wi-Fi network and connects to the configured MQTT host. Any such
isolation must be implemented externally through network configuration,
firewalls, and broker ACLs.

## Installation

1. Install **Home Assistant 2026.11.0 or later**, with the existing **Home
   Assistant MQTT integration** connected to a working broker.
2. In **HACS**, open **⋮ → Custom repositories**, enter
   `https://github.com/zwarf12/ha-esp-home-ventilation`, select category
   **Integration**, and choose **Add**. Then find **Home Ventilation** in the
   HACS integration list, install it, and restart Home Assistant.
3. Add one singleton `home_ventilation` integration entry. It can contain any
   number of floors. Each floor needs its own OTA password; only a host override
   is optional. The firmware `SET FLOOR "<id>" "<name>"` name is authoritative
   for MQTT device/registry naming; the integration has no display-name field.
   Discovered but unconfigured nodes remain visible in the options flow and do
   not get entities until those required values are supplied.

The integration reuses the existing MQTT connection; it does not create a
second broker connection.

## Firmware provisioning

Provision each ESP over USB serial at **57600 baud**, using one quoted command
per line. Set Wi-Fi, MQTT, OTA, and floor values, review the masked `CONFIG`
output, and reboot while the fans are OFF. See the
[provisioning reference](docs/provisioning.md) for the complete command set,
first-boot walkthrough, validation rules, and privacy precautions.

> **First OTA update requires a tagged-release baseline.** Firmware reporting
> `dev` or any non-`X.Y.Z` version cannot receive OTA updates, **including
> manual-image updates**. Before the first OTA update, USB-flash the exact
> tagged release's `firmware.bin` once and verify it against the published
> `firmware.bin.sha256`. Prefer permanent GitHub release assets; CI artifacts
> expire after 7 days.

## Home Assistant hosting

HAOS and host networking are the primary supported hosting arrangements. A
**Docker bridge** network uses NAT and can prevent the ESP reverse-TCP OTA
callback from reaching the route-selected container address, often appearing
as an OTA timeout. The host firewall must permit the ephemeral reverse
connection. Use HAOS or host networking rather than Docker bridge NAT. The
floor's `host_override` selects the remote ESP destination only; it does not
change the reverse listener's local address and is **not** a Docker callback
fix. See [troubleshooting](docs/troubleshooting.md).

## Home Assistant firmware updates

The HACS integration supports Home Assistant 2026.11.0 and later. It requires
the existing **Home Assistant MQTT integration** and reuses its broker
connection; it does not create a second MQTT connection. One singleton config
entry can contain any number of floors and creates one firmware update entity
per configured floor. Every floor requires its own OTA password (1–64 UTF-8
bytes; unsupported serial control characters and unpaired surrogates are
rejected). One-byte passwords are accepted but trivially enumerable offline;
use **at least 12 randomly generated characters**. A host override is optional.
Discovered but unconfigured nodes remain visible in the options flow and do not
get entities until a floor and password are supplied.

The update entity links directly to the existing device created by MQTT
discovery; it does not create a device from identifiers. HA scopes device
identifiers per config entry, so setup looks up
`("mqtt", "homevent_<floor_id>")` specifically in the MQTT config entry
(hyphens become underscores) and assigns that device before adding the entity.
If MQTT discovery has not created the device yet, entity addition is deferred
until a device-registry event shows that it is available.

**Cleanup for pre-fix development installs:** older unreleased snapshots could
create a second, integration-owned device named `Home Ventilation`. No released
version exists yet, so no migration code is included. On an affected development
install, remove the duplicate integration-owned device in **Settings → Devices
& services → Devices**, while retaining the MQTT-owned floor device and its
entities; then reload the integration. Fresh installs use only the MQTT-owned
device.

### Release and manual-image options

- **Offline** disables all repository contact and cancels the poller and
  in-flight repository requests. An already-active OTA install may finish;
  no new install is permitted while offline mode is enabled.
- **Repository URL** must be an HTTPS `github.com/owner/repo` URL. The default
  is `zwarf12/ha-esp-home-ventilation`. A lightweight `version.txt` request is
  made every six hours with up to five minutes of jitter. The full release API
  is used only when that version changes. Unauthenticated rate-limit responses
  are backed off using `Retry-After` and `x-ratelimit-reset`. **Changing the
  repository changes who is trusted for code flashed to the device.** All
  integrity checks are intra-repository: SHA-256 proves consistency, not
  publisher identity. The manual-image flow supports out-of-band SHA-256
  pinning for higher-security setups.
- A lightweight 404 before the first tagged release (including pre-v2.0.0
  installations) is normal: it means no release is available, clears the
  candidate, and does not stop future polling.
- A candidate must be a non-draft, non-prerelease strict `vX.Y.Z` tag with all
  four release assets. Versions, tag, metadata, FQBN, core, size, and SHA-256
  are checked before an update is offered. The image is checked again
  immediately before OTA.
- **Manual image** accepts a `.bin` FileSelector upload, a strict target
  version, and the expected bare 64-character SHA-256. A binary alone cannot
  supply trusted metadata. Valid uploads are stored as
  `home_ventilation/firmware.bin` and `firmware.json` below the Home Assistant
  configuration directory. Every load rehashes the binary. Each upload records
  a version/SHA-256/generation identity so replacing an enabled image produces
  a new offer and exactly one snapshot reload. Uploads are serialized across
  store instances and the parent directory is fsynced after the binary-then-
  metadata renames. A crash between those renames can still invalidate the
  pair; loading fails closed and re-uploading is required. Selecting a missing
  or invalid manual image never falls back to a repository image.

### Installation safety

Installation requires fresh MQTT probes, not cached values: mode must be
exactly `OFF`, online state exactly `online`, and a newly validated node
snapshot supplies the version and endpoint immediately before the OTA client is
constructed. A configured **host override always wins** over MQTT-derived
addressing (using port 8266); it disables MQTT-derived address updates for
installation on that floor. Each floor has its own install lock. The
integration makes **one OTA push only** and never automatically retries or
reflashes after a failure; a new user action performs fresh probes and permits
an explicit retry.

ArduinoOTA uses a reverse TCP connection from the ESP to the Home Assistant
host. HAOS and host networking are straightforward. Docker bridge NAT can
prevent the ESP from reaching a container's route-selected address and will
surface as an OTA timeout. The host firewall must allow the ephemeral reverse
connection.

The verification subscription is established before the push. Afterwards the
integration waits up to **120 seconds** for a **new live** node message
reporting the target version; retained replays never verify an install, and
wrong-version live messages do not end the window early. Displayed transfer
progress comes from host byte offsets and remains below 100% until post-flash
verification succeeds.

### MQTT and OTA trust model

Anyone with broker publish access can influence node update offers and, when no
host override is configured, installation endpoints. Node addresses that are
loopback, unspecified, multicast, or broadcast are rejected as defense in
depth, but this is not a complete defense against a malicious broker publisher.
Combined, broker publish access, a floor that is OFF with its listener active,
no `host_override`, and LAN reachability let an attacker supply a false endpoint
for the integration's single OTA push, capture the challenge-response, crack
the OTA password, and flash malicious firmware that reads and exfiltrates
plaintext Wi-Fi/MQTT credentials. Set `host_override` to the real ESP address
and enforce per-floor broker ACLs whenever the broker segment is not fully
trusted. ArduinoOTA challenge-response also permits offline OTA password
guessing. Use strong, unique OTA passwords and broker ACL separation where
supported; protect config-entry backups and reprovision after disclosure. OTA
authentication values, passwords, password hashes, and nonces are never
exposed in entity attributes or logs. Provisioning password changes on the ESP
require a reboot.

Firmware state, LWT availability, and post-flash versions arrive over the
existing MQTT push connection, so the manifest uses `local_push`; GitHub
polling only discovers candidates.

## Security and trust model

Treat the broker, local network, and physical access to the ESP as trusted
security boundaries. Broker publishers can alter retained state and discovery
information, and ArduinoOTA authentication is susceptible to offline password
guessing. Use strong unique OTA passwords and separate broker ACLs for each
floor where supported. The integration stores the OTA password in plaintext in
Home Assistant's `.storage/core.config_entries`; protect the live file and
backups, and reprovision after any suspected disclosure. Authentication values
are not logged. Serial provisioning can expose credentials in terminal
scrollback or shell history; see [provisioning](docs/provisioning.md).

The HA integration client sends ArduinoOTA **command 0 only**. The stock core
also accepts authenticated command 100 (`U_FS`) while the OFF-gated listener is
active. That write-only path can destroy or forge LittleFS provisioning,
persisting across app-only updates; it is not a read/exfiltrate primitive and
is subsumed by command 0 for anyone holding the password. Recovery requires
serial reprovisioning or a factory reset (a full-chip erase for secure
erasure).

## Troubleshooting

See [Troubleshooting](docs/troubleshooting.md) for update offers, OTA rejection,
authentication and timeouts, reverse TCP and firewall checks, MQTT discovery and
ACLs, display behavior, calibration, and serial recovery.

## Home Assistant examples

Sanitized examples for the fictitious floor ID `example-floor` are provided in
[`ha/dashboards/ventilation.yaml`](ha/dashboards/ventilation.yaml) and
[`ha/automations/examples.yaml`](ha/automations/examples.yaml). Review the
placeholders and enable the automation examples deliberately in a test Home
Assistant instance first.

Discovery topics and payload `unique_id`/`object_id` values are derived from the
floor ID, but registry `entity_id` values are not. Home Assistant generates the
latter from the device name (`Ventilation <floor name>`), entity name, and
possibly the area name; the firmware publishes no `default_entity_id`. The
firmware `SET FLOOR "<id>" "<name>"` name is authoritative for this MQTT
device/registry naming. This applies to all six firmware MQTT entities: Mode,
Airflow orientation, Fan level, Fan supply voltage, Online, and Fan fault.
Before importing the YAML, replace every `YOUR_...` placeholder with
the actual entity selected under **Settings → Devices & services → Devices →
the MQTT device → Entities**, or rename the entities in that UI. Do not infer a
registry ID from `homevent_example_floor_...`; a unique ID, discovery object ID,
and entity ID are not interchangeable.

The dashboard's firmware-update row is commented out because the integration,
not the firmware, provides that entity and its registry ID is also
installation-specific. The source-backed integration unique ID is
`homevent_example_floor_firmware_update`, but the entity uses
`_attr_has_entity_name=True`; Home Assistant controls its actual registry
`entity_id`. To enable the row, select the actual update entity in the UI (or
rename it), replace `update.YOUR_FIRMWARE_UPDATE_ENTITY`, and uncomment the row.

## License and development notice

This project is licensed under **GPL-3.0-or-later**. Copyright (C) 2026
zwarf12. See [`LICENSE`](LICENSE) and
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for the project and upstream
notices.

Mistral 5, an AI model by Mistral AI, was used in the development of this software.

Maintainer release procedures are documented in
[`docs/releasing.md`](docs/releasing.md). Documentation and examples are
intended to be reviewed and tested before use on real hardware.
