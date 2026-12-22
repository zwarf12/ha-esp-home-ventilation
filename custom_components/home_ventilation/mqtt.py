# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""MQTT discovery, cached floor state, and fresh retained probes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.components.mqtt import async_subscribe
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    MQTT_MODE_OFF,
    MQTT_NODE_TOPIC,
    MQTT_ONLINE,
    MQTT_STATE_MODE,
    MQTT_STATE_NODE,
    MQTT_STATE_ONLINE,
    MQTT_TOPIC_PREFIX,
    PROBE_TIMEOUT_SECONDS,
    STATUS_DEFERRED_MODE,
    STATUS_DEFERRED_OFFLINE,
    STATUS_OFFLINE,
    STATUS_PROBE_TIMEOUT,
    STATUS_VERIFICATION_TIMEOUT,
    VERSION_VERIFY_TIMEOUT_SECONDS,
)
from .models import FloorConfig, FloorRuntime, InstallationError, NodeState

_LOGGER = logging.getLogger(__name__)


def _payload_text(payload: str | bytes) -> str:
    """Decode an MQTT payload without logging its contents."""
    return payload.decode("utf-8") if isinstance(payload, bytes) else payload


class MqttFloorManager:
    """Reuse HA's MQTT connection and own every subscription deterministically."""

    def __init__(
        self,
        hass: HomeAssistant,
        floors: dict[str, FloorConfig],
        on_change: Callable[[str], None],
    ) -> None:
        """Initialize configured floors and the state-change callback."""
        self.hass = hass
        self._floors = floors
        self._on_change = on_change
        self._runtime = {
            floor_id: FloorRuntime(config=config) for floor_id, config in floors.items()
        }
        self._discovered: dict[str, NodeState] = {}
        self._unsubscribers: list[Callable[[], None]] = []
        self._started = False

    @property
    def runtime(self) -> dict[str, FloorRuntime]:
        """Return the current immutable floor snapshots."""
        return self._runtime

    @property
    def discovered(self) -> tuple[NodeState, ...]:
        """Return valid retained nodes that are not configured as floors."""
        return tuple(
            self._discovered[floor_id] for floor_id in sorted(self._discovered)
        )

    async def async_start(self) -> None:
        """Subscribe to node discovery and configured mode/online topics."""
        if self._started:
            return
        self._started = True
        try:
            self._unsubscribers.append(
                await async_subscribe(
                    self.hass,
                    MQTT_NODE_TOPIC,
                    self._handle_node,
                    qos=0,
                    encoding="utf-8",
                )
            )
            for floor_id in self._floors:
                base = f"{MQTT_TOPIC_PREFIX}/{floor_id}"
                self._unsubscribers.append(
                    await async_subscribe(
                        self.hass,
                        f"{base}/{MQTT_STATE_MODE}",
                        self._make_state_handler(floor_id, "mode"),
                        qos=0,
                        encoding="utf-8",
                    )
                )
                self._unsubscribers.append(
                    await async_subscribe(
                        self.hass,
                        f"{base}/{MQTT_STATE_ONLINE}",
                        self._make_state_handler(floor_id, "online"),
                        qos=0,
                        encoding="utf-8",
                    )
                )
        except Exception:
            self.async_stop()
            raise

    def async_stop(self) -> None:
        """Unsubscribe everything; safe to call more than once."""
        while self._unsubscribers:
            unsubscribe = self._unsubscribers.pop()
            unsubscribe()
        self._started = False

    def _make_state_handler(self, floor_id: str, key: str) -> Callable[[Any], None]:
        @callback
        def handle(message: Any) -> None:
            """Cache only the latest payload for status, never for install probes."""
            if floor_id not in self._runtime:
                return
            value = _payload_text(message.payload)
            current = self._runtime[floor_id]
            self._runtime[floor_id] = FloorRuntime(
                config=current.config,
                node=current.node,
                mode=value if key == "mode" else current.mode,
                online=value if key == "online" else current.online,
                endpoint_stale=current.endpoint_stale
                or (key == "online" and value != MQTT_ONLINE),
            )
            self._on_change(floor_id)

        return handle

    @callback
    def _handle_node(self, message: Any) -> None:
        """Validate retained node JSON and ignore malformed/mismatched messages."""
        try:
            topic = message.topic
            parts = topic.split("/")
            if len(parts) != 4 or parts[0] != MQTT_TOPIC_PREFIX:
                return
            if parts[2:] != ["state", "node"]:
                return
            topic_floor = parts[1]
            payload = json.loads(_payload_text(message.payload))
            if not isinstance(payload, dict):
                return
            node = NodeState.from_payload(topic_floor, payload)
        except (
            ValueError,
            TypeError,
            KeyError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ):
            return

        if topic_floor not in self._floors:
            self._discovered[topic_floor] = node
            self._on_change(topic_floor)
            return
        current = self._runtime[topic_floor]
        self._runtime[topic_floor] = FloorRuntime(
            config=current.config,
            node=node,
            mode=current.mode,
            online=current.online,
            endpoint_stale=False,
        )
        self._discovered.pop(topic_floor, None)
        self._on_change(topic_floor)

    def mark_endpoint_stale(self, floor_id: str) -> None:
        """Prevent reuse of an endpoint after offline/OTA failure."""
        current = self._runtime[floor_id]
        self._runtime[floor_id] = FloorRuntime(
            config=current.config,
            node=current.node,
            mode=current.mode,
            online=current.online,
            endpoint_stale=True,
        )
        self._on_change(floor_id)

    async def async_probe_retained(self, topic: str) -> str:
        """Create a new subscription and await its first payload."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[str] = loop.create_future()

        @callback
        def received(message: Any) -> None:
            if not future.done():
                future.set_result(_payload_text(message.payload))

        try:
            unsubscribe = await async_subscribe(
                self.hass, topic, received, qos=0, encoding="utf-8"
            )
        except HomeAssistantError as err:
            raise InstallationError(STATUS_OFFLINE) from err
        try:
            return await asyncio.wait_for(future, PROBE_TIMEOUT_SECONDS)
        finally:
            unsubscribe()

    async def async_probe_install_state(self, floor_id: str) -> None:
        """Take two fresh retained probes immediately before every push."""
        base = f"{MQTT_TOPIC_PREFIX}/{floor_id}"
        try:
            mode, online = await asyncio.gather(
                self.async_probe_retained(f"{base}/{MQTT_STATE_MODE}"),
                self.async_probe_retained(f"{base}/{MQTT_STATE_ONLINE}"),
            )
        except TimeoutError as err:
            raise InstallationError(STATUS_PROBE_TIMEOUT) from err
        if mode != MQTT_MODE_OFF:
            raise InstallationError(STATUS_DEFERRED_MODE)
        if online != MQTT_ONLINE:
            raise InstallationError(STATUS_DEFERRED_OFFLINE)

    async def async_wait_for_version(
        self,
        floor_id: str,
        target: str,
        previous: NodeState,
        push: Callable[[], Awaitable[None]] | None = None,
    ) -> NodeState:
        """Subscribe before an optional push, then await a live target node.

        Retained replays establish context only; they can never complete the
        verification. Wrong-version live messages are ignored while the window
        remains open so a later target publication can still verify the flash.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[NodeState] = loop.create_future()
        topic = f"{MQTT_TOPIC_PREFIX}/{floor_id}/{MQTT_STATE_NODE}"
        accept_live = push is None

        @callback
        def received(message: Any) -> None:
            if future.done() or not accept_live or getattr(message, "retain", False):
                return
            try:
                payload = json.loads(_payload_text(message.payload))
                if not isinstance(payload, dict):
                    return
                node = NodeState.from_payload(floor_id, payload)
            except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
                return
            if node != previous and node.sw_version == target:
                future.set_result(node)

        @callback
        def open_live_gate() -> None:
            nonlocal accept_live
            accept_live = True

        try:
            unsubscribe = await async_subscribe(
                self.hass, topic, received, qos=0, encoding="utf-8"
            )
        except HomeAssistantError as err:
            raise InstallationError(STATUS_OFFLINE) from err
        try:
            # The subscription and its retained baseline exist before the push.
            if push is not None:
                await push()
                # Even a live target received during the transfer is pre-flash
                # from the verification state machine's perspective. Open the
                # gate on the next loop turn so callbacks already queued before
                # push completion still observe the closed gate.
                loop.call_soon(open_live_gate)
            return await asyncio.wait_for(future, VERSION_VERIFY_TIMEOUT_SECONDS)
        except TimeoutError as err:
            raise InstallationError(STATUS_VERIFICATION_TIMEOUT) from err
        finally:
            unsubscribe()

    async def async_probe_node(self, floor_id: str) -> NodeState:
        """Take a fresh node probe and validate it as the new install baseline."""
        topic = f"{MQTT_TOPIC_PREFIX}/{floor_id}/{MQTT_STATE_NODE}"
        try:
            payload = await self.async_probe_retained(topic)
            decoded = json.loads(payload)
            if not isinstance(decoded, dict):
                raise TypeError("Invalid node")
            node = NodeState.from_payload(floor_id, decoded)
        except TimeoutError as err:
            raise InstallationError(STATUS_PROBE_TIMEOUT) from err
        except (ValueError, TypeError, json.JSONDecodeError) as err:
            raise InstallationError(STATUS_PROBE_TIMEOUT) from err
        current = self._runtime.get(floor_id)
        if current is not None:
            # A successful explicit retry probe proves current addressing and
            # clears staleness before any endpoint decision is made.
            self._runtime[floor_id] = FloorRuntime(
                config=current.config,
                node=node,
                mode=current.mode,
                online=current.online,
                endpoint_stale=False,
            )
            self._on_change(floor_id)
        return node

    def log_discovered(self) -> None:
        """Emit non-sensitive discovery metadata for diagnostics."""
        _LOGGER.debug(
            "Discovered unconfigured floors: %s",
            [node.floor_id for node in self.discovered],
        )
