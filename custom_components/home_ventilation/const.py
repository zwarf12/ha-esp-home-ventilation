# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Constants for the Home Ventilation integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "home_ventilation"
INTEGRATION_VERSION: Final = "2.0.0"
MQTT_DOMAIN: Final = "mqtt"

CONF_FLOORS: Final = "floors"
CONF_FLOOR_ID: Final = "floor_id"
CONF_OTA_PASSWORD: Final = "ota_password"
CONF_HOST_OVERRIDE: Final = "host_override"
CONF_OFFLINE: Final = "offline"
CONF_REPOSITORY_URL: Final = "repository_url"
CONF_USE_MANUAL_IMAGE: Final = "use_manual_image"
CONF_MANUAL_IMAGE_IDENTITY: Final = "manual_image_identity"
CONF_FIRMWARE_FILE: Final = "firmware_file"
CONF_VERSION: Final = "version"
CONF_SHA256: Final = "sha256"
CONF_REMOVE_FLOOR: Final = "remove_floor"

DEFAULT_REPOSITORY_URL: Final = "https://github.com/zwarf12/ha-esp-home-ventilation"
DEFAULT_OTA_PORT: Final = 8266
DEFAULT_NAME: Final = "Home Ventilation"

MQTT_NODE_TOPIC: Final = "homevent/+/state/node"
MQTT_TOPIC_PREFIX: Final = "homevent"
MQTT_STATE_MODE: Final = "state/mode"
MQTT_STATE_ONLINE: Final = "state/online"
MQTT_STATE_NODE: Final = "state/node"
MQTT_MODE_OFF: Final = "OFF"
MQTT_ONLINE: Final = "online"

POLL_INTERVAL_SECONDS: Final = 6 * 60 * 60
POLL_JITTER_SECONDS: Final = 300
HTTP_TIMEOUT_SECONDS: Final = 30
PROBE_TIMEOUT_SECONDS: Final = 5
UDP_TIMEOUT_SECONDS: Final = 10
TCP_ACCEPT_TIMEOUT_SECONDS: Final = 10
OTA_TRANSFER_TIMEOUT_SECONDS: Final = 120
VERSION_VERIFY_TIMEOUT_SECONDS: Final = 120
OTA_CHUNK_SIZE: Final = 1024
MAX_FIRMWARE_SIZE: Final = 1_043_456
MAX_VERSION_RESPONSE_SIZE: Final = 128
MAX_METADATA_SIZE: Final = 64 * 1024
MAX_CHECKSUM_SIZE: Final = 256
MAX_REPOSITORY_BACKOFF_SECONDS: Final = 6 * 60 * 60

REQUIRED_ASSETS: Final = (
    "firmware.bin",
    "version.txt",
    "firmware.bin.sha256",
    "build-metadata.json",
)
EXPECTED_FQBN: Final = "esp8266:esp8266:nodemcuv2:eesz=4M2M"
EXPECTED_CORE: Final = "esp8266:esp8266@3.1.2"
GITHUB_API_VERSION: Final = "2022-11-28"
USER_AGENT: Final = f"HomeVentilation/{INTEGRATION_VERSION}"

STATUS_DEFERRED_MODE: Final = "deferred_mode"
STATUS_DEFERRED_OFFLINE: Final = "deferred_offline"
STATUS_PROBE_TIMEOUT: Final = "probe_timeout"
STATUS_OFFLINE: Final = "offline"
STATUS_MQTT_UNAVAILABLE: Final = "mqtt_unavailable"
STATUS_OTA_ENDPOINT_UNKNOWN: Final = "ota_endpoint_unknown"
STATUS_VERSION_NOT_NEWER: Final = "version_not_newer"
STATUS_VERSION_UNKNOWN: Final = "version_unknown"
STATUS_IMAGE_INVALID: Final = "image_invalid"
STATUS_IMAGE_CHANGED: Final = "image_changed"
STATUS_CHECKSUM_MISMATCH: Final = "checksum_mismatch"
STATUS_IMAGE_TOO_LARGE: Final = "image_too_large"
STATUS_OTA_AUTH_FAILED: Final = "ota_auth_failed"
STATUS_OTA_TIMEOUT: Final = "ota_timeout"
STATUS_OTA_CONNECT_FAILED: Final = "ota_connect_failed"
STATUS_OTA_DEVICE_ERROR: Final = "ota_device_error"
STATUS_OTA_PROTOCOL_ERROR: Final = "ota_protocol_error"
STATUS_OTA_TRANSFER_FAILED: Final = "ota_transfer_failed"
STATUS_VERIFICATION_TIMEOUT: Final = "verification_timeout"
STATUS_VERIFICATION_VERSION_MISMATCH: Final = "verification_version_mismatch"
STATUS_VERIFIED: Final = "verified"

ERROR_KEYS: Final = (
    STATUS_DEFERRED_MODE,
    STATUS_DEFERRED_OFFLINE,
    STATUS_PROBE_TIMEOUT,
    STATUS_OFFLINE,
    STATUS_MQTT_UNAVAILABLE,
    STATUS_OTA_ENDPOINT_UNKNOWN,
    STATUS_VERSION_NOT_NEWER,
    STATUS_VERSION_UNKNOWN,
    STATUS_IMAGE_INVALID,
    STATUS_IMAGE_CHANGED,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_IMAGE_TOO_LARGE,
    STATUS_OTA_AUTH_FAILED,
    STATUS_OTA_TIMEOUT,
    STATUS_OTA_CONNECT_FAILED,
    STATUS_OTA_DEVICE_ERROR,
    STATUS_OTA_PROTOCOL_ERROR,
    STATUS_OTA_TRANSFER_FAILED,
    STATUS_VERIFICATION_TIMEOUT,
    STATUS_VERIFICATION_VERSION_MISMATCH,
)
