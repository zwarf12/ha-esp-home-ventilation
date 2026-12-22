# Provisioning

## Safety and privacy

- Keep the fans **OFF** before connecting, provisioning, resetting, or
  rebooting the controller. `SET`, `FACTORY_RESET CONFIRM`, and `REBOOT` are
  accepted only while the current mode is OFF; a successful configuration save
  also stops network services and forces the fans off pending reboot.
- **Software OFF does not cover reset, boot, or flashing.** The GPIO15/D8 boot
  pull-down can present the active-LOW fan-ON level before `setup()` drives D8
  HIGH and sets PWM to zero. Physically disconnect the fans or switch off their
  power during every reset/boot/flashing interval; reconnect or re-enable them
  only after D8 HIGH and zero PWM have been verified.
- LittleFS stores the provisioning record, including credentials, in plaintext
  at `/config.bin` (with `/config.tmp` during saves). Physical access to the ESP
  is therefore trusted access. Any firmware flashed via OTA can also read this
  file over the network when the attacker has the OTA password and network
  reachability while the OFF-gated listener is active. A disclosed OTA password
  therefore exposes the Wi-Fi/MQTT credentials; reprovision after suspected
  disclosure.
- Serial scrollback and shell history can expose typed credentials. Clear them
  after provisioning and do not paste real values into shared notes or issue
  trackers.
- `FACTORY_RESET CONFIRM` is a logical LittleFS wipe, not a secure flash
  erasure. Use a full-chip erase over USB before disposal or when secure
  erasure is required.

## Serial connection

Connect the NodeMCU V2 by USB and open a serial terminal at **57600 baud**.
Send one command per line. Quote every string argument as shown; the MQTT port
is an unquoted decimal number. The parser accepts `\\` and `\"` escapes inside
quoted strings. Command names are case-insensitive, but the uppercase forms
below are recommended for unambiguous transcripts.

## First-boot walkthrough

1. With the fans physically disconnected or their power switched off, flash the
   firmware and connect the serial terminal. Do not rely on software OFF during
   reset or flashing; verify D8 HIGH and zero PWM before reconnecting the fans.
   **Before the first OTA update, USB-flash the exact tagged release's
   `firmware.bin` once and verify it against the published
   `firmware.bin.sha256`.** Firmware reporting `dev` or any non-`X.Y.Z` version
   cannot receive OTA updates, including manual-image updates. Prefer permanent
   GitHub release assets because CI artifacts expire after 7 days.
2. Enter `HELP`, then `STATUS` and `CONFIG`. On a missing or partial
   configuration, the boot messages list the missing groups. For an existing
   installation, inspect `CONFIG` before changing anything. Use
   `FACTORY_RESET CONFIRM` when the boot/status output requests it for a
   corrupt or unusable configuration, or when intentionally erasing an
   existing complete configuration; it removes all provisioned groups.
3. Enter the following sanitized examples, replacing every placeholder with
   the values for the installation:

   ```text
   SET WIFI "<ssid>" "<pass>"
   SET MQTT "<host>" <port> "<user>" "<pass>"
   SET OTA "<pass>"
   SET FLOOR "example-floor" "Example"
   CONFIG
   REBOOT
   ```

   Each successful `SET` reports that a reboot is required. `CONFIG` masks the
   Wi-Fi, MQTT, and OTA passwords as `<set>` or `<unset>`; it does not print
   their values. Provisioning changes require `REBOOT` before the new identity
   and network settings become active. `REBOOT` is OFF-only.
4. After reboot, run `STATUS` and inspect `homevent/example-floor/state/#` with
   an MQTT subscriber. Confirm that Home Assistant MQTT discovery creates the
   expected entities. The base topic is `homevent/<floor_id>`; discovery
   configuration topics use `homeassistant/<component>/<object_id>/config`.
5. The retained node topic `homevent/<floor_id>/state/node` contains the JSON
   fields `floor_id`, `sw_version`, `ip`, `ota_port`, and `hostname`. These are
   identity/endpoint data, not credentials. State topics are retained, and the
   online topic is also used for the LWT availability value.

For the fictitious floor ID `example-floor`, the base topic is
`homevent/example-floor`, the hostname is `homevent-example-floor`, and the
object-ID/`unique_id` prefix is `homevent_example_floor`. Hyphens in a floor ID
are converted to underscores in MQTT object IDs, `unique_id` values, and
discovery topics only. Home Assistant registry `entity_id` values instead come
from the device name (`Ventilation <floor name>`) and entity name; the
firmware publishes no `default_entity_id`. The firmware
`SET FLOOR "<id>" "<name>"` name is authoritative for MQTT device/registry
naming; the integration has no separate display-name option. Look up the actual
entities under **Settings → Devices & services → Devices → the MQTT device →
Entities** rather
than deriving registry IDs from the floor ID.

## Validation rules

- Floor ID: maximum 32 characters and must match
  `^[a-z0-9]+(-[a-z0-9]+)*$`. Thus lowercase alphanumeric segments separated
  by single hyphens are accepted; leading/trailing or repeated hyphens and
  uppercase characters are not.
- OTA password: the accepted range remains **1-64 UTF-8 bytes** with no
  NUL/control characters. One-byte passwords are accepted but trivially
  enumerable offline; use **at least 12 randomly generated characters** and
  exactly the same unique value in the ESP and the integration. The firmware
  stores the supplied bytes, while the integration validates UTF-8 byte length
  and serial character rules.
- MQTT host: intended for hostname or IPv4-literal input, at **1-253
  characters**, with every character in `[A-Za-z0-9._-]`. This is a charset and
  length check, **not** full hostname/IP validation; invalid-looking strings can
  pass. IPv6 literals and `host:port` syntax are not accepted because colons and
  brackets are rejected; configure the port separately.
- MQTT port: 1-65535.
- MQTT user and password: at most **128 bytes each**, as measured by the
  firmware's `strlen`. An empty user requires an empty password; a nonempty
  password with an empty user is rejected. Quote both fields, including empty
  strings, and keep credentials out of documentation.

## Serial command reference

| Command | Purpose |
| --- | --- |
| `SET WIFI "<ssid>" "<pass>"` | Save the Wi-Fi group. SSID is 1-32 bytes; the password may be empty or 8-64 bytes. |
| `SET MQTT "<host>" <port> "<user>" "<pass>"` | Save broker host, port, and optional credentials. Host: 1-253 chars from `[A-Za-z0-9._-]` only (intended for hostname/IPv4-literal input; no IPv6 or `host:port`; charset check only). User/password: 128 bytes maximum each; empty user requires empty password. Quote both credential fields. |
| `SET OTA "<pass>"` | Save the required per-floor OTA password. |
| `SET FLOOR "<id>" "<name>"` | Save the floor ID and authoritative MQTT device/registry name. |
| `CONFIG` | Show configuration status, present/missing groups, non-secret values, and masked password states. |
| `FACTORY_RESET CONFIRM` | Logically wipe LittleFS provisioning and restart; OFF-only and destructive to all groups. |
| `REBOOT` | Apply saved provisioning and restart; OFF-only. |
| `HELP` | Print the command summary and serial privacy warning. |
| `STATUS` | Show mode, level, orientation, voltage, fault, display, version, configuration, network, IP, and pin state. |
| `OFF` | Force/switch to OFF. |
| `VENT` | Select VENT mode when configuration is active. |
| `COOL` | Select COOL mode when configuration is active. |
| `A_IN` / `A_OUT` | Request side A inward/outward orientation (with the opposite side outward/inward). |
| `B_IN` / `B_OUT` | Request the equivalent orientation from the side-B naming convention. |
| `LEVEL 1-4` | Set fan level 1, 2, 3, or 4 (60/80/90/100 percent target). |

`A_IN` and `B_OUT` select the same `A_IN` orientation; `A_OUT` and `B_IN`
select the reverse `B_IN` orientation. Orientation and level commands require
active, complete provisioning. If a command returns an error, remain OFF,
check `STATUS`/`CONFIG`, correct the command, and reboot after any successful
`SET` before testing network operation.
