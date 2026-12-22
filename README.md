# Home Ventilation

Home Assistant integration and ESP8266 firmware for local ventilation floors.

## S4: Home Assistant firmware updates

The HACS integration supports Home Assistant 2026.11 and later. It requires the
existing **Home Assistant MQTT integration** and reuses its broker connection; it
does not create a second MQTT connection. One singleton config entry can contain
any number of floors and creates one firmware update entity per configured floor.
Every floor requires its own OTA password (1–64 UTF-8 bytes; unsupported serial
control characters and unpaired surrogates are rejected). A display name and a
host override are optional. Discovered but unconfigured nodes remain visible in
the options flow and do not get entities until a floor and password are supplied.

The update entity links directly to the existing device created by MQTT discovery;
it does not create a device from identifiers. HA scopes device identifiers per
config entry, so setup looks up `("mqtt", "homevent_<floor_id>")` specifically in
the MQTT config entry (hyphens become underscores) and assigns that device before
adding the entity. If MQTT discovery has not created the device yet, entity addition
is deferred until a device-registry event shows that it is available.

**Cleanup for pre-fix development installs:** older unreleased snapshots could
create a second, integration-owned device named `Home Ventilation`. No released
version exists yet, so no migration code is included. On an affected development
install, remove the duplicate integration-owned device in **Settings → Devices &
services → Devices**, while retaining the MQTT-owned floor device and its entities;
then reload the integration. Fresh installs use only the MQTT-owned device.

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
  rehashes the binary. Each upload records a version/SHA-256/generation identity
  so replacing an enabled image produces a new offer and exactly one snapshot
  reload. Uploads are serialized across store instances and the parent directory
  is fsynced after the binary-then-metadata renames. A crash between those renames
  can still invalidate the pair; loading fails closed and re-uploading is required.
  Selecting a missing or invalid manual image never falls back to a repository image.

### Installation safety

Installation requires fresh MQTT probes, not cached values: mode must be exactly
`OFF`, online state exactly `online`, and a newly validated node snapshot supplies
the version and endpoint immediately before the OTA client is constructed. A
configured **host override always wins** over MQTT-derived addressing (using port
8266); it disables MQTT-derived address updates for installation on that floor.
Each floor has its own install lock. The integration makes **one OTA push only**
and never automatically retries or reflashes after a failure; a new user action
performs fresh probes and permits an explicit retry.

ArduinoOTA uses a reverse TCP connection from the ESP to the Home Assistant host.
HAOS and host networking are straightforward. Docker bridge NAT can prevent the
ESP from reaching a container's route-selected address and will surface as an OTA
timeout. The host firewall must allow the ephemeral reverse connection.

The verification subscription is established before the push. Afterwards the
integration waits up to 120 seconds for a **new live** node message reporting the
target version; retained replays never verify an install, and wrong-version live
messages do not end the window early. Displayed transfer progress comes from host
byte offsets and remains below 100% until post-flash verification succeeds.

### MQTT and OTA trust model

Anyone with broker publish access can influence node update offers and, when no
host override is configured, installation endpoints. Node addresses that are
loopback, unspecified, multicast, or broadcast are rejected as defense in depth,
but this is not a complete defense against a malicious broker publisher. ArduinoOTA
challenge-response also permits offline OTA password guessing. Use strong, unique
OTA passwords and broker ACL separation where supported; protect config-entry
backups and reprovision after disclosure. OTA authentication values, passwords,
password hashes, and nonces are never exposed in entity attributes or logs.
Provisioning password changes on the ESP require a reboot.

Firmware state, LWT availability, and post-flash versions arrive over the existing
MQTT push connection, so the manifest uses `local_push`; GitHub polling only
discovers candidates.
