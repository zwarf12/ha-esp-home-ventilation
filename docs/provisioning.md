# Provisioning

## Safety and privacy

- Keep the fans **OFF** before connecting, provisioning, resetting, or
  rebooting the controller. `SET`, `FACTORY_RESET CONFIRM`, and `REBOOT` are
  accepted only while the current mode is OFF; a successful configuration save
  also stops network services and forces the fans off pending reboot.
- LittleFS stores the provisioning record, including credentials, in plaintext
  at `/config.bin` (with `/config.tmp` during saves). Physical access to the ESP
  is therefore trusted access.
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

1. Flash the firmware and connect the serial terminal. Keep the fans OFF.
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
   SET FLOOR "eg" "Example"
   CONFIG
   REBOOT
   ```

   Each successful `SET` reports that a reboot is required. `CONFIG` masks the
   Wi-Fi, MQTT, and OTA passwords as `<set>` or `<unset>`; it does not print
   their values. Provisioning changes require `REBOOT` before the new identity
   and network settings become active. `REBOOT` is OFF-only.
4. After reboot, run `STATUS` and inspect `homevent/eg/state/#` with an MQTT
   subscriber. Confirm that Home Assistant MQTT discovery creates the expected
   entities. The base topic is `homevent/<floor_id>`; discovery configuration
   topics use `homeassistant/<component>/<object_id>/config`.
5. The retained node topic `homevent/<floor_id>/state/node` contains the JSON
   fields `floor_id`, `sw_version`, `ip`, `ota_port`, and `hostname`. These are
   identity/endpoint data, not credentials. State topics are retained, and the
   online topic is also used for the LWT availability value.

For floor ID `eg`, the object-ID prefix is `homevent_eg`. Hyphens in a floor ID
are converted to underscores in MQTT object IDs and Home Assistant entity IDs.

## Validation rules

- Floor ID: maximum 32 characters and must match
  `^[a-z0-9]+(-[a-z0-9]+)*$`. Thus lowercase alphanumeric segments separated
  by single hyphens are accepted; leading/trailing or repeated hyphens and
  uppercase characters are not.
- OTA password: choose **1-64 UTF-8 bytes** with no NUL/control characters.
  This conservative rule avoids unsupported serial and Home Assistant control
  character cases; use exactly the same strong, unique value in the ESP and the
  integration. The firmware stores the supplied bytes, while the integration
  validates UTF-8 byte length and serial character rules.
- MQTT port: 1-65535. The MQTT host, user, and password fields have separate
  firmware limits; use the shortest practical values and keep credentials out
  of documentation.

## Serial command reference

| Command | Purpose |
| --- | --- |
| `SET WIFI "<ssid>" "<pass>"` | Save the Wi-Fi group. SSID is 1-32 bytes; the password may be empty or 8-64 bytes. |
| `SET MQTT "<host>" <port> "<user>" "<pass>"` | Save broker host, port, and optional credentials. Quote both credential fields, including empty strings. |
| `SET OTA "<pass>"` | Save the required per-floor OTA password. |
| `SET FLOOR "<id>" "<name>"` | Save the floor ID and display name. |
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
