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
    STATUS_VERIFICATION_VERSION_MISMATCH,
)
from custom_components.home_ventilation.models import FloorConfig, InstallationError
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


def test_version_verification_ignores_old_retained_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require a changed node message and reject a changed wrong version."""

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
        await manager.async_start()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        previous = manager.runtime["ground"].node
        assert previous is not None

        waiting = asyncio.create_task(
            manager.async_wait_for_version("ground", "2.0.0", previous)
        )
        await asyncio.sleep(0)
        await registry.async_publish(topic, node_payload(version="2.0.0"))
        node = await waiting
        assert node.sw_version == "2.0.0"

        previous = node
        waiting = asyncio.create_task(
            manager.async_wait_for_version("ground", "3.0.0", previous)
        )
        await asyncio.sleep(0)
        await registry.async_publish(topic, node_payload(version="2.0.1"))
        with pytest.raises(InstallationError) as caught:
            await waiting
        assert caught.value.status == STATUS_VERIFICATION_VERSION_MISMATCH
        manager.async_stop()
        assert registry.active_count() == 0

    asyncio.run(run())
