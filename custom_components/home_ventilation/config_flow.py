# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
# ruff: noqa: I001
# HA 2026.12 must initialize its voluptuous compatibility alias first.
"""Singleton config flow and complete-snapshot options flows."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import ipaddress
from pathlib import Path
import re
from typing import Any
from weakref import WeakKeyDictionary

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

# HA 2026.12 installs its supported voluptuous compatibility alias at import.
import voluptuous as vol

from .const import (
    CONF_FIRMWARE_FILE,
    CONF_FLOOR_ID,
    CONF_FLOORS,
    CONF_HOST_OVERRIDE,
    CONF_MANUAL_IMAGE_IDENTITY,
    CONF_OFFLINE,
    CONF_OTA_PASSWORD,
    CONF_REMOVE_FLOOR,
    CONF_REPOSITORY_URL,
    CONF_SHA256,
    CONF_USE_MANUAL_IMAGE,
    CONF_VERSION,
    DEFAULT_NAME,
    DEFAULT_REPOSITORY_URL,
    DOMAIN,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_IMAGE_INVALID,
)
from .images import ImageStore, valid_sha256
from .models import FloorConfig, InstallationError
from .repository import parse_repository_url
from .version import parse_version

_FLOOR_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")
# Locks are shared by every options-flow instance for an entry on one HA object.
# Weak keys avoid retaining test/HA instances and keep locks off closed loops.
_SNAPSHOT_LOCKS: WeakKeyDictionary[HomeAssistant, dict[str, asyncio.Lock]] = (
    WeakKeyDictionary()
)


def validate_floor_id(value: str) -> str:
    """Validate the firmware-compatible floor identifier."""
    if len(value) > 32 or not _FLOOR_RE.fullmatch(value):
        raise vol.Invalid("invalid_floor_id")
    return value


def validate_password(value: str, *, allow_blank: bool = False) -> str:
    """Validate the firmware's UTF-8 byte length and serial character rules."""
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        encoded = None
    has_forbidden_control = any(
        (ord(character) < 0x20 and character != "\t") or ord(character) == 0x7F
        for character in value
    )
    if (
        encoded is None
        or not 1 <= len(encoded) <= 64
        and not (allow_blank and not encoded)
        or has_forbidden_control
    ):
        # Raise outside the codec handler so its secret-bearing exception is not
        # retained as context on the validation error.
        raise vol.Invalid("invalid_ota_password")
    return value


def validate_host(value: str) -> str:
    """Validate an optional DNS name or strict IPv4 override, without a port."""
    if not value:
        return value
    if len(value) > 253 or not _HOST_RE.fullmatch(value):
        raise vol.Invalid("invalid_host_override")
    labels = value.split(".")
    if any(
        not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
        for label in labels
    ):
        raise vol.Invalid("invalid_host_override")
    try:
        ipaddress.IPv4Address(value)
    except ValueError:
        address = None
    else:
        address = value
    if address is not None:
        return value
    if "." in value and all(
        character.isdigit() or character == "." for character in value
    ):
        # Dotted-numeric input is an IP literal, never a DNS fallback candidate.
        raise vol.Invalid("invalid_host_override")
    return value


def _text(password: bool = False) -> selector.TextSelector:
    return selector.TextSelector(
        selector.TextSelectorConfig(
            type=selector.TextSelectorType.PASSWORD
            if password
            else selector.TextSelectorType.TEXT
        )
    )


def _floor_schema(*, editing: bool) -> vol.Schema:
    """Build a voluptuous + selector floor schema."""
    return vol.Schema(
        {
            vol.Required(CONF_FLOOR_ID): vol.All(_text(), validate_floor_id),
            vol.Optional(CONF_OTA_PASSWORD, default=""): vol.All(
                _text(password=True),
                lambda value: validate_password(value, allow_blank=editing),
            ),
            vol.Optional(CONF_HOST_OVERRIDE, default=""): vol.All(
                _text(), validate_host
            ),
            vol.Optional(CONF_REMOVE_FLOOR, default=False): selector.BooleanSelector(),
        }
    )


def _initial_schema() -> vol.Schema:
    # The initial form always requires a password and never shows removal.
    return vol.Schema(
        {
            vol.Required(CONF_FLOOR_ID): vol.All(_text(), validate_floor_id),
            vol.Required(CONF_OTA_PASSWORD): vol.All(
                _text(password=True), validate_password
            ),
            vol.Optional(CONF_HOST_OVERRIDE, default=""): vol.All(
                _text(), validate_host
            ),
        }
    )


def _settings_schema(snapshot: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_OFFLINE, default=snapshot.get(CONF_OFFLINE, False)
            ): selector.BooleanSelector(),
            vol.Required(
                CONF_REPOSITORY_URL,
                default=snapshot.get(CONF_REPOSITORY_URL, DEFAULT_REPOSITORY_URL),
            ): _text(),
            vol.Required(
                CONF_USE_MANUAL_IMAGE,
                default=snapshot.get(CONF_USE_MANUAL_IMAGE, False),
            ): selector.BooleanSelector(),
        }
    )


def _manual_schema(snapshot: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_FIRMWARE_FILE): selector.FileSelector(
                selector.FileSelectorConfig(accept=".bin")
            ),
            vol.Required(CONF_VERSION): _text(),
            vol.Required(CONF_SHA256): _text(),
            vol.Required(
                CONF_USE_MANUAL_IMAGE,
                default=snapshot.get(CONF_USE_MANUAL_IMAGE, True),
            ): selector.BooleanSelector(),
        }
    )


class HomeVentilationConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create the one integration entry with its first protected floor."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Validate the first floor and create the singleton entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            try:
                floor = FloorConfig(
                    floor_id=user_input[CONF_FLOOR_ID],
                    ota_password=user_input[CONF_OTA_PASSWORD],
                    host_override=user_input.get(CONF_HOST_OVERRIDE) or None,
                )
            except KeyError:
                errors["base"] = STATUS_IMAGE_INVALID
            else:
                data = {
                    CONF_FLOORS: [floor.to_dict()],
                    CONF_OFFLINE: False,
                    CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
                    CONF_USE_MANUAL_IMAGE: False,
                }
                return self.async_create_entry(title=DEFAULT_NAME, data=data)
        return self.async_show_form(
            step_id="user", data_schema=_initial_schema(), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options handler; entry.data remains the only snapshot."""
        del config_entry
        return HomeVentilationOptionsFlow()


class HomeVentilationOptionsFlow(OptionsFlow):
    """Manage floors, repository settings, and manual images atomically."""

    def _snapshot_lock(self) -> asyncio.Lock:
        """Return the lock shared by all complete-snapshot writers for entry."""
        locks = _SNAPSHOT_LOCKS.setdefault(self.hass, {})
        return locks.setdefault(self.config_entry.entry_id, asyncio.Lock())

    def _snapshot(self) -> dict[str, Any]:
        return deepcopy(dict(self.config_entry.data))

    def _save(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Save one complete data snapshot; the sole update listener reloads."""
        self.hass.config_entries.async_update_entry(self.config_entry, data=snapshot)
        # Options stay empty, avoiding a second password copy. The update
        # listener ignores this options-only notification via snapshot comparison.
        return self.async_create_entry(title="", data={})

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Show options sections."""
        del user_input
        return self.async_show_menu(
            step_id="init", menu_options=["floors", "settings", "manual_image"]
        )

    async def async_step_floors(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Add, edit, or remove one floor in a complete entry.data save."""
        errors: dict[str, str] = {}
        async with self._snapshot_lock():
            snapshot = self._snapshot()
            floors = [
                FloorConfig.from_dict(item) for item in snapshot.get(CONF_FLOORS, [])
            ]
            if user_input is not None:
                floor_id = user_input[CONF_FLOOR_ID]
                existing = next(
                    (item for item in floors if item.floor_id == floor_id), None
                )
                try:
                    if user_input.get(CONF_REMOVE_FLOOR, False):
                        if existing is None:
                            raise vol.Invalid("unknown_floor")
                        floors = [item for item in floors if item.floor_id != floor_id]
                    else:
                        password = user_input.get(CONF_OTA_PASSWORD, "")
                        if existing is not None and not password:
                            password = existing.ota_password
                        validate_password(password)
                        replacement = FloorConfig(
                            floor_id=floor_id,
                            ota_password=password,
                            host_override=user_input.get(CONF_HOST_OVERRIDE) or None,
                        )
                        floors = [
                            item for item in floors if item.floor_id != floor_id
                        ] + [replacement]
                    snapshot[CONF_FLOORS] = [item.to_dict() for item in floors]
                    return self._save(snapshot)
                except vol.Invalid as err:
                    field = (
                        CONF_OTA_PASSWORD
                        if str(err) == "invalid_ota_password"
                        else CONF_FLOOR_ID
                    )
                    errors[field] = str(err)
        discovered = self.hass.data.get(DOMAIN, {}).get("discovered", ())
        placeholders = {
            "floors": ", ".join(item.floor_id for item in floors) or "none",
            "discovered": ", ".join(discovered) or "none",
        }
        return self.async_show_form(
            step_id="floors",
            data_schema=_floor_schema(editing=True),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Save integration-wide offline, repository, and source selection."""
        errors: dict[str, str] = {}
        async with self._snapshot_lock():
            snapshot = self._snapshot()
            if user_input is not None:
                try:
                    parse_repository_url(user_input[CONF_REPOSITORY_URL])
                except ValueError:
                    errors[CONF_REPOSITORY_URL] = "invalid_repository_url"
                else:
                    snapshot.update(user_input)
                    return self._save(snapshot)
        return self.async_show_form(
            step_id="settings",
            data_schema=_settings_schema(snapshot),
            errors=errors,
        )

    async def async_step_manual_image(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Validate an uploaded image before replacing the known-good image."""
        errors: dict[str, str] = {}
        async with self._snapshot_lock():
            snapshot = self._snapshot()
            if user_input is not None:
                previous_identity = snapshot.get(CONF_MANUAL_IMAGE_IDENTITY)
                previous_generation = (
                    previous_identity.get("generation", 0)
                    if isinstance(previous_identity, dict)
                    else 0
                )
                if isinstance(previous_generation, bool) or not isinstance(
                    previous_generation, int
                ):
                    previous_generation = 0
                try:
                    parse_version(user_input[CONF_VERSION])
                except (ValueError, KeyError):
                    errors[CONF_VERSION] = STATUS_IMAGE_INVALID
                else:
                    if not valid_sha256(user_input.get(CONF_SHA256)):
                        errors[CONF_SHA256] = STATUS_IMAGE_INVALID
                    else:
                        try:
                            store = ImageStore(
                                self.hass,
                                Path(self.hass.config.path("home_ventilation")),
                            )
                            image = await store.async_consume_upload(
                                user_input[CONF_FIRMWARE_FILE],
                                user_input[CONF_VERSION],
                                user_input[CONF_SHA256],
                                generation=previous_generation + 1,
                            )
                        except InstallationError as err:
                            field = (
                                CONF_SHA256
                                if err.status == STATUS_CHECKSUM_MISMATCH
                                else CONF_FIRMWARE_FILE
                            )
                            errors[field] = err.status
                        except (OSError, RuntimeError, ValueError, KeyError):
                            errors[CONF_FIRMWARE_FILE] = STATUS_IMAGE_INVALID
                        else:
                            snapshot[CONF_USE_MANUAL_IMAGE] = user_input[
                                CONF_USE_MANUAL_IMAGE
                            ]
                            snapshot[CONF_MANUAL_IMAGE_IDENTITY] = {
                                "version": image.version,
                                "sha256": image.sha256,
                                "generation": image.generation,
                            }
                            return self._save(snapshot)
        return self.async_show_form(
            step_id="manual_image",
            data_schema=_manual_schema(snapshot),
            errors=errors,
        )
