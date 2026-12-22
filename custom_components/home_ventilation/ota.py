# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Clean-room asyncio host for the ESP8266 ArduinoOTA wire protocol.

The device connects back to this host over TCP. UDP invitation and authentication
share one socket, and the TCP peer is not closed until its final ``OK`` arrives.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from collections.abc import Callable
from contextlib import suppress
from typing import Final

from .const import (
    OTA_CHUNK_SIZE,
    OTA_TRANSFER_TIMEOUT_SECONDS,
    STATUS_OTA_AUTH_FAILED,
    STATUS_OTA_CONNECT_FAILED,
    STATUS_OTA_DEVICE_ERROR,
    STATUS_OTA_PROTOCOL_ERROR,
    STATUS_OTA_TIMEOUT,
    STATUS_OTA_TRANSFER_FAILED,
    TCP_ACCEPT_TIMEOUT_SECONDS,
    UDP_TIMEOUT_SECONDS,
)
from .models import InstallationError

_FLASH_COMMAND: Final = 0
_AUTH_COMMAND: Final = 200
_AUTH_RE = re.compile(r"^AUTH ([0-9a-f]{32})$")
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
_DIGITS = frozenset(b"0123456789")


class OtaError(InstallationError):
    """An OTA failure with a stable, non-sensitive status key."""


class _UDPProtocol(asyncio.DatagramProtocol):
    """Queue datagrams without decoding or logging sensitive values."""

    def __init__(self, queue: asyncio.Queue[bytes]) -> None:
        self.queue = queue

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        """Queue one complete UDP reply."""
        del addr
        self.queue.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        """Wake a receiver with a transport failure."""
        self.queue.put_nowait(b"")


class _ReturnStreamParser:
    """Drain ambiguous decimal ACKs and detect errors and terminal OK."""

    def __init__(self, image_size: int, progress: Callable[[int], None] | None) -> None:
        # ACK counts are deliberately not reconstructed: display progress comes
        # only from host-side transmitted offsets in ArduinoOTAClient.
        del image_size, progress
        self.pending = b""

    def _consume_digits(self, digits: bytes) -> None:
        if digits and any(byte not in _DIGITS for byte in digits):
            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)

    def feed(self, data: bytes) -> bool:
        """Consume bytes and return True only for terminal OK."""
        combined = self.pending + data
        self.pending = b""
        upper = combined.upper()
        # Check errors first: error text can also contain the letter O.
        if b"E" in upper:
            raise OtaError(STATUS_OTA_TRANSFER_FAILED)
        if (ok_index := combined.find(b"OK")) >= 0:
            self._consume_digits(combined[:ok_index])
            return True

        if combined.endswith(b"O"):
            complete = combined[:-1]
            self.pending = b"O"
        else:
            split = len(combined)
            while split and combined[split - 1] in _DIGITS:
                split -= 1
            complete = combined[:split]
            self.pending = combined[split:]
        self._consume_digits(complete)
        if len(self.pending) > 18:
            # Bound memory without interpreting a coalesced/split decimal run.
            self.pending = self.pending[-18:]
        return False


class ArduinoOTAClient:
    """Push one flash image using command 0 and no automatic retries."""

    def __init__(
        self,
        host: str,
        port: int,
        password: str,
        image: bytes,
        progress: Callable[[int], None] | None = None,
        *,
        udp_timeout: float = UDP_TIMEOUT_SECONDS,
        accept_timeout: float = TCP_ACCEPT_TIMEOUT_SECONDS,
        transfer_timeout: float = OTA_TRANSFER_TIMEOUT_SECONDS,
    ) -> None:
        """Store one immutable upload operation; there is no command argument."""
        self.host = host
        self.port = port
        self._password = password
        self._image = image
        self._progress = progress
        self._udp_timeout = udp_timeout
        self._accept_timeout = accept_timeout
        self._transfer_timeout = transfer_timeout

    async def _receive_udp(self, queue: asyncio.Queue[bytes]) -> bytes:
        try:
            reply = await asyncio.wait_for(queue.get(), self._udp_timeout)
        except TimeoutError as err:
            raise OtaError(STATUS_OTA_TIMEOUT) from err
        if not reply:
            raise OtaError(STATUS_OTA_CONNECT_FAILED)
        return reply

    def _authentication_response(self, reply: bytes) -> bytes:
        try:
            text = reply.decode("ascii")
        except UnicodeDecodeError:
            text = None
        if text is None:
            # Do not chain a datagram-bearing codec exception into OtaError.
            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)
        match = _AUTH_RE.fullmatch(text)
        if match is None:
            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)
        nonce = match.group(1)
        cnonce = secrets.token_hex(16)
        try:
            password_bytes = self._password.encode("utf-8")
        except UnicodeEncodeError:
            password_bytes = None
        if password_bytes is None:
            # Raise outside the codec handler so no canary-bearing exception is
            # retained in __context__, __cause__, args, or object attributes.
            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)
        passmd5 = hashlib.md5(password_bytes, usedforsecurity=False).hexdigest()
        response = hashlib.md5(
            f"{passmd5}:{nonce}:{cnonce}".encode("ascii"), usedforsecurity=False
        ).hexdigest()
        if not _HEX_32_RE.fullmatch(cnonce) or not _HEX_32_RE.fullmatch(response):
            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)
        return f"{_AUTH_COMMAND} {cnonce} {response}\n".encode("ascii")

    @staticmethod
    def _check_post_auth_reply(reply: bytes) -> None:
        if reply == b"OK":
            return
        if reply == b"Authentication Failed":
            raise OtaError(STATUS_OTA_AUTH_FAILED)
        if reply.startswith(b"ERR: "):
            # Do not copy device text into exceptions, attributes, or logs.
            raise OtaError(STATUS_OTA_DEVICE_ERROR)
        raise OtaError(STATUS_OTA_PROTOCOL_ERROR)

    async def async_upload(self) -> None:
        """Invite, authenticate, accept reverse TCP, transfer, and await OK."""
        if not 1 <= len(self._image):
            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)
        loop = asyncio.get_running_loop()
        udp_queue: asyncio.Queue[bytes] = asyncio.Queue()
        client_queue: asyncio.Queue[
            tuple[asyncio.StreamReader, asyncio.StreamWriter]
        ] = asyncio.Queue()
        transport: asyncio.DatagramTransport | None = None
        server: asyncio.AbstractServer | None = None
        client_writers: set[asyncio.StreamWriter] = set()
        writer: asyncio.StreamWriter | None = None
        reader_task: asyncio.Task[None] | None = None
        terminal_ok = False
        try:
            # A connected UDP endpoint route-selects the local IPv4 address and
            # ephemeral source port. This exact socket sends invite and auth.
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _UDPProtocol(udp_queue),
                remote_addr=(self.host, self.port),
            )
            local_address = transport.get_extra_info("sockname")
            device_address = transport.get_extra_info("peername")
            if not local_address or not device_address:
                raise OtaError(STATUS_OTA_CONNECT_FAILED)
            local_host = local_address[0]

            def connected(
                reader: asyncio.StreamReader, connected_writer: asyncio.StreamWriter
            ) -> None:
                client_writers.add(connected_writer)
                client_queue.put_nowait((reader, connected_writer))

            # The reverse-TCP listener is bound and listening BEFORE the invite.
            server = await asyncio.start_server(connected, local_host, 0)
            if not server.sockets:
                raise OtaError(STATUS_OTA_CONNECT_FAILED)
            tcp_port = server.sockets[0].getsockname()[1]
            image_md5 = hashlib.md5(self._image, usedforsecurity=False).hexdigest()
            invite = (
                f"{_FLASH_COMMAND} {tcp_port} {len(self._image)} {image_md5}\n"
            ).encode("ascii")
            transport.sendto(invite)

            reply = await self._receive_udp(udp_queue)
            if reply.startswith(b"AUTH"):
                transport.sendto(self._authentication_response(reply))
                reply = await self._receive_udp(udp_queue)
            self._check_post_auth_reply(reply)

            try:
                reader, writer = await asyncio.wait_for(
                    client_queue.get(), self._accept_timeout
                )
            except TimeoutError as err:
                raise OtaError(STATUS_OTA_TIMEOUT) from err
            peer = writer.get_extra_info("peername")
            if not peer or peer[0] != device_address[0]:
                raise OtaError(STATUS_OTA_CONNECT_FAILED)

            parser = _ReturnStreamParser(len(self._image), self._progress)

            async def read_return_stream() -> None:
                while True:
                    data = await reader.read(4096)
                    if not data:
                        raise OtaError(STATUS_OTA_TRANSFER_FAILED)
                    if parser.feed(data):
                        return

            reader_task = asyncio.create_task(read_return_stream())
            try:
                async with asyncio.timeout(self._transfer_timeout):
                    for offset in range(0, len(self._image), OTA_CHUNK_SIZE):
                        if reader_task.done():
                            await reader_task
                            raise OtaError(STATUS_OTA_PROTOCOL_ERROR)
                        chunk = self._image[offset : offset + OTA_CHUNK_SIZE]
                        writer.write(chunk)
                        await writer.drain()
                        if self._progress is not None:
                            transmitted = offset + len(chunk)
                            # Byte offsets are authoritative; never display 100
                            # before post-flash MQTT verification succeeds.
                            self._progress(
                                min(99, transmitted * 100 // len(self._image))
                            )
                    await reader_task
                    terminal_ok = True
            except TimeoutError as err:
                raise OtaError(STATUS_OTA_TIMEOUT) from err
            except OtaError:
                raise
            except (OSError, ConnectionError) as err:
                raise OtaError(STATUS_OTA_TRANSFER_FAILED) from err
        except OtaError:
            raise
        except (OSError, ConnectionError) as err:
            raise OtaError(STATUS_OTA_CONNECT_FAILED) from err
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                with suppress(asyncio.CancelledError, OtaError):
                    await reader_task
            # On success terminal_ok is set only after final OK was parsed.
            # Early close is permitted only on an already-failed operation.
            if writer is not None:
                client_writers.add(writer)
            for connected_writer in client_writers:
                connected_writer.close()
            if client_writers:
                await asyncio.gather(
                    *(item.wait_closed() for item in client_writers),
                    return_exceptions=True,
                )
            if server is not None:
                server.close()
                await server.wait_closed()
            if transport is not None:
                transport.close()
            if not terminal_ok and reader_task is not None and reader_task.done():
                # Retrieve a terminal exception so it is never left unobserved.
                with suppress(OtaError, asyncio.CancelledError):
                    reader_task.exception()
