# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
# ruff: noqa: I001
# HA 2026.12 must initialize its voluptuous compatibility alias first.
"""Home Ventilation integration runtime composition and lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .config_flow import validate_floor_id, validate_host, validate_password
from .const import (
    CONF_FLOORS,
    CONF_MANUAL_IMAGE_IDENTITY,
    CONF_OFFLINE,
    CONF_REPOSITORY_URL,
    CONF_USE_MANUAL_IMAGE,
    DEFAULT_OTA_PORT,
    DEFAULT_REPOSITORY_URL,
    DOMAIN,
    STATUS_DEFERRED_OFFLINE,
    STATUS_IMAGE_CHANGED,
    STATUS_IMAGE_INVALID,
    STATUS_OFFLINE,
    STATUS_OTA_ENDPOINT_UNKNOWN,
    STATUS_VERSION_NOT_NEWER,
    STATUS_VERSION_UNKNOWN,
)
from .images import ImageStore, valid_sha256
from .models import (
    FirmwareImage,
    FloorConfig,
    InstallResult,
    InstallationError,
    ReleaseCandidate,
)
from .mqtt import MqttFloorManager
from .ota import ArduinoOTAClient
from .repository import GitHubRepository, RepositoryPoller, parse_repository_url
from .version import is_newer, parse_version

PLATFORMS: list[Platform] = [Platform.UPDATE]


def _image_identity(image: FirmwareImage) -> tuple[str, str, int | None]:
    """Return the complete offered manual-image identity."""
    return image.version, image.sha256, image.generation


def _snapshot_image_identity(
    snapshot: dict[str, Any],
) -> tuple[str, str, int | None] | None:
    """Return a saved manual-image identity, if this snapshot has one."""
    identity = snapshot.get(CONF_MANUAL_IMAGE_IDENTITY)
    if not isinstance(identity, dict):
        return None
    return identity["version"], identity["sha256"], identity["generation"]


def _validated_snapshot(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a complete entry.data snapshot without duplicating it."""
    snapshot = deepcopy(data)
    raw_floors = snapshot.get(CONF_FLOORS, [])
    if not isinstance(raw_floors, list):
        raise ConfigEntryError("Floors must be a list")
    floors: list[FloorConfig] = []
    seen: set[str] = set()
    try:
        for raw in raw_floors:
            if not isinstance(raw, dict):
                raise TypeError("Invalid floor")
            floor = FloorConfig.from_dict(raw)
            validate_floor_id(floor.floor_id)
            validate_password(floor.ota_password)
            if floor.host_override is not None:
                validate_host(floor.host_override)
            if floor.floor_id in seen:
                raise ValueError("Duplicate floor")
            seen.add(floor.floor_id)
            floors.append(floor)
        repository_url = snapshot.get(CONF_REPOSITORY_URL, DEFAULT_REPOSITORY_URL)
        parse_repository_url(repository_url)
        if not isinstance(snapshot.get(CONF_OFFLINE, False), bool):
            raise TypeError("Invalid offline flag")
        if not isinstance(snapshot.get(CONF_USE_MANUAL_IMAGE, False), bool):
            raise TypeError("Invalid manual-image flag")
        identity = snapshot.get(CONF_MANUAL_IMAGE_IDENTITY)
        if identity is not None:
            if not isinstance(identity, dict):
                raise TypeError("Invalid manual-image identity")
            parse_version(identity["version"])
            if not valid_sha256(identity["sha256"]):
                raise ValueError("Invalid manual-image digest")
            generation = identity["generation"]
            if (
                isinstance(generation, bool)
                or not isinstance(generation, int)
                or generation < 1
            ):
                raise TypeError("Invalid manual-image generation")
    except (KeyError, TypeError, ValueError, vol.Invalid) as err:
        raise ConfigEntryError("Invalid Home Ventilation configuration") from err
    snapshot[CONF_FLOORS] = [floor.to_dict() for floor in floors]
    snapshot.setdefault(CONF_OFFLINE, False)
    snapshot.setdefault(CONF_REPOSITORY_URL, DEFAULT_REPOSITORY_URL)
    snapshot.setdefault(CONF_USE_MANUAL_IMAGE, False)
    return snapshot


class IntegrationRuntime:
    """Own MQTT, polling, images, entities, locks, and installation tasks."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, snapshot: dict[str, Any]
    ) -> None:
        """Compose services without starting tasks or subscriptions."""
        self.hass = hass
        self.entry = entry
        self.snapshot = snapshot
        floors = {
            item.floor_id: item
            for item in (FloorConfig.from_dict(raw) for raw in snapshot[CONF_FLOORS])
        }
        self.image_store = ImageStore(hass, Path(hass.config.path("home_ventilation")))
        self.mqtt = MqttFloorManager(hass, floors, self._handle_floor_change)
        self.repository = GitHubRepository(
            async_get_clientsession(hass),
            snapshot[CONF_REPOSITORY_URL],
        )
        self.poller = RepositoryPoller(
            self.repository,
            self._handle_candidate,
            self._handle_repository_status,
        )
        self.repository_status: str | None = None
        self._repository_candidate: ReleaseCandidate | None = None
        self._manual_image: FirmwareImage | None = None
        self._manual_error: str | None = None
        self._entities: dict[str, Any] = {}
        self._install_locks = {floor_id: asyncio.Lock() for floor_id in floors}
        self._install_tasks: set[asyncio.Task[Any]] = set()
        self._reload_pending = False
        self._reload_lock = asyncio.Lock()
        self._reload_task: asyncio.Task[None] | None = None
        self._started = False

    @property
    def offered_image(self) -> FirmwareImage | None:
        """Return the selected source only; manual failure never falls back."""
        if self.snapshot[CONF_USE_MANUAL_IMAGE]:
            return self._manual_image if self._manual_error is None else None
        if self._repository_candidate is None:
            return None
        return self._repository_candidate.image

    @property
    def manual_image_error(self) -> str | None:
        """Return the safe manual-image status key when manual mode is selected."""
        if not self.snapshot[CONF_USE_MANUAL_IMAGE]:
            return None
        return self._manual_error

    async def async_request_reload(self, snapshot: dict[str, Any]) -> None:
        """Reload now, or coalesce one reload after all active installs finish."""
        self._reload_pending = True
        if (
            snapshot.get(CONF_OFFLINE, False)
            or snapshot.get(CONF_USE_MANUAL_IMAGE, False)
            or snapshot.get(CONF_REPOSITORY_URL, DEFAULT_REPOSITORY_URL)
            != self.snapshot[CONF_REPOSITORY_URL]
        ):
            # Stop old-repository contact before deferring; the reloaded runtime
            # alone decides whether and when a replacement poller may start.
            await self.poller.async_set_suspended(True)
        if self._install_tasks:
            return
        await self._async_process_pending_reload()

    def _schedule_pending_reload(self) -> None:
        """Schedule a deferred reload after the last install leaves the runtime."""
        if (
            not self._reload_pending
            or self._install_tasks
            or (self._reload_task is not None and not self._reload_task.done())
        ):
            return
        self._reload_task = self.hass.async_create_task(
            self._async_process_pending_reload(),
            name="home_ventilation deferred reload",
            eager_start=False,
        )

    async def _async_process_pending_reload(self) -> None:
        """Serialize reloads and leave the request pending if an install starts."""
        async with self._reload_lock:
            while self._reload_pending and not self._install_tasks:
                self._reload_pending = False
                await self.hass.config_entries.async_reload(self.entry.entry_id)

    def async_add_entity(self, entity: Any) -> None:
        """Register one floor entity for state and progress updates."""
        self._entities[entity.floor_id] = entity

    def async_remove_entity(self, entity: Any) -> None:
        """Remove a floor entity during platform unload."""
        if self._entities.get(entity.floor_id) is entity:
            self._entities.pop(entity.floor_id, None)

    def _notify_entities(self, floor_id: str | None = None) -> None:
        for entity_floor, entity in list(self._entities.items()):
            if floor_id is None or floor_id == entity_floor:
                entity.handle_runtime_update()

    def _handle_floor_change(self, floor_id: str) -> None:
        domain_data = self.hass.data.setdefault(DOMAIN, {})
        domain_data["discovered"] = [node.floor_id for node in self.mqtt.discovered]
        self._notify_entities(floor_id)

    def _handle_candidate(self, candidate: ReleaseCandidate | None) -> None:
        self._repository_candidate = candidate
        self._notify_entities()

    def _handle_repository_status(self, status: str | None) -> None:
        self.repository_status = status
        self._notify_entities()

    async def async_start(self) -> None:
        """Start subscriptions and the selected repository/manual services."""
        if self._started:
            return
        self._started = True
        try:
            await self._async_reload_manual_image()
            await self.mqtt.async_start()
            self.hass.data.setdefault(DOMAIN, {})["discovered"] = [
                node.floor_id for node in self.mqtt.discovered
            ]
            if self.snapshot[CONF_OFFLINE] or self.snapshot[CONF_USE_MANUAL_IMAGE]:
                await self.poller.async_set_suspended(True)
                if self.snapshot[CONF_OFFLINE]:
                    self.repository_status = STATUS_OFFLINE
            else:
                self.poller.async_start()
        except asyncio.CancelledError:
            await self.async_stop()
            raise
        except Exception:
            await self.async_stop()
            raise

    async def _async_reload_manual_image(self) -> None:
        try:
            image = await self.image_store.async_load()
            saved_identity = _snapshot_image_identity(self.snapshot)
            if (
                image is not None
                and saved_identity is not None
                and _image_identity(image) != saved_identity
            ):
                raise InstallationError(STATUS_IMAGE_CHANGED)
            self._manual_image = image
            self._manual_error = None
        except InstallationError as err:
            self._manual_image = None
            self._manual_error = err.status
        self._notify_entities()

    def _require_manual_identity(
        self, offered_identity: tuple[str, str, int | None]
    ) -> FirmwareImage:
        """Fail if the offered, loaded, and saved manual identities diverge."""
        if self._manual_error is not None:
            raise InstallationError(self._manual_error)
        image = self._manual_image
        if image is None:
            raise InstallationError(STATUS_IMAGE_INVALID)
        saved_identity = _snapshot_image_identity(self.snapshot)
        offered = self.offered_image
        if (
            _image_identity(image) != offered_identity
            or offered is None
            or offered.source != "manual"
            or _image_identity(offered) != offered_identity
            or (saved_identity is not None and saved_identity != offered_identity)
        ):
            raise InstallationError(STATUS_IMAGE_CHANGED)
        return image

    async def async_stop(self) -> None:
        """Cancel tasks, close transports, and unsubscribe everything."""
        self._reload_pending = False
        self.repository.set_enabled(False)
        await self.poller.async_stop()
        self.mqtt.async_stop()
        current = asyncio.current_task()
        reload_task = self._reload_task
        self._reload_task = None
        if (
            reload_task is not None
            and reload_task is not current
            and not reload_task.done()
        ):
            reload_task.cancel()
            await asyncio.gather(reload_task, return_exceptions=True)
        tasks = [task for task in self._install_tasks if task is not current]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._install_tasks.clear()
        self._entities.clear()
        self._started = False

    async def async_install(
        self,
        floor_id: str,
        requested_version: str | None,
        progress: Callable[[int], None],
    ) -> InstallResult:
        """Serialize per floor and perform exactly one user-initiated push."""
        task = asyncio.current_task()
        if task is not None:
            self._install_tasks.add(task)
        try:
            async with self._install_locks[floor_id]:
                return await self._async_install_locked(
                    floor_id, requested_version, progress
                )
        finally:
            if task is not None:
                self._install_tasks.discard(task)
                self._schedule_pending_reload()

    async def _async_install_locked(
        self,
        floor_id: str,
        requested_version: str | None,
        progress: Callable[[int], None],
    ) -> InstallResult:
        # The entry can be committed before its update listener runs. Authorize
        # new work against that latest state while leaving active installs alone.
        latest = self.entry.data
        if self.snapshot[CONF_OFFLINE] or latest.get(CONF_OFFLINE, False):
            raise InstallationError(STATUS_DEFERRED_OFFLINE)
        if (
            latest.get(CONF_USE_MANUAL_IMAGE, False)
            != self.snapshot[CONF_USE_MANUAL_IMAGE]
            or latest.get(CONF_REPOSITORY_URL, DEFAULT_REPOSITORY_URL)
            != self.snapshot[CONF_REPOSITORY_URL]
        ):
            raise InstallationError(STATUS_IMAGE_CHANGED)
        current = self.mqtt.runtime.get(floor_id)
        if current is None:
            raise InstallationError(STATUS_OTA_ENDPOINT_UNKNOWN)

        offered_identity: tuple[str, str, int | None] | None = None
        if self.snapshot[CONF_USE_MANUAL_IMAGE]:
            # Capture what the entity offered before any reload or probe can run.
            offered = self.offered_image
            if offered is None:
                raise InstallationError(self._manual_error or STATUS_IMAGE_INVALID)
            offered_identity = _image_identity(offered)
            await self._async_reload_manual_image()
            image = self._require_manual_identity(offered_identity)
        else:
            candidate = self._repository_candidate
            image = candidate.image if candidate is not None else None
        if image is None:
            raise InstallationError(STATUS_IMAGE_INVALID)
        if requested_version is not None and requested_version != image.version:
            raise InstallationError(STATUS_VERSION_NOT_NEWER)

        # These are new subscriptions, never the cached mode/online values.
        await self.mqtt.async_probe_install_state(floor_id)
        if offered_identity is not None:
            # Rehash again after probes; a replacement must match the offer or
            # fail closed rather than pairing an old offer with new bytes.
            await self._async_reload_manual_image()
            image = self._require_manual_identity(offered_identity)
        data = await self.image_store.async_read_verified(image)

        # Take the node snapshot as late as possible. This both rechecks the
        # version/endpoint and clears staleness on an explicit user retry.
        previous = await self.mqtt.async_probe_node(floor_id)
        fresh = self.mqtt.runtime.get(floor_id)
        config = fresh.config if fresh is not None else current.config
        try:
            parse_version(previous.sw_version)
            if not is_newer(image.version, previous.sw_version):
                raise InstallationError(STATUS_VERSION_NOT_NEWER)
        except ValueError as err:
            raise InstallationError(STATUS_VERSION_UNKNOWN) from err

        if config.host_override:
            # An explicit override always wins over MQTT-derived addressing.
            host = config.host_override
            port = DEFAULT_OTA_PORT
        else:
            host = previous.ip
            port = previous.ota_port
        if offered_identity is not None:
            image = self._require_manual_identity(offered_identity)
        client = ArduinoOTAClient(
            host,
            port,
            config.ota_password,
            data,
            progress,
        )
        # async_wait_for_version subscribes before invoking this one push.
        await self.mqtt.async_wait_for_version(
            floor_id, image.version, previous, push=client.async_upload
        )
        progress(100)
        return InstallResult(floor_id=floor_id, version=image.version)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the singleton runtime and forward only the update platform."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if any(isinstance(value, IntegrationRuntime) for value in domain_data.values()):
        raise ConfigEntryError("Only one Home Ventilation entry is allowed")
    snapshot = _validated_snapshot(dict(entry.data))
    runtime = IntegrationRuntime(hass, entry, snapshot)
    domain_data[entry.entry_id] = runtime
    try:
        await runtime.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except asyncio.CancelledError:
        domain_data.pop(entry.entry_id, None)
        await runtime.async_stop()
        raise
    except ConfigEntryError:
        domain_data.pop(entry.entry_id, None)
        await runtime.async_stop()
        raise
    except Exception as err:
        domain_data.pop(entry.entry_id, None)
        await runtime.async_stop()
        raise ConfigEntryNotReady("Home Ventilation setup failed") from err

    loaded_snapshot = deepcopy(dict(entry.data))

    async def _async_entry_updated(
        hass: HomeAssistant, updated_entry: ConfigEntry
    ) -> None:
        """Reload changed snapshots, deferring and coalescing during installs."""
        nonlocal loaded_snapshot
        if dict(updated_entry.data) == loaded_snapshot:
            return
        loaded_snapshot = deepcopy(dict(updated_entry.data))
        await runtime.async_request_reload(loaded_snapshot)

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload entities, then cancel and remove all runtime references."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False
    domain_data = hass.data.get(DOMAIN, {})
    runtime = domain_data.pop(entry.entry_id, None)
    if isinstance(runtime, IntegrationRuntime):
        await runtime.async_stop()
    domain_data.pop("discovered", None)
    if not domain_data:
        hass.data.pop(DOMAIN, None)
    return True
