# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Loopback tests for the source-verified ArduinoOTA wire format."""

import asyncio
import inspect

import pytest
from fakes import FakeOTADevice

from custom_components.home_ventilation.const import (
    STATUS_OTA_AUTH_FAILED,
    STATUS_OTA_DEVICE_ERROR,
    STATUS_OTA_PROTOCOL_ERROR,
    STATUS_OTA_TRANSFER_FAILED,
)
from custom_components.home_ventilation.ota import (
    ArduinoOTAClient,
    OtaError,
    _ReturnStreamParser,
)

pytestmark = pytest.mark.loopback


def test_progress_parser_never_fabricates_ack_progress() -> None:
    """Coalesced and pathological digits never display false or early 100%."""
    values: list[int] = []
    parser = _ReturnStreamParser(1_000_000, values.append)
    assert not parser.feed(b"1024" * 5)
    assert not parser.feed(b"9" * 5000)
    assert len(parser.pending) <= 18
    assert parser.feed(b"OK")
    assert values == []


def _exception_chain(error: BaseException) -> list[BaseException]:
    """Traverse both explicit causes and implicit context, without cycles."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        pending.extend(
            item
            for item in (current.__cause__, current.__context__)
            if item is not None
        )
    return chain


def _assert_no_canary(error: BaseException, canary: str) -> None:
    for item in _exception_chain(error):
        assert canary not in repr(item)
        assert canary not in repr(item.args)
        object_value = getattr(item, "object", None)
        if object_value is not None:
            assert canary not in repr(object_value)


def test_codec_failures_are_stable_and_retain_no_secret_material() -> None:
    """Password and datagram codec errors leave no canary anywhere in the chain."""
    password_canary = "CANARY-password-\ud800"
    client = ArduinoOTAClient("192.0.2.2", 8266, password_canary, b"image")
    with pytest.raises(OtaError) as password_error:
        client._authentication_response(b"AUTH 0123456789abcdef0123456789abcdef")
    assert password_error.value.status == STATUS_OTA_PROTOCOL_ERROR
    _assert_no_canary(password_error.value, "CANARY")

    datagram_canary = "CANARY-datagram"
    client = ArduinoOTAClient("192.0.2.2", 8266, "password", b"image")
    with pytest.raises(OtaError) as datagram_error:
        client._authentication_response(b"\xff" + datagram_canary.encode())
    assert datagram_error.value.status == STATUS_OTA_PROTOCOL_ERROR
    _assert_no_canary(datagram_error.value, "CANARY")


async def _upload(device: FakeOTADevice, password: str, image: bytes) -> None:
    await device.async_start()
    try:
        client = ArduinoOTAClient(
            "127.0.0.1",
            device.port,
            password,
            image,
            udp_timeout=1,
            accept_timeout=1,
            transfer_timeout=3,
        )
        await client.async_upload()
        await device.async_wait()
    finally:
        await device.async_stop()


def test_authenticated_transfer_waits_for_final_ok() -> None:
    """Use command 0/auth 200 and never close TCP before terminal OK."""

    async def run() -> None:
        image = bytes(range(256)) * 20
        device = FakeOTADevice("test-password", split_final_ok=True)
        await _upload(device, "test-password", image)
        assert device.invite_commands == [0]
        assert device.auth_commands == [200]
        assert device.received == image
        assert device.final_ok_sent
        assert device.eof_after_final_ok
        assert not device.eof_before_final_ok

    asyncio.run(run())


def test_display_progress_uses_transmitted_offsets_and_stops_at_99() -> None:
    """Report monotonic host byte progress; verification alone later reports 100."""

    async def run() -> None:
        image = b"x" * 4096
        device = FakeOTADevice("test-password")
        await device.async_start()
        values: list[int] = []
        try:
            client = ArduinoOTAClient(
                "127.0.0.1",
                device.port,
                "test-password",
                image,
                values.append,
                udp_timeout=1,
                accept_timeout=1,
                transfer_timeout=3,
            )
            await client.async_upload()
            await device.async_wait()
        finally:
            await device.async_stop()
        assert values == [25, 50, 75, 99]
        assert values == sorted(values)
        assert 100 not in values

    asyncio.run(run())


def test_unauthenticated_transfer_also_uses_flash_command() -> None:
    """A no-password device receives one command-0 invite and no auth command."""

    async def run() -> None:
        image = b"no-password-image" * 100
        device = FakeOTADevice("")
        await _upload(device, "", image)
        assert device.invite_commands == [0]
        assert device.auth_commands == []
        assert device.received == image
        assert device.eof_after_final_ok
        assert not device.eof_before_final_ok

    asyncio.run(run())


def test_command_100_is_unreachable() -> None:
    """The public client has no filesystem-command parameter."""
    signature = inspect.signature(ArduinoOTAClient.async_upload)
    assert "command" not in signature.parameters
    client = ArduinoOTAClient("127.0.0.1", 8266, "secret", b"image")
    with pytest.raises(TypeError):
        client.async_upload(command=100)  # type: ignore[call-arg]


def test_authentication_failure_maps_safely() -> None:
    """Map the exact 21-byte authentication failure without exposing secrets."""

    async def run() -> None:
        device = FakeOTADevice("test-password", auth_failure=True)
        with pytest.raises(OtaError) as caught:
            await _upload(device, "test-password", b"image")
        assert caught.value.status == STATUS_OTA_AUTH_FAILED
        assert "test-password" not in str(caught.value)

    asyncio.run(run())


def test_begin_and_transfer_errors_map_safely() -> None:
    """Map UDP begin errors and TCP error text to stable failure keys."""

    async def run() -> None:
        begin_device = FakeOTADevice("test-password", begin_error=True)
        with pytest.raises(OtaError) as begin:
            await _upload(begin_device, "test-password", b"image")
        assert begin.value.status == STATUS_OTA_DEVICE_ERROR

        transfer_device = FakeOTADevice("test-password", transfer_error=True)
        with pytest.raises(OtaError) as transfer:
            await _upload(transfer_device, "test-password", b"image" * 100)
        assert transfer.value.status == STATUS_OTA_TRANSFER_FAILED

    asyncio.run(run())
