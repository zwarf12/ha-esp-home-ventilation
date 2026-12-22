# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Tests for update entity identity, offering, and safe failures."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeEntry, FakeHass
from homeassistant.exceptions import HomeAssistantError

import custom_components.home_ventilation as integration
from custom_components.home_ventilation import IntegrationRuntime
from custom_components.home_ventilation.const import (
    CONF_FLOORS,
    CONF_OFFLINE,
    CONF_REPOSITORY_URL,
    CONF_USE_MANUAL_IMAGE,
    DEFAULT_REPOSITORY_URL,
    DOMAIN,
    STATUS_OTA_AUTH_FAILED,
    STATUS_OTA_TIMEOUT,
    STATUS_VERIFIED,
)
from custom_components.home_ventilation.models import (
    FirmwareImage,
    FloorConfig,
    FloorRuntime,
    InstallationError,
    InstallResult,
    NodeState,
    ReleaseCandidate,
)
from custom_components.home_ventilation.ota import OtaError
from custom_components.home_ventilation.update import HomeVentilationUpdateEntity


class FakeMQTT:
    """Runtime MQTT view used by the entity."""

    def __init__(self, runtime: FloorRuntime) -> None:
        self.runtime = {"ground": runtime}


class FakeRuntime:
    """Install runtime test double."""

    def __init__(self) -> None:
        node = NodeState("ground", "1.0.0", "192.0.2.2", 8266, "homevent-ground")
        self.mqtt = FakeMQTT(FloorRuntime(FloorConfig("ground", "secret"), node=node))
        self.offered_image = FirmwareImage(
            "2.0.0", "a" * 64, 100, "github", data=b"image"
        )
        self.repository_status = None
        self.error: InstallationError | None = None

    def async_add_entity(self, entity: Any) -> None:
        """Accept entity registration."""
        self.entity = entity

    def async_remove_entity(self, entity: Any) -> None:
        """Accept entity removal."""

    async def async_install(
        self, floor_id: str, version: str | None, progress: Any
    ) -> InstallResult:
        """Return success or the configured safe failure."""
        if self.error is not None:
            raise self.error
        progress(100)
        return InstallResult(floor_id, self.offered_image.version)


def test_entity_links_to_exact_mqtt_device_tuple() -> None:
    """Match HA MQTT's namespacing and the firmware object ID exactly."""
    runtime = FakeRuntime()
    entity = HomeVentilationUpdateEntity(runtime, "ground")  # type: ignore[arg-type]
    assert entity.unique_id == "homevent_ground_firmware_update"
    assert entity.device_info["identifiers"] == {("mqtt", "homevent_ground")}
    assert entity.installed_version == "1.0.0"
    assert entity.latest_version == "2.0.0"
    assert entity.supported_features.value == 5

    runtime.mqtt.runtime["ground"] = FloorRuntime(
        FloorConfig("ground", "secret"),
        node=NodeState("ground", "2.0.0", "192.0.2.2", 8266, "homevent-ground"),
    )
    assert entity.latest_version is None


def test_install_failure_is_translated_and_has_no_secrets() -> None:
    """Set safe attributes/state and raise a translated HA error."""

    async def run() -> None:
        runtime = FakeRuntime()
        runtime.error = InstallationError(STATUS_OTA_AUTH_FAILED)
        entity = HomeVentilationUpdateEntity(runtime, "ground")  # type: ignore[arg-type]
        writes: list[bool] = []
        entity._added = True
        entity.async_write_ha_state = lambda: writes.append(True)  # type: ignore[method-assign]
        with pytest.raises(HomeAssistantError) as caught:
            await entity.async_install(None, False)
        assert caught.value.translation_key == STATUS_OTA_AUTH_FAILED
        assert entity.extra_state_attributes["status"] == STATUS_OTA_AUTH_FAILED
        assert "secret" not in repr(entity.extra_state_attributes)
        assert writes
        assert entity.in_progress is False

    asyncio.run(run())


def test_install_success_marks_verified() -> None:
    """Mark verified only after the runtime's post-flash verification returns."""

    async def run() -> None:
        runtime = FakeRuntime()
        entity = HomeVentilationUpdateEntity(runtime, "ground")  # type: ignore[arg-type]
        await entity.async_install(None, False)
        assert entity.extra_state_attributes["status"] == STATUS_VERIFIED
        assert entity.in_progress is False

    asyncio.run(run())


class FakeInstallMQTT(FakeMQTT):
    """Record fresh probes, verification, and stale marking in call order."""

    def __init__(self, runtime: FloorRuntime, events: list[str]) -> None:
        super().__init__(runtime)
        self.events = events
        self.stale: list[str] = []

    async def async_probe_install_state(self, floor_id: str) -> None:
        """Record the two-probe manager boundary."""
        self.events.append("probe")

    async def async_wait_for_version(
        self, floor_id: str, target: str, previous: NodeState
    ) -> NodeState:
        """Record successful post-flash verification."""
        self.events.append("verify")
        return NodeState(
            floor_id, target, previous.ip, previous.ota_port, previous.hostname
        )

    def mark_endpoint_stale(self, floor_id: str) -> None:
        """Record fail-closed endpoint invalidation."""
        self.stale.append(floor_id)


class FakeInstallImages:
    """Record the immediate pre-push reverification boundary."""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def async_read_verified(self, image: FirmwareImage) -> bytes:
        """Return the already verified fake bytes."""
        self.events.append("reverify")
        assert image.data is not None
        return image.data


def _install_runtime(events: list[str]) -> IntegrationRuntime:
    """Build the real runtime around fake MQTT/image/OTA boundaries."""
    runtime = IntegrationRuntime.__new__(IntegrationRuntime)
    runtime.snapshot = {CONF_OFFLINE: False, CONF_USE_MANUAL_IMAGE: False}
    image = FirmwareImage("2.0.0", "a" * 64, 5, "github", data=b"image")
    runtime._repository_candidate = ReleaseCandidate(
        image,
        "v2.0.0",
        "https://github.com/example/project/releases/tag/v2.0.0",
        "v2.0.0",
    )
    runtime._manual_image = None
    runtime._manual_error = None
    node = NodeState("ground", "1.0.0", "192.0.2.2", 8266, "homevent-ground")
    runtime.mqtt = FakeInstallMQTT(  # type: ignore[assignment]
        FloorRuntime(FloorConfig("ground", "secret"), node=node), events
    )
    runtime.image_store = FakeInstallImages(events)  # type: ignore[assignment]
    runtime._install_locks = {"ground": asyncio.Lock()}
    runtime._install_tasks = set()
    runtime._entities = {}
    return runtime


def test_runtime_install_sequence_and_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Probe, reverify, push once, verify; an OTA failure is never retried."""

    async def run() -> None:
        events: list[str] = []
        calls: list[tuple[str, int, int]] = []
        fail = False

        class FakeClient:
            def __init__(
                self, host: str, port: int, password: str, image: bytes, progress: Any
            ) -> None:
                del password, progress
                calls.append((host, port, len(image)))

            async def async_upload(self) -> None:
                events.append("push")
                if fail:
                    raise OtaError(STATUS_OTA_TIMEOUT)

        monkeypatch.setattr(integration, "ArduinoOTAClient", FakeClient)
        runtime = _install_runtime(events)
        result = await runtime.async_install("ground", None, lambda value: None)
        assert result.status == STATUS_VERIFIED
        assert events == ["probe", "reverify", "push", "verify"]
        assert calls == [("192.0.2.2", 8266, 5)]

        events.clear()
        calls.clear()
        fail = True
        runtime = _install_runtime(events)
        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == STATUS_OTA_TIMEOUT
        assert events == ["probe", "reverify", "push"]
        assert len(calls) == 1
        assert runtime.mqtt.stale == ["ground"]  # type: ignore[attr-defined]

    asyncio.run(run())


def test_runtime_serializes_one_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent user actions on one floor never overlap their OTA pushes."""

    async def run() -> None:
        active = 0
        maximum_active = 0
        calls = 0

        class FakeClient:
            def __init__(self, *args: Any) -> None:
                del args

            async def async_upload(self) -> None:
                nonlocal active, maximum_active, calls
                active += 1
                calls += 1
                maximum_active = max(maximum_active, active)
                await asyncio.sleep(0.01)
                active -= 1

        monkeypatch.setattr(integration, "ArduinoOTAClient", FakeClient)
        runtime = _install_runtime([])
        await asyncio.gather(
            runtime.async_install("ground", None, lambda value: None),
            runtime.async_install("ground", None, lambda value: None),
        )
        assert calls == 2
        assert maximum_active == 1

    asyncio.run(run())


def test_entry_listener_reloads_once_per_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore the options-only notification after one complete data save."""

    async def run() -> None:
        class FakeSetupRuntime:
            def __init__(self, hass: Any, entry: Any, snapshot: Any) -> None:
                del hass, entry, snapshot

            async def async_start(self) -> None:
                return None

            async def async_stop(self) -> None:
                return None

        monkeypatch.setattr(integration, "IntegrationRuntime", FakeSetupRuntime)
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        hass = FakeHass(tmp_path, [entry])
        forwards: list[Any] = []

        async def forward(entry_arg: Any, platforms: Any) -> None:
            del entry_arg
            forwards.append(platforms)

        monkeypatch.setattr(
            hass.config_entries, "async_forward_entry_setups", forward, raising=False
        )
        assert await integration.async_setup_entry(hass, entry)
        assert forwards == [integration.PLATFORMS]
        assert integration.PLATFORMS[0].value == "update"
        assert len(entry.update_listeners) == 1

        entry.data = {**entry.data, CONF_OFFLINE: True}
        listener = entry.update_listeners[0]
        await listener(hass, entry)
        await listener(hass, entry)  # Options-only notification with unchanged data.
        assert hass.config_entries.reloads == [entry.entry_id]
        assert entry.entry_id in hass.data[DOMAIN]

    asyncio.run(run())
