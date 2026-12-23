# Troubleshooting

Use sanitized values when asking for help. Do not publish serial transcripts,
configuration backups, credentials, or firmware binaries.

## Update not offered

- **Firmware reporting `dev` or any non-`X.Y.Z` version cannot receive OTA
  updates, including manual-image updates.** Before the first OTA update,
  USB-flash the exact tagged release's `firmware.bin` once and verify it against
  the published `firmware.bin.sha256`. Prefer permanent GitHub release assets;
  CI artifacts expire after 7 days.
- A lightweight 404 before the first tagged release, including a pre-v2.0.0
  installation, is normal. It clears the candidate and does not stop later
  polling.
- **Offline** mode means zero repository contact and cancels polling and
  in-flight repository requests. An already-active OTA install may finish;
  new installations are blocked while it is enabled.
- Repository candidates must be non-draft, non-prerelease strict `vX.Y.Z`
  releases with exactly the required version, tag, metadata, FQBN, core, size,
  asset, and SHA-256 checks. The four assets are `firmware.bin`, `version.txt`,
  `firmware.bin.sha256`, and `build-metadata.json`. The image is checked again
  immediately before OTA.
- A manual image requires both a strict target version and the expected bare
  64-character SHA-256. A binary without trusted metadata is not sufficient;
  an invalid or missing manual image never falls back to a repository image.
  If manual mode is selected and the update entity is unknown or has no offer,
  a missing, corrupt, or changed image may be the cause: inspect the visible
  `manual_image_error` attribute and re-upload a valid binary and metadata.
- Check that the installed version is strictly older than the candidate and
  that the floor has a valid node snapshot. After a successful poll, the normal
  wait is up to **6 hours 5 minutes**; reloading the integration starts a fresh
  immediate poll **when online repository polling is enabled**. Repository rate
  limiting (including 403/429 responses) and offline mode can delay updates
  further.

## OTA rejection, authentication, and timeouts

Installation uses fresh MQTT probes, not cached values. The mode must be
exactly **OFF** and the online state exactly **online** immediately before the
client is constructed. The ESP listener is started only while provisioned,
network-ready, and in OFF. If the floor is not exactly OFF/online, installation
is **not started**: correct the state and click **Install** again; no scheduler
or automatic later attempt exists.

The integration makes one explicit push and has no automatic retry or reflash
path. After correcting the cause, perform one new user-initiated retry; that
action repeats the fresh probes. Post-flash verification waits up to **120
seconds** for a new **LIVE** node message containing the target version. A
retained replay does not verify an installation, and a wrong-version live
message does not end the verification window early. On slow or recovering
networks, a verification timeout can be **inconclusive**: wait a few minutes,
inspect the node topic and installed version, and click **Install** again only
if the version did not change.

OTA requires the per-floor password. A mismatch can produce an authentication
failure; confirm that the same strong unique password is configured on the ESP
and in the integration without printing it. One-byte passwords are accepted but
trivially enumerable offline; use **at least 12 randomly generated characters**.
Provisioning password changes on the ESP require a reboot. ArduinoOTA
challenge-response also permits offline password guessing, so protect the
network and rotate credentials after suspected disclosure.

The HA integration client sends ArduinoOTA **command 0 only**. The stock core
also accepts authenticated command 100 (`U_FS`) while the OFF-gated listener is
active. This write-only path can destroy or forge LittleFS provisioning and
persist across app-only updates; it is not a read/exfiltrate primitive and is
subsumed by command 0 for anyone holding the password. Recover through serial
reprovisioning or a factory reset (use a full-chip erase for secure erasure).

## Reverse TCP, UDP, firewall, and hosting

ArduinoOTA uses **UDP 8266** for discovery/negotiation and a **reverse TCP**
connection from the ESP to the Home Assistant host for the transfer. Check:

1. That the ESP and HA host can route to one another and that the host firewall
   permits the ephemeral reverse connection.
2. That UDP 8266 is not blocked or already unavailable on the ESP. The firmware
   retries a failed listener once per 60 seconds while all OTA gates remain
   open.
3. That HAOS or host networking is used where possible. A **Docker bridge**
   network can apply NAT that prevents the ESP from reaching the container's
   route-selected address, resulting in an OTA timeout.
4. The floor's `host_override` when the ESP destination must be fixed. A
   configured override takes precedence over MQTT-derived addressing and uses
   port 8266; it also disables MQTT-derived address updates for installation on
   that floor. It selects the **remote ESP destination only**, does not change
   the reverse listener's route-selected local address, and is **not a Docker
   callback fix**; use HAOS or host networking for that problem. Without an
   override, a broker publisher can influence the advertised endpoint.

## MQTT discovery, ACLs, and availability

Check broker ACLs for both publishing and subscribing, then inspect retained
topics with a sanitized MQTT client. For the fictitious floor ID
`example-floor`, the firmware publishes these exact MQTT discovery
configuration topics:

```text
homeassistant/select/homevent_example_floor_mode/config
homeassistant/select/homevent_example_floor_orient/config
homeassistant/select/homevent_example_floor_level/config
homeassistant/sensor/homevent_example_floor_volt/config
homeassistant/binary_sensor/homevent_example_floor_online/config
homeassistant/binary_sensor/homevent_example_floor_fault/config
```

These discovery topics and their payload `object_id`/`unique_id` values are
floor-ID-derived; the firmware's object-ID conversion replaces hyphens with
underscores. They do **not** determine Home Assistant registry `entity_id`
values. HA generates registry IDs from the device name (`Ventilation <floor
name>`), entity name, and possibly the area name, and the firmware publishes no
`default_entity_id`.
Look up actual entities under **Settings → Devices & services → Devices → the
MQTT device → Entities**. The integration's update entity is separate and is
not one of these firmware-published discovery entities.

Inspect `homevent/example-floor/state/#`, especially retained `state/mode`,
`state/level`, `state/orientation`, `state/voltage`, `state/fault`, and
`state/node`. The
retained node JSON contains `floor_id`, `sw_version`, `ip`, `ota_port`, and
`hostname`. `state/online` carries `online`/`offline`, including the LWT
`offline` value. Stale retained discovery or state can survive a changed floor
ID; remove only the specifically identified stale topics after confirming the
new configuration. **MQTT discovery** also depends on the Home Assistant MQTT
integration being enabled and connected to the same broker.

### Install error: MQTT unavailable vs repository unavailable

Two different install errors look similar but have different causes:

- **`mqtt_unavailable`** — the integration could not subscribe to the floor's
  MQTT topics (for example the Home Assistant MQTT integration is unloaded,
  not connected to the broker, or subscription setup failed). No repository
  operation is involved. Check **Settings → Devices & services → MQTT** and the
  broker connection, then retry the install.
- **Repository contact unavailable / offline** (`offline` status) — the
  GitHub repository could not be reached, offline mode is enabled, or rate
  limiting/backoff is active. See "Update not offered" above; this error is
  about release download, not MQTT.

If an install fails with `mqtt_unavailable`, fixing the broker/MQTT integration
and retrying is sufficient; no repository or image change is needed.

## Display and local input

The HT16K33 display blanks after **30 seconds** without local button or rotary
input, when the main loop next services it. The first input while blank only
wakes the display and is consumed. A rotary-triggered wake has a **500 ms**
guard so contact bounce does not immediately change the level. MQTT commands,
serial commands, and VENT activity do not wake the display or reset this timer.
Blocking work, including OTA transfers, can postpone display servicing and
blanking; input edges occurring while the loop is blocked are not latched.

If the display remains blank, check D2/GPIO4 SDA, D1/GPIO5 SCL, power, ground,
and the display address/module, then use `STATUS` to see whether the firmware
detected it. A missing display does not stop fan control.

## Voltage, faults, and calibration

A0 must remain at or below 3.3 V; never connect raw 12 V to it. Compare the
reported voltage with a trusted meter and calibrate `VOLTAGE_PER_COUNT` per
unit using the procedure in [wiring and calibration](wiring.md). The firmware
uses `FAULT_VOLTAGE 8.0f`: a fault is raised when a non-OFF mode reports less
than 8.0 V. Check the divider, supply under load, controller connections, and
calibration before treating a fault as a fan failure. Voltage sampling and
fault publication occur while MQTT is connected.

## Serial provisioning and reboot failures

Use 57600 baud and one correctly quoted command per line. `SET` and `REBOOT`
require OFF; a successful `SET` stops network services and requires a reboot.
`CONFIG` masks passwords, so use `STATUS` and `CONFIG` to identify missing or
corrupt groups without exposing secrets. If configuration is corrupt or boot
requests it, use `FACTORY_RESET CONFIRM` while OFF, then provision all four
groups again. This is a logical wipe, not secure flash erasure. If the problem
persists, check USB power/serial settings and perform a controlled full-chip
erase and reflash rather than repeatedly rebooting an active fan installation.
