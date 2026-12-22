# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Tests for retained MQTT discovery and fresh install-time probes."""

import asyncio
import json
from pathlib import Path

import pytest
from fakes import FakeHass, FakeMqttRegistry, node_payload

import custom_components.home_ventilation.mqtt as mqtt_module
from custom_components.home_ventilation.const import (
    STATUS_DEFERRED_MODE,
    STATUS_VERIFICATION_TIMEOUT,
)
from custom_components.home_ventilation.models import (
    FloorConfig,
    InstallationError,
    NodeState,
)
from custom_components.home_ventilation.mqtt import MqttFloorManager


def test_discovery_validation_and_fresh_probes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate nodes, discover unknown floors, and unsubscribe every probe."""

    async def run() -> None:
        registry = FakeMqttRegistry()
        registry.retained["homevent/ground/state/node"] = node_payload()
        registry.retained["homevent/ground/state/mode"] = "OFF"
        registry.retained["homevent/ground/state/online"] = "online"
        registry.retained["homevent/upper/state/node"] = node_payload("upper")
        monkeypatch.setattr(mqtt_module, "async_subscribe", registry.async_subscribe)
        hass = FakeHass(tmp_path)
        changes: list[str] = []
        manager = MqttFloorManager(
            hass,
            {"ground": FloorConfig("ground", "secret")},
            changes.append,
        )
        await manager.async_start()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        current = manager.runtime["ground"]
        assert current.node is not None and current.node.sw_version == "1.0.0"
        assert current.mode == "OFF" and current.online == "online"
        assert [node.floor_id for node in manager.discovered] == ["upper"]
        assert changes
        changes.clear()
        await registry.async_publish("homevent/attic/state/node", node_payload("attic"))
        assert changes == ["attic"]
        assert [node.floor_id for node in manager.discovered] == ["attic", "upper"]

        # A mismatched payload cannot replace valid addressing/version state.
        mismatched = json.loads(node_payload())
        mismatched["floor_id"] = "other"
        await registry.async_publish(
            "homevent/ground/state/node", json.dumps(mismatched)
        )
        assert manager.runtime["ground"].node == current.node

        mode_topic = "homevent/ground/state/mode"
        online_topic = "homevent/ground/state/online"
        before_mode = registry.subscription_count(mode_topic)
        before_online = registry.subscription_count(online_topic)
        await manager.async_probe_install_state("ground")
        assert registry.subscription_count(mode_topic) == before_mode + 1
        assert registry.subscription_count(online_topic) == before_online + 1

        await registry.async_publish(mode_topic, "VENT")
        with pytest.raises(InstallationError) as caught:
            await manager.async_probe_install_state("ground")
        assert caught.value.status == STATUS_DEFERRED_MODE
        await registry.async_publish(online_topic, "offline")
        assert manager.runtime["ground"].endpoint_stale
        await registry.async_publish("homevent/ground/state/node", node_payload())
        assert not manager.runtime["ground"].endpoint_stale
        manager.async_stop()
        assert registry.active_count() == 0

    asyncio.run(run())


def test_version_verification_requires_a_live_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore retained target/wrong replays and live wrong versions until target."""

    async def run() -> None:
        registry = FakeMqttRegistry()
        topic = "homevent/ground/state/node"
        # A retained target replay must not complete verification.
        registry.retained[topic] = node_payload(version="2.0.0")
        monkeypatch.setattr(mqtt_module, "async_subscribe", registry.async_subscribe)
        monkeypatch.setattr(mqtt_module, "VERSION_VERIFY_TIMEOUT_SECONDS", 0.05)
        manager = MqttFloorManager(
            FakeHass(tmp_path),
            {"ground": FloorConfig("ground", "secret")},
            lambda floor_id: None,
        )
        previous = NodeState("ground", "1.0.0", "192.0.2.2", 8266, "host")

        waiting = asyncio.create_task(
            manager.async_wait_for_version("ground", "2.0.0", previous)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not waiting.done()
        await registry.async_publish(topic, node_payload(version="2.0.1"))
        await asyncio.sleep(0)
        assert not waiting.done()  # A live wrong version is not conclusive.
        await registry.async_publish(topic, node_payload(version="2.0.0"))
        node = await waiting
        assert node.sw_version == "2.0.0"

        # A retained wrong-version baseline also cannot fail early or verify.
        waiting = asyncio.create_task(
            manager.async_wait_for_version("ground", "3.0.0", node)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not waiting.done()
        await registry.async_publish(topic, node_payload(version="3.0.0"))
        assert (await waiting).sw_version == "3.0.0"

        with pytest.raises(InstallationError) as caught:
            await manager.async_wait_for_version("ground", "4.0.0", node)
        assert caught.value.status == STATUS_VERIFICATION_TIMEOUT
        manager.async_stop()
        assert registry.active_count() == 0

    asyncio.run(run())


def test_version_verification_subscribes_before_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Install's push callback runs only after the verification subscription."""

    async def run() -> None:
        registry = FakeMqttRegistry()
        topic = "homevent/ground/state/node"
        registry.retained[topic] = node_payload(version="1.0.0")
        monkeypatch.setattr(mqtt_module, "async_subscribe", registry.async_subscribe)
        manager = MqttFloorManager(
            FakeHass(tmp_path),
            {"ground": FloorConfig("ground", "secret")},
            lambda floor_id: None,
        )
        previous = NodeState("ground", "1.0.0", "192.0.2.2", 8266, "host")
        observations: list[int] = []
        push_finished = asyncio.Event()

        async def push() -> None:
            observations.append(registry.subscription_count(topic))
            assert registry.active_count() == 1
            # Even a live target before push completion is not post-flash proof.
            await registry.async_publish(topic, node_payload(version="2.0.0"))
            push_finished.set()

        waiting = asyncio.create_task(
            manager.async_wait_for_version("ground", "2.0.0", previous, push=push)
        )
        await push_finished.wait()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not waiting.done()
        await registry.async_publish(topic, node_payload(version="2.0.0"))
        node = await waiting
        assert node.sw_version == "2.0.0"
        assert observations == [1]
        assert registry.active_count() == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255"]
)
def test_node_rejects_unsafe_address_scopes(address: str) -> None:
    """Reject loopback, unspecified, multicast, and broadcast node endpoints."""
    payload = json.loads(node_payload(ip=address))
    with pytest.raises(ValueError):
        NodeState.from_payload("ground", payload)
