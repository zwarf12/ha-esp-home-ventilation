# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Firmware update entities linked to MQTT-created devices."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MQTT_DOMAIN, STATUS_VERIFIED
from .models import InstallationError, mqtt_object_id
from .version import is_newer, parse_version

if TYPE_CHECKING:
    from . import IntegrationRuntime


class HomeVentilationUpdateEntity(UpdateEntity):
    """Offer and install one verified image for one configured floor."""

    _attr_has_entity_name = True
    _attr_translation_key = "firmware_update"
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_entity_category = EntityCategory.CONFIG
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )
    _attr_should_poll = False

    def __init__(self, runtime: IntegrationRuntime, floor_id: str) -> None:
        """Initialize entity identity without exposing the floor password."""
        self.runtime = runtime
        self.floor_id = floor_id
        self._attr_unique_id = f"{mqtt_object_id(floor_id)}_firmware_update"
        # device_entry is assigned by platform setup before entity addition.
        self._attr_in_progress = False
        self._attr_update_percentage: int | None = None
        self._status: str | None = None
        self._added = False
        runtime.async_add_entity(self)

    @property
    def installed_version(self) -> str | None:
        """Return the latest valid strict version from the node topic."""
        current = self.runtime.mqtt.runtime.get(self.floor_id)
        if current is None or current.node is None:
            return None
        try:
            parse_version(current.node.sw_version)
        except ValueError:
            return None
        return current.node.sw_version

    @property
    def latest_version(self) -> str | None:
        """Offer an image only when it is strictly newer than installed."""
        installed = self.installed_version
        image = self.runtime.offered_image
        if installed is None or image is None:
            return None
        try:
            if not is_newer(image.version, installed):
                return None
        except ValueError:
            return None
        return image.version

    @property
    def release_url(self) -> str | None:
        """Return the verified image's release URL, if it has one."""
        image = self.runtime.offered_image
        if image is None or self.latest_version is None:
            return None
        return image.release_url

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose safe status metadata; endpoint_stale is not a retry gate."""
        current = self.runtime.mqtt.runtime.get(self.floor_id)
        image = self.runtime.offered_image
        return {
            "floor_id": self.floor_id,
            "status": self._status,
            "endpoint_stale": current.endpoint_stale if current else True,
            "image_source": image.source if image is not None else None,
            "manual_image_error": self.runtime.manual_image_error,
            "repository_status": self.runtime.repository_status,
        }

    async def async_added_to_hass(self) -> None:
        """Mark the entity ready for runtime state notifications."""
        self._added = True
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        """Stop runtime notifications during deterministic unload."""
        self._added = False
        self.runtime.async_remove_entity(self)
        await super().async_will_remove_from_hass()

    def handle_runtime_update(self) -> None:
        """Write changed MQTT/candidate state when the entity is added."""
        if self._added:
            self.async_write_ha_state()

    def set_progress(self, percentage: int) -> None:
        """Apply OTA progress without treating ack framing as authoritative."""
        self._attr_update_percentage = max(0, min(100, percentage))
        self.handle_runtime_update()

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Run one user-initiated push and translate every failure safely."""
        del backup, kwargs
        self._attr_in_progress = True
        self._attr_update_percentage = 0
        self.handle_runtime_update()
        try:
            result = await self.runtime.async_install(
                self.floor_id, version, self.set_progress
            )
        except InstallationError as err:
            self._status = err.status
            self.handle_runtime_update()
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=err.status,
                translation_placeholders={
                    "floor_id": self.floor_id,
                    "version": version or "unknown",
                },
            ) from err
        except asyncio.CancelledError:
            self.handle_runtime_update()
            raise
        else:
            self._status = result.status or STATUS_VERIFIED
            self.handle_runtime_update()
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            self.handle_runtime_update()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Link entities initially and restore links after MQTT device recreation."""
    runtime: IntegrationRuntime = hass.data[DOMAIN][entry.entry_id]
    pending = set(runtime.mqtt.runtime)
    relink_pending: set[str] = set()
    linked_device_ids: dict[str, str] = {}
    entities: dict[str, HomeVentilationUpdateEntity] = {}
    devices = device_registry.async_get(hass)
    entities_registry = entity_registry.async_get(hass)

    @callback
    def async_sync_device_links(event: Any | None = None) -> None:
        """Add deferred entities and relink floors whose device was removed."""
        if event is not None and event.data["action"] == "remove":
            removed_id = event.data["device_id"]
            for floor_id, linked_id in list(linked_device_ids.items()):
                if linked_id == removed_id:
                    linked_device_ids.pop(floor_id)
                    relink_pending.add(floor_id)
        if not pending and not relink_pending:
            return

        # HA returns active entries in a stable order. Search every one and use
        # the first scoped match so ignored/disabled or multiple active MQTT
        # entries cannot suppress all update entities.
        mqtt_entries = hass.config_entries.async_entries(
            MQTT_DOMAIN, include_ignore=False, include_disabled=False
        )

        def find_device(floor_id: str) -> Any | None:
            for mqtt_entry in mqtt_entries:
                device = devices.async_get_device_by_identifier(
                    (MQTT_DOMAIN, mqtt_object_id(floor_id)), mqtt_entry.entry_id
                )
                if device is not None:
                    return device
            # Never fall back to identifier-based device creation.
            return None

        for floor_id in sorted(pending):
            device = find_device(floor_id)
            if device is None:
                continue
            entity = HomeVentilationUpdateEntity(runtime, floor_id)
            # HA stores this device ID during addition; assigning it later is
            # too late for the initial entity-registry entry.
            entity.device_entry = device
            entities[floor_id] = entity
            linked_device_ids[floor_id] = device.id
            pending.remove(floor_id)
            async_add_entities([entity])

        for floor_id in sorted(relink_pending):
            device = find_device(floor_id)
            if device is None:
                continue
            entity = entities[floor_id]
            entity.device_entry = device
            entity_id = entity.entity_id
            if entity_id is None:
                entity_id = entities_registry.async_get_entity_id(
                    "update", DOMAIN, entity.unique_id
                )
            if entity_id is not None and entities_registry.async_get(entity_id):
                entities_registry.async_update_entity(entity_id, device_id=device.id)
            linked_device_ids[floor_id] = device.id
            relink_pending.remove(floor_id)

    # Keep listening after initial addition so a later delete/recreate can be
    # repaired; entity registry create events alone never restore device_id.
    entry.async_on_unload(
        hass.bus.async_listen(
            device_registry.EVENT_DEVICE_REGISTRY_UPDATED, async_sync_device_links
        )
    )
    async_sync_device_links()
