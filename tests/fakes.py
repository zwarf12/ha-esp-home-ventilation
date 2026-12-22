# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Plain-pytest fakes for MQTT, HTTP, time, uploads, and ArduinoOTA."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from homeassistant.components.file_upload import FileUploadData


@dataclass
class FakeMessage:
    """Minimal HA MQTT receive message, including HA's delivery retain flag."""

    topic: str
    payload: str
    retain: bool = False


@dataclass
class FakeSubscription:
    """One registered MQTT subscription, retained for probe-count assertions."""

    topic: str
    callback: Callable[[FakeMessage], Any]
    qos: int
    encoding: str
    active: bool = True


class FakeMqttRegistry:
    """In-memory retained MQTT registry with HA's async_subscribe signature."""

    def __init__(self) -> None:
        self.retained: dict[str, str] = {}
        self.subscriptions: list[FakeSubscription] = []

    @staticmethod
    def matches(topic_filter: str, topic: str) -> bool:
        """Match MQTT + and # wildcards used by the integration."""
        filter_parts = topic_filter.split("/")
        topic_parts = topic.split("/")
        for index, part in enumerate(filter_parts):
            if part == "#":
                return index <= len(topic_parts)
            if index >= len(topic_parts):
                return False
            if part != "+" and part != topic_parts[index]:
                return False
        return len(filter_parts) == len(topic_parts)

    async def async_subscribe(
        self,
        hass: Any,
        topic: str,
        msg_callback: Callable[[FakeMessage], Any],
        qos: int = 0,
        encoding: str | None = "utf-8",
    ) -> Callable[[], None]:
        """Register and schedule delivery of an already retained payload."""
        del hass
        subscription = FakeSubscription(topic, msg_callback, qos, encoding or "utf-8")
        self.subscriptions.append(subscription)
        if topic in self.retained:
            message = FakeMessage(topic, self.retained[topic], retain=True)
            asyncio.get_running_loop().call_soon(
                self._deliver_soon, subscription, message
            )
        else:
            for retained_topic, payload in list(self.retained.items()):
                if self.matches(topic, retained_topic):
                    message = FakeMessage(retained_topic, payload, retain=True)
                    asyncio.get_running_loop().call_soon(
                        self._deliver_soon, subscription, message
                    )

        def unsubscribe() -> None:
            subscription.active = False

        return unsubscribe

    def _deliver_soon(
        self, subscription: FakeSubscription, message: FakeMessage
    ) -> None:
        if not subscription.active:
            return
        result = subscription.callback(message)
        if inspect.isawaitable(result):
            asyncio.create_task(result)

    async def async_publish(
        self, topic: str, payload: str, *, retain: bool = True
    ) -> None:
        """Publish live (retain=False on delivery) and optionally store retained."""
        if retain:
            self.retained[topic] = payload
        else:
            self.retained.pop(topic, None)
        for subscription in list(self.subscriptions):
            if subscription.active and self.matches(subscription.topic, topic):
                result = subscription.callback(FakeMessage(topic, payload))
                if inspect.isawaitable(result):
                    await result
        await asyncio.sleep(0)

    def subscription_count(self, topic: str) -> int:
        """Count current and historical subscriptions to an exact topic."""
        return sum(item.topic == topic for item in self.subscriptions)

    def active_count(self) -> int:
        """Return the number of leaked active subscriptions."""
        return sum(item.active for item in self.subscriptions)


class FakeConfig:
    """Home Assistant config path helper."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, *parts: str) -> str:
        """Return a path below the fake configuration directory."""
        return str(self.root.joinpath(*parts))


class FakeEntry:
    """Mutable config-entry test double."""

    def __init__(
        self,
        data: dict[str, Any],
        entry_id: str = "entry1",
        domain: str = "home_ventilation",
        source: str = "user",
        disabled_by: Any = None,
    ) -> None:
        self.data = data
        self.options: dict[str, Any] = {}
        self.entry_id = entry_id
        self.domain = domain
        self.source = source
        self.disabled_by = disabled_by
        self.title = "Home Ventilation"
        self.update_listeners: list[Callable[..., Any]] = []
        self._on_unload: list[Callable[[], None]] = []

    def add_update_listener(self, listener: Callable[..., Any]) -> Callable[[], None]:
        """Register an update listener and return its removal callback."""
        self.update_listeners.append(listener)

        def remove() -> None:
            self.update_listeners.remove(listener)

        return remove

    def async_on_unload(self, callback: Callable[[], None]) -> None:
        """Register deterministic unload cleanup."""
        self._on_unload.append(callback)


class FakeConfigEntries:
    """Config-entry manager recording complete snapshot saves and reloads."""

    def __init__(self, entries: list[FakeEntry] | None = None) -> None:
        self.entries = entries or []
        self.updates: list[dict[str, Any]] = []
        self.reloads: list[str] = []

    def async_entries(
        self,
        domain: str | None = None,
        include_ignore: bool = True,
        include_disabled: bool = True,
    ) -> list[FakeEntry]:
        """Return entries with HA's domain/ignore/disabled filtering."""
        return [
            entry
            for entry in self.entries
            if (domain is None or entry.domain == domain)
            and (include_ignore or entry.source != "ignore")
            and (include_disabled or not entry.disabled_by)
        ]

    def async_get_known_entry(self, entry_id: str) -> FakeEntry:
        """Return one entry by ID."""
        return next(entry for entry in self.entries if entry.entry_id == entry_id)

    def async_update_entry(
        self,
        entry: FakeEntry,
        *,
        data: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
    ) -> bool:
        """Apply and record an entry update."""
        changed = False
        if data is not None and data != entry.data:
            entry.data = data
            self.updates.append(data)
            changed = True
        if options is not None and options != entry.options:
            entry.options = options
            changed = True
        return changed

    async def async_reload(self, entry_id: str) -> bool:
        """Record a reload request."""
        self.reloads.append(entry_id)
        return True


class FakeHass:
    """Small event-loop based HA harness using real executor jobs."""

    def __init__(self, root: Path, entries: list[FakeEntry] | None = None) -> None:
        self.data: dict[Any, Any] = {}
        self.config = FakeConfig(root)
        self.config_entries = FakeConfigEntries(entries)
        self.loop = asyncio.get_running_loop()
        self.task_eager_starts: list[bool] = []

    async def async_add_executor_job(self, func: Callable[..., Any], *args: Any) -> Any:
        """Run synchronous filesystem/upload work outside the event loop."""
        return await self.loop.run_in_executor(None, func, *args)

    def async_create_task(
        self,
        coro: Coroutine[Any, Any, Any],
        name: str | None = None,
        eager_start: bool = True,
    ) -> asyncio.Task[Any]:
        """Record and schedule a runtime task without eager execution."""
        del name
        self.task_eager_starts.append(eager_start)
        return asyncio.create_task(coro)


def add_upload(hass: FakeHass, file_id: str, data: bytes, filename: str) -> None:
    """Populate HA's real FileUploadData for process_uploaded_file."""
    temp_dir = Path(hass.config.path("uploads"))
    file_dir = temp_dir / file_id
    file_dir.mkdir(parents=True, exist_ok=True)
    (file_dir / filename).write_bytes(data)
    existing = hass.data.get("file_upload")
    files = dict(existing.files) if isinstance(existing, FileUploadData) else {}
    files[file_id] = filename
    hass.data["file_upload"] = FileUploadData(temp_dir=temp_dir, files=files)


@dataclass
class FakeRequest:
    """Recorded outgoing HTTP request."""

    url: str
    headers: dict[str, str]
    timeout: Any


class FakeContent:
    """Async streamed aiohttp response content."""

    def __init__(self, data: bytes, chunk_size: int = 4096) -> None:
        self.data = data
        self.chunk_size = chunk_size

    async def iter_chunked(self, size: int) -> Any:
        """Yield bounded chunks regardless of the requested read size."""
        del size
        for offset in range(0, len(self.data), self.chunk_size):
            yield self.data[offset : offset + self.chunk_size]
            await asyncio.sleep(0)


class FakeResponse:
    """Async-context-manager aiohttp response."""

    def __init__(
        self,
        status: int = 200,
        body: bytes | str | dict[str, Any] = b"",
        headers: dict[str, str] | None = None,
        chunk_size: int = 4096,
    ) -> None:
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.status = status
        self.headers = headers or {}
        self.content = FakeContent(body, chunk_size)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSession:
    """Route-based fake for HA's shared aiohttp session."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.requests: list[FakeRequest] = []

    def add(self, url: str, response: Any) -> None:
        """Add a response, exception, or list of sequential responses."""
        self.routes[url] = response

    def get(self, url: str, **kwargs: Any) -> Any:
        """Return a route and record headers/timeout like aiohttp."""
        self.requests.append(
            FakeRequest(url, kwargs.get("headers", {}), kwargs.get("timeout"))
        )
        response = self.routes.get(url, FakeResponse(404))
        if isinstance(response, list):
            response = response.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def node_payload(
    floor_id: str = "ground",
    version: str = "1.0.0",
    ip: str = "192.0.2.2",
    port: int = 8266,
) -> str:
    """Build a valid retained node payload."""
    return json.dumps(
        {
            "floor_id": floor_id,
            "sw_version": version,
            "ip": ip,
            "ota_port": port,
            "hostname": f"homevent-{floor_id}",
        }
    )


class FakeClock:
    """Deterministic poller sleep that stops after recording one delay."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def sleep(self, delay: float) -> None:
        """Record a delay and terminate the current poller iteration."""
        self.delays.append(delay)
        raise asyncio.CancelledError


class FakeOTADevice(asyncio.DatagramProtocol):
    """Source-verified loopback ESP8266 ArduinoOTA device side."""

    def __init__(
        self,
        password: str = "test-password",
        *,
        auth_failure: bool = False,
        begin_error: bool = False,
        transfer_error: bool = False,
        split_final_ok: bool = False,
        check_early_eof: bool = True,
    ) -> None:
        self.password = password
        self.auth_failure = auth_failure
        self.begin_error = begin_error
        self.transfer_error = transfer_error
        self.split_final_ok = split_final_ok
        self.check_early_eof = check_early_eof
        self.nonce = "0123456789abcdef0123456789abcdef"
        self.transport: asyncio.DatagramTransport | None = None
        self.port = 0
        self.invite_commands: list[int] = []
        self.auth_commands: list[int] = []
        self.invite: tuple[int, int, int, str] | None = None
        self.received = b""
        self.final_ok_sent = False
        self.eof_after_final_ok = False
        self.eof_before_final_ok = False
        self._run_task: asyncio.Task[None] | None = None
        self._writer: asyncio.StreamWriter | None = None

    async def async_start(self) -> None:
        """Bind an ephemeral loopback UDP port."""
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: self, local_addr=("127.0.0.1", 0)
        )
        self.port = self.transport.get_extra_info("sockname")[1]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Parse invite/auth exactly as the core device does."""
        if self.invite is None:
            parts = data.decode("ascii").split()
            if len(parts) != 4:
                return
            command, tcp_port, size, md5 = parts
            self.invite_commands.append(int(command))
            self.invite = (int(command), int(tcp_port), int(size), md5)
            if self.password:
                # Core sends AUTH without a newline and replies to UDP source port.
                self.transport.sendto(f"AUTH {self.nonce}".encode(), addr)  # type: ignore[union-attr]
            else:
                # _runUpdate sends OK after Update.begin even without auth.
                self.transport.sendto(b"OK", addr)  # type: ignore[union-attr]
                self._start_update(addr)
            return

        parts = data.decode("ascii").split()
        if len(parts) != 3:
            return
        command, cnonce, response = parts
        self.auth_commands.append(int(command))
        passmd5 = hashlib.md5(self.password.encode(), usedforsecurity=False).hexdigest()
        expected = hashlib.md5(
            f"{passmd5}:{self.nonce}:{cnonce}".encode(), usedforsecurity=False
        ).hexdigest()
        if self.auth_failure or response != expected:
            self.transport.sendto(b"Authentication Failed", addr)  # type: ignore[union-attr]
            return
        if self.begin_error:
            self.transport.sendto(b"ERR: begin failed", addr)  # type: ignore[union-attr]
            return
        self.transport.sendto(b"OK", addr)  # type: ignore[union-attr]
        self._start_update(addr)

    def _start_update(self, addr: tuple[str, int]) -> None:
        self._run_task = asyncio.create_task(self._run_update(addr))

    async def _run_update(self, addr: tuple[str, int]) -> None:
        assert self.invite is not None
        _, tcp_port, expected_size, _ = self.invite
        await asyncio.sleep(0.01)
        reader, self._writer = await asyncio.open_connection(addr[0], tcp_port)
        writer = self._writer
        while len(self.received) < expected_size:
            data = await reader.read(2048)
            if not data:
                self.eof_before_final_ok = True
                return
            self.received += data
            # Decimal counts have no delimiter and may be split/coalesced by TCP.
            ack = str(len(data)).encode()
            if len(ack) > 1:
                writer.write(ack[:1])
                await writer.drain()
                await asyncio.sleep(0)
                writer.write(ack[1:])
            else:
                writer.write(ack)
            await writer.drain()

        if self.transfer_error:
            writer.write(b"ERROR receive")
            await writer.drain()
            return
        if self.check_early_eof:
            try:
                extra = await asyncio.wait_for(reader.read(1), 0.05)
                if extra == b"":
                    self.eof_before_final_ok = True
                    return
            except TimeoutError:
                pass
        if self.split_final_ok:
            writer.write(b"O")
            await writer.drain()
            await asyncio.sleep(0.01)
            writer.write(b"K")
        else:
            writer.write(b"OK")
        await writer.drain()
        self.final_ok_sent = True
        # Success requires the host to wait for OK before closing its side.
        trailing = await reader.read()
        self.eof_after_final_ok = trailing == b""
        writer.close()
        await writer.wait_closed()

    async def async_wait(self) -> None:
        """Wait until the fake device observes the host's post-OK EOF."""
        if self._run_task is not None:
            await asyncio.wait_for(asyncio.shield(self._run_task), 1)

    async def async_stop(self) -> None:
        """Release all fake-device transports and tasks."""
        if self._run_task is not None:
            self._run_task.cancel()
            with suppress(asyncio.CancelledError, OSError, ConnectionError):
                await self._run_task
        if self._writer is not None:
            self._writer.close()
            with suppress(OSError, ConnectionError):
                await self._writer.wait_closed()
        if self.transport is not None:
            self.transport.close()
