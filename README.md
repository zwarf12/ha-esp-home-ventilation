# Home Ventilation

Home Assistant integration and ESP8266 firmware for local ventilation floors.

## S4: Home Assistant firmware updates

The HACS integration supports Home Assistant 2026.11 and later. It requires the
existing **Home Assistant MQTT integration** and reuses its broker connection; it
does not create a second MQTT connection. One singleton config entry can contain
any number of floors and creates one firmware update entity per configured floor.
Every floor requires its own OTA password (1–64 characters). A display name and a
host override are optional. Discovered but unconfigured nodes remain visible in
the options flow and do not get entities until a floor and password are supplied.

The update entity links to the device created by MQTT discovery. HA namespaces the
firmware's `homevent_<floor_id>` identifier as the device-registry tuple
`("mqtt", "homevent_<floor_id>")`; hyphens in the object ID are replaced by
underscores exactly as they are in the firmware.

### Release and manual-image options

- **Offline** disables all repository contact and cancels the poller and in-flight
  requests. No install is permitted while offline mode is enabled.
- **Repository URL** must be an HTTPS `github.com/owner/repo` URL. The default is
  `zwarf12/ha-esp-home-ventilation`. A lightweight `version.txt` request is made
  every six hours with up to five minutes of jitter. The full release API is used
  only when that version changes. Unauthenticated rate-limit responses are
  backed off using `Retry-After` and `x-ratelimit-reset`.
- A lightweight 404 before the first tagged release is normal: it means no release
  is available, clears the candidate, and does not stop future polling.
- A candidate must be a non-draft, non-prerelease strict `vX.Y.Z` tag with all four
  release assets. Versions, tag, metadata, FQBN, core, size, and SHA-256 are checked
  before an update is offered. The image is checked again immediately before OTA.
- **Manual image** accepts a `.bin` FileSelector upload, a strict target version,
  and the expected bare 64-character SHA-256. A binary alone cannot supply trusted
  metadata. Valid uploads are stored as `home_ventilation/firmware.bin` and
  `firmware.json` below the Home Assistant configuration directory. Every load
  rehashes the binary. Selecting a missing or invalid manual image fails closed;
  it never silently falls back to a repository image.

### Installation safety

Installation requires two new retained MQTT probes, not cached values: mode must
be exactly `OFF` and online state exactly `online`. Each floor has its own install
lock. The integration makes **one OTA push only** and never automatically retries
or reflashes after a failure; a new user action is required.

ArduinoOTA uses a reverse TCP connection from the ESP to the Home Assistant host.
HAOS and host networking are straightforward. Docker bridge NAT can prevent the
ESP from reaching a container's route-selected address and will surface as an OTA
timeout. The host firewall must allow the ephemeral reverse connection.

After the push, the integration waits up to 120 seconds for a changed node message
reporting the target version. OTA authentication values, passwords, password
hashes, and nonces are never exposed in entity attributes or logs. OTA passwords
are sensitive: protect config-entry backups and reprovision after disclosure.
Provisioning password changes on the ESP require a reboot.

Firmware state, LWT availability, and post-flash versions arrive over the existing
MQTT push connection, so the manifest uses `local_push`; GitHub polling only
discovers candidates.
