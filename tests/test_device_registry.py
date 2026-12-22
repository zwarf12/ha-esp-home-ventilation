# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Real HA registry tests for scoped MQTT device linking and deferred addition."""

import asyncio
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform

from custom_components.home_ventilation.const import DOMAIN
from custom_components.home_ventilation.models import FloorConfig, FloorRuntime
from custom_components.home_ventilation.update import async_setup_entry


def _entry(entry_id: str, domain: str) -> ConfigEntry:
    return ConfigEntry(
        entry_id=entry_id,
        domain=domain,
        title=domain,
        data={},
        options={},
        source="user",
        version=1,
        minor_version=1,
        unique_id=None,
        discovery_keys=MappingProxyType({}),
        subentries_data=(),
    )


class _Entries:
    """Minimal config-entry manager with HA's real ConfigEntry objects."""

    def __init__(self, items: list[ConfigEntry]) -> None:
        self.items = {item.entry_id: item for item in items}

    def async_entries(self, domain: str | None = None) -> list[ConfigEntry]:
        return [
            item
            for item in self.items.values()
            if domain is None or item.domain == domain
        ]

    def async_get_entry(self, entry_id: str) -> ConfigEntry | None:
        return self.items.get(entry_id)

    async def async_wait_initialized(self) -> None:
        return None


class _Runtime:
    def __init__(self) -> None:
        self.mqtt = SimpleNamespace(
            runtime={"ground": FloorRuntime(FloorConfig("ground", "secret"))}
        )
        self.entities: list[Any] = []

    def async_add_entity(self, entity: Any) -> None:
        self.entities.append(entity)

    def async_remove_entity(self, entity: Any) -> None:
        del entity


async def _registry_hass(root: Path) -> tuple[Any, ...]:
    """Build real device/entity registries without on-disk state or full setup."""
    hass = HomeAssistant(str(root))
    mqtt_entry = _entry("mqtt-entry", "mqtt")
    hv_entry = _entry("hv-entry", DOMAIN)
    hass.config_entries = _Entries([mqtt_entry, hv_entry])  # type: ignore[assignment]

    devices = dr.DeviceRegistry(hass)

    async def no_device_data() -> None:
        return None

    with patch.object(devices._store, "async_load", no_device_data):
        await devices.async_load()
    devices.async_schedule_save = lambda: None
    hass.data[dr.DATA_REGISTRY] = devices

    entities = er.EntityRegistry(hass)

    async def no_entity_data() -> None:
        return None

    with patch.object(entities._store, "async_load", no_entity_data):
        await entities.async_load()
    entities.async_schedule_save = lambda: None
    hass.data[er.DATA_REGISTRY] = entities

    platform = object.__new__(EntityPlatform)
    platform.hass = hass
    return hass, mqtt_entry, hv_entry, devices, entities, platform


def _entity_recorder(
    hass: HomeAssistant,
    hv_entry: ConfigEntry,
    entities: er.EntityRegistry,
    platform: EntityPlatform,
    added: list[Any],
) -> Any:
    """Use HA's real device resolution and entity-registry ownership semantics."""
    del hass

    def add(items: list[Any]) -> None:
        for entity in items:
            device = platform._async_get_entity_device(entity, hv_entry.entry_id, None)
            registry_entry = entities.async_get_or_create(
                "update",
                DOMAIN,
                entity.unique_id,
                config_entry=hv_entry,
                device_id=device.id if device is not None else None,
                original_name="Firmware update",
                has_entity_name=True,
            )
            entity.registry_entry = registry_entry
            entity.entity_id = registry_entry.entity_id
            added.append(entity)

    return add


def test_existing_mqtt_device_is_reused_without_a_second_device(
    tmp_path: Path,
) -> None:
    """The real platform/registry path stores the MQTT device ID on addition."""

    async def run() -> None:
        hass, mqtt_entry, hv_entry, devices, entities, platform = await _registry_hass(
            tmp_path
        )
        try:
            mqtt_device = devices.async_get_or_create(
                config_entry_id=mqtt_entry.entry_id,
                identifiers={("mqtt", "homevent_ground")},
                name="MQTT floor",
            )
            runtime = _Runtime()
            hass.data.setdefault(DOMAIN, {})[hv_entry.entry_id] = runtime
            added: list[Any] = []
            await async_setup_entry(
                hass,
                hv_entry,
                _entity_recorder(hass, hv_entry, entities, platform, added),
            )
            assert len(devices.devices) == 1
            assert len(added) == 1
            assert added[0].device_entry == mqtt_device
            assert added[0].device_info is None
            assert added[0].registry_entry.device_id == mqtt_device.id
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_missing_mqtt_device_defers_then_relinks_without_fallback(
    tmp_path: Path,
) -> None:
    """Absent discovery adds nothing; its later device event adds one linked entity."""

    async def run() -> None:
        hass, mqtt_entry, hv_entry, devices, entities, platform = await _registry_hass(
            tmp_path
        )
        try:
            runtime = _Runtime()
            hass.data.setdefault(DOMAIN, {})[hv_entry.entry_id] = runtime
            added: list[Any] = []
            await async_setup_entry(
                hass,
                hv_entry,
                _entity_recorder(hass, hv_entry, entities, platform, added),
            )
            assert len(devices.devices) == 0  # No identifier-based fallback.
            assert added == []

            mqtt_device = devices.async_get_or_create(
                config_entry_id=mqtt_entry.entry_id,
                identifiers={("mqtt", "homevent_ground")},
                name="MQTT floor",
            )
            await hass.async_block_till_done()
            assert len(devices.devices) == 1
            assert len(added) == 1
            assert added[0].device_entry == mqtt_device
            assert added[0].registry_entry.device_id == mqtt_device.id
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())
