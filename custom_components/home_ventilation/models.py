# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Immutable data models used by the integration."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .const import (
    CONF_DISPLAY_NAME,
    CONF_FLOOR_ID,
    CONF_HOST_OVERRIDE,
    CONF_OTA_PASSWORD,
    MQTT_DOMAIN,
)


@dataclass(frozen=True, slots=True)
class FloorConfig:
    """Configuration for one floor; the password is never shown in repr."""

    floor_id: str
    ota_password: str = field(repr=False)
    display_name: str | None = None
    host_override: str | None = None

    def to_dict(self) -> dict[str, str]:
        """Serialize the complete floor configuration for the entry snapshot."""
        result = {
            CONF_FLOOR_ID: self.floor_id,
            CONF_OTA_PASSWORD: self.ota_password,
        }
        if self.display_name:
            result[CONF_DISPLAY_NAME] = self.display_name
        if self.host_override:
            result[CONF_HOST_OVERRIDE] = self.host_override
        return result

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> FloorConfig:
        """Build a floor from an entry snapshot without coercing invalid types."""
        floor_id = value[CONF_FLOOR_ID]
        password = value[CONF_OTA_PASSWORD]
        display_name = value.get(CONF_DISPLAY_NAME) or None
        host_override = value.get(CONF_HOST_OVERRIDE) or None
        if not isinstance(floor_id, str) or not isinstance(password, str):
            raise TypeError("Floor ID and password must be strings")
        if display_name is not None and not isinstance(display_name, str):
            raise TypeError("Display name must be a string")
        if host_override is not None and not isinstance(host_override, str):
            raise TypeError("Host override must be a string")
        return cls(floor_id, password, display_name, host_override)


@dataclass(frozen=True, slots=True)
class NodeState:
    """Valid identity and OTA addressing data from a retained node topic."""

    floor_id: str
    sw_version: str
    ip: str
    ota_port: int
    hostname: str

    @classmethod
    def from_payload(cls, floor_id: str, payload: dict[str, Any]) -> NodeState:
        """Validate and construct node state, raising ValueError if malformed."""
        if payload.get("floor_id") != floor_id:
            raise ValueError("Node floor does not match its topic")
        version = payload.get("sw_version")
        ip = payload.get("ip")
        port = payload.get("ota_port")
        hostname = payload.get("hostname")
        if not isinstance(version, str) or not version:
            raise ValueError("Invalid node version")
        if not isinstance(ip, str):
            raise TypeError("Invalid node address")
        ip = str(ipaddress.IPv4Address(ip))
        if isinstance(port, bool) or not isinstance(port, int):
            raise TypeError("Invalid OTA port type")
        if not 1 <= port <= 65535:
            raise ValueError("Invalid OTA port")
        if (
            not isinstance(hostname, str)
            or not hostname
            or len(hostname) > 253
            or any(character.isspace() for character in hostname)
        ):
            raise ValueError("Invalid OTA hostname")
        return cls(floor_id, version, ip, port, hostname)


@dataclass(frozen=True, slots=True)
class FloorRuntime:
    """A immutable snapshot of configured and discovered floor state."""

    config: FloorConfig
    node: NodeState | None = None
    mode: str | None = None
    online: str | None = None
    endpoint_stale: bool = False


@dataclass(frozen=True, slots=True)
class FirmwareImage:
    """A verified firmware image and its provenance metadata."""

    version: str
    sha256: str
    size: int
    source: str
    path: Path | None = None
    data: bytes | None = field(default=None, repr=False, compare=False)
    original_filename: str | None = None
    uploaded_at: str | None = None
    release_url: str | None = None


@dataclass(frozen=True, slots=True)
class ReleaseCandidate:
    """A fully downloaded and verified GitHub release candidate."""

    image: FirmwareImage
    tag: str
    release_url: str
    name: str


@dataclass(frozen=True, slots=True)
class InstallResult:
    """Successful installation result."""

    floor_id: str
    version: str
    status: str = "verified"


class InstallationError(Exception):
    """A safe, translatable installation failure."""

    def __init__(self, status: str) -> None:
        """Store only a stable status key, never sensitive protocol details."""
        super().__init__(status)
        self.status = status


def mqtt_object_id(floor_id: str) -> str:
    """Return the object identifier used by the firmware."""
    return f"homevent_{floor_id.replace('-', '_')}"


def device_info_for_floor(floor_id: str) -> dict[str, Any]:
    """Link to the device created by HA MQTT discovery.

    HA 2026.12.3 MQTT entity.py device_info_from_specifications namespaces each
    discovery identifier with the MQTT domain. The firmware publishes the bare
    object ID, so the exact registry tuple is ("mqtt", mqtt_object_id(floor_id)).
    """
    # Identifiers only: do not overwrite the friendlier name supplied by MQTT.
    return {"identifiers": {(MQTT_DOMAIN, mqtt_object_id(floor_id))}}
