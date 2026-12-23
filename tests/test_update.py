# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Tests for update entity identity, offering, and safe failures."""

import asyncio
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Self

import pytest
from fakes import FakeConfigEntries, FakeEntry, FakeHass, add_upload, node_payload
from homeassistant.exceptions import HomeAssistantError

import custom_components.home_ventilation as integration
from custom_components.home_ventilation import IntegrationRuntime
from custom_components.home_ventilation.config_flow import HomeVentilationOptionsFlow
from custom_components.home_ventilation.const import (
    CONF_FLOORS,
    CONF_MANUAL_IMAGE_IDENTITY,
    CONF_OFFLINE,
    CONF_REPOSITORY_URL,
    CONF_USE_MANUAL_IMAGE,
    DEFAULT_REPOSITORY_URL,
    DOMAIN,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_DEFERRED_OFFLINE,
    STATUS_IMAGE_CHANGED,
    STATUS_OTA_AUTH_FAILED,
    STATUS_OTA_PROTOCOL_ERROR,
    STATUS_OTA_TIMEOUT,
    STATUS_PROBE_TIMEOUT,
    STATUS_VERIFICATION_VERSION_MISMATCH,
    STATUS_VERIFIED,
    STATUS_VERSION_NOT_NEWER,
)
from custom_components.home_ventilation.images import ImageStore
from custom_components.home_ventilation.models import (
    FirmwareImage,
    FloorConfig,
    FloorRuntime,
    InstallationError,
    InstallResult,
    NodeState,
    ReleaseCandidate,
)
from custom_components.home_ventilation.ota import ArduinoOTAClient, OtaError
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
        self.manual_image_error: str | None = None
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


def test_entity_identity_and_offering() -> None:
    """Leave device creation to scoped platform setup, never entity device_info."""
    runtime = FakeRuntime()
    entity = HomeVentilationUpdateEntity(runtime, "ground")  # type: ignore[arg-type]
    assert entity.unique_id == "homevent_ground_firmware_update"
    assert entity.device_info is None
    assert entity.device_entry is None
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


def test_entity_translates_runtime_password_codec_failure() -> None:
    """Never leak a raw UnicodeEncodeError or its canary through the entity."""

    async def run() -> None:
        canary = "CANARY-entity-\ud800"

        class EncodingRuntime(FakeRuntime):
            async def async_install(
                self, floor_id: str, version: str | None, progress: Any
            ) -> InstallResult:
                del floor_id, version, progress
                client = ArduinoOTAClient("192.0.2.2", 8266, canary, b"image")
                client._authentication_response(
                    b"AUTH 0123456789abcdef0123456789abcdef"
                )
                raise AssertionError("unreachable")

        entity = HomeVentilationUpdateEntity(EncodingRuntime(), "ground")  # type: ignore[arg-type]
        with pytest.raises(HomeAssistantError) as caught:
            await entity.async_install(None, False)
        assert caught.value.translation_key == STATUS_OTA_PROTOCOL_ERROR
        pending = [caught.value]
        seen: set[int] = set()
        while pending:
            error = pending.pop()
            if id(error) in seen:
                continue
            seen.add(id(error))
            assert "CANARY" not in repr(error)
            assert "CANARY" not in repr(error.args)
            pending.extend(
                item
                for item in (error.__cause__, error.__context__)
                if item is not None
            )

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
    """Record fresh probes and verification in call order."""

    def __init__(self, runtime: FloorRuntime, events: list[str]) -> None:
        super().__init__(runtime)
        self.events = events
        self.probe_error: InstallationError | None = None
        self.verification_error: InstallationError | None = None

    async def async_probe_install_state(self, floor_id: str) -> None:
        """Record the two-probe manager boundary."""
        self.events.append("probe")

    async def async_probe_node(self, floor_id: str) -> NodeState:
        """Return the latest fake node and clear staleness like the real probe."""
        self.events.append("node_probe")
        if self.probe_error is not None:
            raise self.probe_error
        current = self.runtime[floor_id]
        assert current.node is not None
        self.runtime[floor_id] = FloorRuntime(
            config=current.config,
            node=current.node,
            mode=current.mode,
            online=current.online,
            endpoint_stale=False,
        )
        return current.node

    async def async_wait_for_version(
        self,
        floor_id: str,
        target: str,
        previous: NodeState,
        *,
        push: Any = None,
    ) -> NodeState:
        """Push through the verification boundary, then succeed or fail safely."""
        if push is not None:
            await push()
        self.events.append("verify")
        if self.verification_error is not None:
            raise self.verification_error
        return NodeState(
            floor_id, target, previous.ip, previous.ota_port, previous.hostname
        )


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
    runtime.snapshot = {
        CONF_OFFLINE: False,
        CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
        CONF_USE_MANUAL_IMAGE: False,
    }
    runtime.entry = FakeEntry(deepcopy(runtime.snapshot))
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
    runtime._reload_pending = False
    runtime._reload_lock = asyncio.Lock()
    runtime._reload_task = None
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
        percentages: list[int] = []
        result = await runtime.async_install("ground", None, percentages.append)
        assert result.status == STATUS_VERIFIED
        assert events == ["probe", "reverify", "node_probe", "push", "verify"]
        assert calls == [("192.0.2.2", 8266, 5)]
        assert percentages == [100]  # Only successful post-flash verification.

        events.clear()
        calls.clear()
        fail = True
        runtime = _install_runtime(events)
        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == STATUS_OTA_TIMEOUT
        assert events == ["probe", "reverify", "node_probe", "push"]
        assert len(calls) == 1
        assert not runtime.mqtt.runtime["ground"].endpoint_stale

    asyncio.run(run())


def test_runtime_uses_fresh_endpoint_and_override_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mid-install node change supplies the endpoint; override always wins."""

    async def run() -> None:
        calls: list[tuple[str, int]] = []

        class FakeClient:
            def __init__(self, host: str, port: int, *args: Any) -> None:
                calls.append((host, port))

            async def async_upload(self) -> None:
                return None

        monkeypatch.setattr(integration, "ArduinoOTAClient", FakeClient)
        runtime = _install_runtime([])
        original_probe = runtime.mqtt.async_probe_install_state

        async def probe_then_replace(floor_id: str) -> None:
            await original_probe(floor_id)
            current = runtime.mqtt.runtime[floor_id]
            runtime.mqtt.runtime[floor_id] = FloorRuntime(
                config=current.config,
                node=NodeState(floor_id, "1.5.0", "192.0.2.99", 9999, "new"),
            )

        runtime.mqtt.async_probe_install_state = probe_then_replace  # type: ignore[method-assign]
        await runtime.async_install("ground", None, lambda value: None)
        assert calls == [("192.0.2.99", 9999)]

        runtime.mqtt.runtime["ground"] = FloorRuntime(
            config=FloorConfig("ground", "secret", host_override="192.0.2.10"),
            node=NodeState("ground", "1.0.0", "203.0.113.99", 9999, "node"),
        )
        runtime.mqtt.async_probe_install_state = original_probe
        await runtime.async_install("ground", None, lambda value: None)
        assert calls[-1] == ("192.0.2.10", 8266)

    asyncio.run(run())


def test_runtime_fresh_probe_rechecks_version_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refuse a downgrade and fail a fresh-probe timeout before any push."""

    async def run() -> None:
        calls = 0

        class FakeClient:
            def __init__(self, *args: Any) -> None:
                nonlocal calls
                calls += 1

            async def async_upload(self) -> None:
                return None

        monkeypatch.setattr(integration, "ArduinoOTAClient", FakeClient)
        runtime = _install_runtime([])
        current = runtime.mqtt.runtime["ground"]
        runtime.mqtt.runtime["ground"] = FloorRuntime(
            config=current.config,
            node=NodeState("ground", "3.0.0", "192.0.2.99", 9999, "new"),
        )
        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == STATUS_VERSION_NOT_NEWER
        assert calls == 0

        runtime = _install_runtime([])
        runtime.mqtt.probe_error = InstallationError(STATUS_PROBE_TIMEOUT)
        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == STATUS_PROBE_TIMEOUT
        assert calls == 0

    asyncio.run(run())


def test_transient_failure_retry_and_verification_do_not_poison_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh probe permits immediate retry; verification preserves addressing."""

    async def run() -> None:
        calls = 0

        class FakeClient:
            def __init__(self, *args: Any) -> None:
                pass

            async def async_upload(self) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OtaError(STATUS_OTA_TIMEOUT)

        monkeypatch.setattr(integration, "ArduinoOTAClient", FakeClient)
        runtime = _install_runtime([])
        with pytest.raises(InstallationError):
            await runtime.async_install("ground", None, lambda value: None)
        current = runtime.mqtt.runtime["ground"]
        runtime.mqtt.runtime["ground"] = FloorRuntime(
            config=current.config, node=current.node, endpoint_stale=True
        )
        await runtime.async_install("ground", None, lambda value: None)
        assert calls == 2
        assert not runtime.mqtt.runtime["ground"].endpoint_stale

        runtime.mqtt.verification_error = InstallationError(
            STATUS_VERIFICATION_VERSION_MISMATCH
        )
        with pytest.raises(InstallationError):
            await runtime.async_install("ground", None, lambda value: None)
        assert not runtime.mqtt.runtime["ground"].endpoint_stale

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


def test_manual_replace_changes_offer_and_install_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replace while enabled updates the offer; stale offers fail before push."""

    async def run() -> None:
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        hass = FakeHass(tmp_path, [entry])

        async def upload(file_id: str, data: bytes, version: str) -> None:
            flow = HomeVentilationOptionsFlow()
            flow.hass = hass
            flow.handler = entry.entry_id
            flow.flow_id = f"options-{file_id}"
            flow.context = {"source": "options"}
            add_upload(hass, file_id, data, f"{file_id}.bin")
            result = await flow.async_step_manual_image(
                {
                    "firmware_file": file_id,
                    "version": version,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "use_manual_image": True,
                }
            )
            assert result["type"].value == "create_entry"

        old = b"old-image"
        new = b"new-image"
        await upload("old", old, "2.0.0")
        first_identity = deepcopy(entry.data[CONF_MANUAL_IMAGE_IDENTITY])
        runtime = IntegrationRuntime.__new__(IntegrationRuntime)
        runtime.snapshot = deepcopy(entry.data)
        runtime.entry = entry
        runtime.image_store = ImageStore(hass, tmp_path / "home_ventilation")
        runtime._manual_image = None
        runtime._manual_error = None
        runtime._repository_candidate = None
        runtime._entities = {}
        runtime._install_locks = {"ground": asyncio.Lock()}
        runtime._install_tasks = set()
        runtime._reload_pending = False
        runtime._reload_lock = asyncio.Lock()
        runtime._reload_task = None
        node = NodeState("ground", "1.0.0", "192.0.2.2", 8266, "host")
        runtime.mqtt = FakeMQTT(
            FloorRuntime(FloorConfig("ground", "secret"), node=node)
        )  # type: ignore[assignment]
        await runtime._async_reload_manual_image()
        entity = HomeVentilationUpdateEntity(runtime, "ground")
        assert entity.latest_version == "2.0.0"

        before_replace = deepcopy(entry.data)
        await upload("new", new, "3.0.0")
        assert entry.data != before_replace
        assert entry.data[CONF_MANUAL_IMAGE_IDENTITY]["generation"] == 2
        assert entry.data[CONF_MANUAL_IMAGE_IDENTITY] != first_identity
        assert len(hass.config_entries.updates) == 2  # One save per upload.
        runtime.snapshot = deepcopy(entry.data)
        await runtime._async_reload_manual_image()  # The single entry reload.
        assert entity.latest_version == "3.0.0"

        events: list[str] = []
        runtime.mqtt = FakeInstallMQTT(runtime.mqtt.runtime["ground"], events)  # type: ignore[assignment]
        pushed: list[bytes] = []

        class FakeClient:
            def __init__(
                self, host: str, port: int, password: str, data: bytes, progress: Any
            ) -> None:
                del host, port, password, progress
                self.data = data

            async def async_upload(self) -> None:
                pushed.append(self.data)

        monkeypatch.setattr(integration, "ArduinoOTAClient", FakeClient)
        result = await runtime.async_install("ground", None, lambda value: None)
        assert result.version == "3.0.0"
        assert pushed == [new]

        # Simulate an old offered object surviving a replacement. The install
        # reload detects the identity mismatch even when requested_version=None.
        runtime._manual_image = FirmwareImage(
            "2.0.0",
            hashlib.sha256(old).hexdigest(),
            len(old),
            "manual",
            path=runtime.image_store.image_path,
            generation=1,
        )
        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == STATUS_IMAGE_CHANGED
        assert pushed == [new]

        # Even an identical re-upload advances the generation and snapshot.
        before_identical = deepcopy(entry.data)
        await upload("identical", new, "3.0.0")
        assert entry.data != before_identical
        assert entry.data[CONF_MANUAL_IMAGE_IDENTITY]["generation"] == 3

    asyncio.run(run())


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("checksum", STATUS_CHECKSUM_MISMATCH),
        ("identity", STATUS_IMAGE_CHANGED),
    ],
)
def test_manual_startup_error_is_visible_without_an_offer(
    failure: str,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose safe startup load/identity errors and preserve them on install."""

    async def run() -> None:
        data = b"manual-image"
        digest = hashlib.sha256(data).hexdigest()
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
                CONF_USE_MANUAL_IMAGE: True,
                CONF_MANUAL_IMAGE_IDENTITY: {
                    "version": "2.0.0",
                    "sha256": digest,
                    "generation": 1,
                },
            }
        )
        hass = FakeHass(tmp_path, [entry])
        add_upload(hass, "manual", data, "manual.bin")
        store = ImageStore(hass, tmp_path / "home_ventilation")
        await store.async_consume_upload("manual", "2.0.0", digest, generation=1)
        if failure == "checksum":
            store.image_path.write_bytes(b"corrupt")
        else:
            entry.data[CONF_MANUAL_IMAGE_IDENTITY]["sha256"] = "0" * 64

        monkeypatch.setattr(integration, "async_get_clientsession", lambda hass: None)
        runtime = IntegrationRuntime(hass, entry, deepcopy(entry.data))
        current = runtime.mqtt.runtime["ground"]
        runtime.mqtt.runtime["ground"] = FloorRuntime(
            config=current.config,
            node=NodeState.from_payload("ground", json.loads(node_payload())),
        )

        async def no_op(*args: Any, **kwargs: Any) -> None:
            del args, kwargs

        monkeypatch.setattr(runtime.mqtt, "async_start", no_op)
        monkeypatch.setattr(runtime.poller, "async_set_suspended", no_op)
        await runtime.async_start()
        entity = HomeVentilationUpdateEntity(runtime, "ground")
        assert runtime.offered_image is None
        assert entity.installed_version == "1.0.0"
        assert entity.latest_version is None
        assert entity.extra_state_attributes["manual_image_error"] == expected
        assert entity.extra_state_attributes["image_source"] is None

        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == expected

    asyncio.run(run())


def test_concurrent_manual_uploads_cannot_save_in_reverse_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second upload cannot overtake the first flow's snapshot save."""

    async def run() -> None:
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        hass = FakeHass(tmp_path, [entry])

        def make_flow(flow_id: str) -> HomeVentilationOptionsFlow:
            flow = HomeVentilationOptionsFlow()
            flow.hass = hass
            flow.handler = entry.entry_id
            flow.flow_id = flow_id
            flow.context = {"source": "options"}
            return flow

        first_data = b"first-image"
        second_data = b"second-image"
        add_upload(hass, "first", first_data, "first.bin")
        add_upload(hass, "second", second_data, "second.bin")
        original_consume = ImageStore.async_consume_upload
        first_disk_written = asyncio.Event()
        release_first = asyncio.Event()
        second_attempted = asyncio.Event()
        write_order: list[str] = []

        async def controlled_consume(
            self: ImageStore,
            file_id: str,
            version: str,
            expected_sha256: str,
            use_manual_image: bool = True,
            *,
            generation: int | None = None,
        ) -> FirmwareImage:
            if version == "3.0.0":
                second_attempted.set()
            image = await original_consume(
                self,
                file_id,
                version,
                expected_sha256,
                use_manual_image,
                generation=generation,
            )
            write_order.append(version)
            if version == "2.0.0":
                first_disk_written.set()
                await release_first.wait()
            return image

        monkeypatch.setattr(ImageStore, "async_consume_upload", controlled_consume)
        first_task = asyncio.create_task(
            make_flow("manual-first").async_step_manual_image(
                {
                    "firmware_file": "first",
                    "version": "2.0.0",
                    "sha256": hashlib.sha256(first_data).hexdigest(),
                    "use_manual_image": True,
                }
            )
        )
        await first_disk_written.wait()
        second_task = asyncio.create_task(
            make_flow("manual-second").async_step_manual_image(
                {
                    "firmware_file": "second",
                    "version": "3.0.0",
                    "sha256": hashlib.sha256(second_data).hexdigest(),
                    "use_manual_image": True,
                }
            )
        )
        await asyncio.sleep(0)
        assert not second_attempted.is_set()
        assert not second_task.done()

        release_first.set()
        results = await asyncio.gather(first_task, second_task)
        assert all(result["type"].value == "create_entry" for result in results)
        assert write_order == ["2.0.0", "3.0.0"]
        stored = await ImageStore(hass, tmp_path / "home_ventilation").async_load()
        assert stored is not None
        assert entry.data[CONF_MANUAL_IMAGE_IDENTITY] == {
            "version": stored.version,
            "sha256": stored.sha256,
            "generation": stored.generation,
        }
        assert stored.version == "3.0.0"
        assert stored.generation == 2

    asyncio.run(run())


def test_manual_upload_and_settings_save_preserve_unrelated_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A paused manual snapshot cannot overwrite a concurrent settings save."""

    async def run() -> None:
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        hass = FakeHass(tmp_path, [entry])

        def make_flow(flow_id: str) -> HomeVentilationOptionsFlow:
            flow = HomeVentilationOptionsFlow()
            flow.hass = hass
            flow.handler = entry.entry_id
            flow.flow_id = flow_id
            flow.context = {"source": "options"}
            return flow

        data = b"manual-image"
        add_upload(hass, "manual", data, "manual.bin")
        original_consume = ImageStore.async_consume_upload
        upload_started = asyncio.Event()
        release_upload = asyncio.Event()

        async def controlled_consume(
            self: ImageStore,
            file_id: str,
            version: str,
            expected_sha256: str,
            use_manual_image: bool = True,
            *,
            generation: int | None = None,
        ) -> FirmwareImage:
            upload_started.set()
            await release_upload.wait()
            return await original_consume(
                self,
                file_id,
                version,
                expected_sha256,
                use_manual_image,
                generation=generation,
            )

        monkeypatch.setattr(ImageStore, "async_consume_upload", controlled_consume)
        manual_task = asyncio.create_task(
            make_flow("manual").async_step_manual_image(
                {
                    "firmware_file": "manual",
                    "version": "2.0.0",
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "use_manual_image": True,
                }
            )
        )
        await upload_started.wait()
        settings_task = asyncio.create_task(
            make_flow("settings").async_step_settings(
                {
                    CONF_OFFLINE: True,
                    CONF_REPOSITORY_URL: "https://github.com/example/project",
                    CONF_USE_MANUAL_IMAGE: True,
                }
            )
        )
        await asyncio.sleep(0)
        assert not settings_task.done()
        assert entry.data[CONF_OFFLINE] is False

        release_upload.set()
        results = await asyncio.gather(manual_task, settings_task)
        assert all(result["type"].value == "create_entry" for result in results)
        assert entry.data[CONF_OFFLINE] is True
        assert entry.data[CONF_REPOSITORY_URL] == "https://github.com/example/project"
        stored = await ImageStore(hass, tmp_path / "home_ventilation").async_load()
        assert stored is not None
        assert entry.data[CONF_MANUAL_IMAGE_IDENTITY] == {
            "version": stored.version,
            "sha256": stored.sha256,
            "generation": stored.generation,
        }

    asyncio.run(run())


def test_entry_listener_reloads_once_per_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore the options-only notification after one complete data save."""

    async def run() -> None:
        class FakeSetupRuntime:
            def __init__(self, hass: Any, entry: Any, snapshot: Any) -> None:
                del snapshot
                self.hass = hass
                self.entry = entry

            async def async_start(self) -> None:
                return None

            async def async_stop(self) -> None:
                return None

            async def async_request_reload(self, snapshot: Any) -> None:
                del snapshot
                await self.hass.config_entries.async_reload(self.entry.entry_id)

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


class BlockingRepositoryResponse:
    """Hold repository HTTP open until released or cancelled."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.status = 404
        self.headers: dict[str, str] = {}
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def __aenter__(self) -> Self:
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self

    async def __aexit__(self, *args: object) -> None:
        del args


class BlockingRepositorySession:
    """Record every request and block each response in its context manager."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.responses: list[BlockingRepositoryResponse] = []

    def get(self, url: str, **kwargs: Any) -> BlockingRepositoryResponse:
        del kwargs
        self.requests.append(url)
        response = BlockingRepositoryResponse(url)
        self.responses.append(response)
        return response


class ReloadMQTT:
    """Two-probe MQTT fake with controllable OTA pushes."""

    def __init__(
        self, hass: Any, floors: dict[str, FloorConfig], callback: Any
    ) -> None:
        del hass, callback
        self.discovered: list[Any] = []
        self.runtime = {
            floor_id: FloorRuntime(
                config=config,
                node=NodeState.from_payload(
                    floor_id,
                    json.loads(node_payload(floor_id, port=8266 + index)),
                ),
            )
            for index, (floor_id, config) in enumerate(floors.items())
        }

    async def async_start(self) -> None:
        return None

    def async_stop(self) -> None:
        return None

    async def async_probe_install_state(self, floor_id: str) -> None:
        del floor_id

    async def async_probe_node(self, floor_id: str) -> NodeState:
        node = self.runtime[floor_id].node
        assert node is not None
        return node

    async def async_wait_for_version(
        self,
        floor_id: str,
        target: str,
        previous: NodeState,
        *,
        push: Any = None,
    ) -> NodeState:
        if push is not None:
            await push()
        return NodeState(
            floor_id, target, previous.ip, previous.ota_port, previous.hostname
        )


class NotifyingConfigEntries(FakeConfigEntries):
    """Schedule real entry listeners like HA's async_update_entry."""

    def __init__(self, hass: FakeHass, entries: list[FakeEntry]) -> None:
        super().__init__(entries)
        self.hass = hass
        self.listener_tasks: list[asyncio.Task[Any]] = []

    def async_update_entry(
        self,
        entry: FakeEntry,
        *,
        data: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> bool:
        changed = super().async_update_entry(entry, data=data, options=options)
        if changed:
            for listener in list(entry.update_listeners):
                self.listener_tasks.append(
                    self.hass.async_create_task(
                        listener(self.hass, entry),
                        name="config entry update listener",
                        eager_start=True,
                    )
                )
        return changed

    async def async_drain_listeners(self) -> None:
        """Wait until all currently scheduled entry listeners finish."""
        while self.listener_tasks:
            tasks = self.listener_tasks
            self.listener_tasks = []
            await asyncio.gather(*tasks)


class ControlledOTAClient:
    """Block one identified floor's upload without cancelling it on saves."""

    def __init__(self, owner: Any, floor_id: str) -> None:
        self.owner = owner
        self.floor_id = floor_id

    async def async_upload(self) -> None:
        self.owner.pushes.append(self.floor_id)
        self.owner.started[self.floor_id].set()
        await self.owner.release[self.floor_id].wait()


class ControlledOTA:
    """Construct blocking clients and record every actual OTA push."""

    def __init__(self, floor_ids: tuple[str, ...]) -> None:
        self.floor_ids = floor_ids
        self.started = {floor_id: asyncio.Event() for floor_id in floor_ids}
        self.release = {floor_id: asyncio.Event() for floor_id in floor_ids}
        self.pushes: list[str] = []

    def client(self, host: str, port: int, *args: Any) -> ControlledOTAClient:
        del host, args
        index = port - 8266
        return ControlledOTAClient(self, self.floor_ids[index])


async def _wait_for_condition(predicate: Any) -> None:
    """Advance the event loop until a deterministic fake state is visible."""
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")


async def _setup_reload_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    floor_ids: tuple[str, ...] = ("ground", "upper"),
) -> tuple[
    FakeHass,
    NotifyingConfigEntries,
    FakeEntry,
    IntegrationRuntime,
    BlockingRepositorySession,
]:
    """Set up the real listener/runtime/poller around controlled HTTP and MQTT."""
    entry = FakeEntry(
        {
            CONF_FLOORS: [
                {"floor_id": floor_id, "ota_password": "secret"}
                for floor_id in floor_ids
            ],
            CONF_OFFLINE: False,
            CONF_REPOSITORY_URL: DEFAULT_REPOSITORY_URL,
            CONF_USE_MANUAL_IMAGE: False,
        }
    )
    hass = FakeHass(tmp_path, [entry])
    manager = NotifyingConfigEntries(hass, [entry])
    hass.config_entries = manager
    session = BlockingRepositorySession()
    monkeypatch.setattr(integration, "async_get_clientsession", lambda hass: session)
    monkeypatch.setattr(integration, "MqttFloorManager", ReloadMQTT)

    async def forward(entry_arg: Any, platforms: Any) -> None:
        del entry_arg, platforms

    monkeypatch.setattr(manager, "async_forward_entry_setups", forward, raising=False)
    assert await integration.async_setup_entry(hass, entry)
    runtime = hass.data[DOMAIN][entry.entry_id]

    async def fast_sleep(delay: float) -> None:
        del delay
        await asyncio.sleep(0)

    runtime.poller._sleep = fast_sleep
    await _wait_for_condition(lambda: bool(session.responses))
    await asyncio.wait_for(session.responses[0].entered.wait(), timeout=1)
    image = FirmwareImage("2.0.0", "a" * 64, 5, "github", data=b"image")
    runtime._repository_candidate = ReleaseCandidate(
        image,
        "v2.0.0",
        "https://github.com/zwarf12/ha-esp-home-ventilation/releases/tag/v2.0.0",
        "v2.0.0",
    )
    runtime.image_store = FakeInstallImages([])  # type: ignore[assignment]
    return hass, manager, entry, runtime, session


async def _save_reload_settings(
    hass: FakeHass,
    manager: NotifyingConfigEntries,
    entry: FakeEntry,
    flow_id: str,
    *,
    offline: bool,
    repository_url: str,
    manual: bool,
) -> None:
    """Save through the real options flow and finish its scheduled listener."""
    flow = HomeVentilationOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    flow.flow_id = flow_id
    flow.context = {"source": "options"}
    result = await flow.async_step_settings(
        {
            CONF_OFFLINE: offline,
            CONF_REPOSITORY_URL: repository_url,
            CONF_USE_MANUAL_IMAGE: manual,
        }
    )
    assert result["type"].value == "create_entry"
    await manager.async_drain_listeners()


def test_entry_listener_defers_and_coalesces_reload_during_two_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Urgent saves stop HTTP, preserve OTAs, and coalesce one latest reload."""

    async def run() -> None:
        hass, manager, entry, runtime, session = await _setup_reload_runtime(
            tmp_path, monkeypatch
        )
        ota = ControlledOTA(("ground", "upper"))
        monkeypatch.setattr(integration, "ArduinoOTAClient", ota.client)
        installs = [
            asyncio.create_task(
                runtime.async_install(floor_id, None, lambda value: None)
            )
            for floor_id in ("ground", "upper")
        ]
        await asyncio.gather(*(event.wait() for event in ota.started.values()))
        assert len(runtime._install_tasks) == 2
        poller_task = runtime.poller._task
        assert poller_task is not None and not poller_task.done()
        first_response = session.responses[0]
        new_url = "https://github.com/example/project"

        await _save_reload_settings(
            hass,
            manager,
            entry,
            "offline",
            offline=True,
            repository_url=DEFAULT_REPOSITORY_URL,
            manual=False,
        )
        assert not runtime.repository.enabled
        assert runtime.poller._suspended
        assert runtime.poller._task is None
        assert poller_task.done()
        assert first_response.cancelled
        assert runtime._repository_candidate is None
        assert runtime.offered_image is None
        assert runtime.snapshot[CONF_OFFLINE] is False

        await _save_reload_settings(
            hass,
            manager,
            entry,
            "repository",
            offline=True,
            repository_url=new_url,
            manual=False,
        )
        await entry.update_listeners[0](hass, entry)  # Identical data: no-op.
        assert manager.reloads == []
        assert all(not task.done() and not task.cancelled() for task in installs)
        assert runtime._reload_pending

        # Releasing the old response and attempting to wake the suspended poller
        # cannot produce another request or a replacement poller before reload.
        request_count = len(session.requests)
        first_response.release.set()
        runtime.poller.async_start()
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(session.requests) == request_count
        assert runtime.poller._task is None

        original_reload = manager.async_reload
        new_runtimes: list[IntegrationRuntime] = []

        async def reload_latest(entry_id: str) -> bool:
            await original_reload(entry_id)
            new_runtime = IntegrationRuntime(
                hass, entry, integration._validated_snapshot(dict(entry.data))
            )
            new_runtimes.append(new_runtime)
            hass.data[DOMAIN][entry_id] = new_runtime
            return True

        monkeypatch.setattr(manager, "async_reload", reload_latest)
        ota.release["ground"].set()
        assert (await installs[0]).status == STATUS_VERIFIED
        for _ in range(5):
            await asyncio.sleep(0)
        assert manager.reloads == []
        assert not installs[1].done()

        ota.release["upper"].set()
        assert (await installs[1]).status == STATUS_VERIFIED
        await _wait_for_condition(lambda: bool(manager.reloads))
        for _ in range(3):
            await asyncio.sleep(0)
        assert manager.reloads == [entry.entry_id]
        assert len(new_runtimes) == 1
        assert new_runtimes[0].snapshot[CONF_OFFLINE] is True
        assert new_runtimes[0].snapshot[CONF_REPOSITORY_URL] == new_url
        assert runtime.snapshot[CONF_OFFLINE] is False
        assert runtime.snapshot[CONF_REPOSITORY_URL] == DEFAULT_REPOSITORY_URL
        assert hass.task_eager_starts.count(False) == 1
        assert not runtime._reload_pending
        assert not runtime._install_tasks

    asyncio.run(run())


def test_offline_rejects_new_and_queued_installs_but_active_ota_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Latest offline state fails closed without stranding tracked tasks."""

    async def run() -> None:
        hass, manager, entry, runtime, session = await _setup_reload_runtime(
            tmp_path, monkeypatch
        )
        ota = ControlledOTA(("ground", "upper"))
        monkeypatch.setattr(integration, "ArduinoOTAClient", ota.client)
        active = asyncio.create_task(
            runtime.async_install("ground", None, lambda value: None)
        )
        await ota.started["ground"].wait()
        await _save_reload_settings(
            hass,
            manager,
            entry,
            "offline",
            offline=True,
            repository_url=DEFAULT_REPOSITORY_URL,
            manual=False,
        )
        assert session.responses[0].cancelled

        upper = asyncio.create_task(
            runtime.async_install("upper", None, lambda value: None)
        )
        with pytest.raises(InstallationError) as caught:
            await upper
        assert caught.value.status == STATUS_DEFERRED_OFFLINE
        assert len(runtime._install_tasks) == 1

        queued = asyncio.create_task(
            runtime.async_install("ground", None, lambda value: None)
        )
        await _wait_for_condition(lambda: len(runtime._install_tasks) == 2)
        assert not queued.done()
        assert ota.pushes == ["ground"]

        ota.release["ground"].set()
        assert (await active).status == STATUS_VERIFIED
        with pytest.raises(InstallationError) as caught:
            await queued
        assert caught.value.status == STATUS_DEFERRED_OFFLINE
        await _wait_for_condition(lambda: bool(manager.reloads))
        assert manager.reloads == [entry.entry_id]
        assert ota.pushes == ["ground"]
        assert not runtime._install_tasks

    asyncio.run(run())


@pytest.mark.parametrize(
    ("repository_url", "manual"),
    [
        ("https://github.com/example/project", False),
        (DEFAULT_REPOSITORY_URL, True),
    ],
    ids=("repository-url", "manual-source"),
)
def test_source_changes_suspend_old_repository_and_reject_new_installs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository_url: str,
    manual: bool,
) -> None:
    """URL and manual-source saves invalidate old contact and candidates."""

    async def run() -> None:
        hass, manager, entry, runtime, session = await _setup_reload_runtime(
            tmp_path, monkeypatch
        )
        ota = ControlledOTA(("ground", "upper"))
        monkeypatch.setattr(integration, "ArduinoOTAClient", ota.client)
        active = asyncio.create_task(
            runtime.async_install("ground", None, lambda value: None)
        )
        await ota.started["ground"].wait()
        poller_task = runtime.poller._task
        assert poller_task is not None

        await _save_reload_settings(
            hass,
            manager,
            entry,
            "source",
            offline=False,
            repository_url=repository_url,
            manual=manual,
        )
        assert not runtime.repository.enabled
        assert runtime.poller._suspended
        assert runtime.poller._task is None
        assert poller_task.done()
        assert session.responses[0].cancelled
        assert runtime._repository_candidate is None
        assert runtime.snapshot[CONF_REPOSITORY_URL] == DEFAULT_REPOSITORY_URL
        assert runtime.snapshot[CONF_USE_MANUAL_IMAGE] is False

        request_count = len(session.requests)
        session.responses[0].release.set()
        runtime.poller.async_start()
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(session.requests) == request_count

        new_install = asyncio.create_task(
            runtime.async_install("upper", None, lambda value: None)
        )
        with pytest.raises(InstallationError) as caught:
            await new_install
        assert caught.value.status == STATUS_IMAGE_CHANGED
        assert ota.pushes == ["ground"]
        assert not active.done()

        ota.release["ground"].set()
        assert (await active).status == STATUS_VERIFIED
        await _wait_for_condition(lambda: bool(manager.reloads))
        assert manager.reloads == [entry.entry_id]
        assert entry.data[CONF_REPOSITORY_URL] == repository_url
        assert entry.data[CONF_USE_MANUAL_IMAGE] is manual
        assert ota.pushes == ["ground"]
        assert not runtime._install_tasks

    asyncio.run(run())


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({CONF_OFFLINE: True}, STATUS_DEFERRED_OFFLINE),
        (
            {CONF_REPOSITORY_URL: "https://github.com/example/project"},
            STATUS_IMAGE_CHANGED,
        ),
        ({CONF_USE_MANUAL_IMAGE: True}, STATUS_IMAGE_CHANGED),
    ],
    ids=("offline", "repository-url", "manual-source"),
)
def test_install_authorization_uses_latest_entry_before_listener(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, Any],
    expected: str,
) -> None:
    """A committed save blocks authorization even before its listener runs."""

    async def run() -> None:
        hass, manager, entry, runtime, session = await _setup_reload_runtime(
            tmp_path, monkeypatch, ("ground",)
        )
        ota = ControlledOTA(("ground",))
        monkeypatch.setattr(integration, "ArduinoOTAClient", ota.client)
        entry.data = {**entry.data, **changes}

        with pytest.raises(InstallationError) as caught:
            await runtime.async_install("ground", None, lambda value: None)
        assert caught.value.status == expected
        assert ota.pushes == []
        assert not runtime._install_tasks
        assert runtime.repository.enabled
        assert not runtime.poller._suspended

        await entry.update_listeners[0](hass, entry)
        assert runtime.poller._suspended
        assert session.responses[0].cancelled
        assert manager.reloads == [entry.entry_id]

    asyncio.run(run())
