# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
# ruff: noqa: I001
# HA 2026.12 must initialize its voluptuous compatibility alias first.
"""Tests for validators and complete-snapshot config/options flows."""

import asyncio
import hashlib
from pathlib import Path

import pytest

from custom_components.home_ventilation.config_flow import (
    HomeVentilationConfigFlow,
    HomeVentilationOptionsFlow,
    _initial_schema,
    validate_floor_id,
    validate_host,
    validate_password,
)
import voluptuous as vol

from custom_components.home_ventilation.const import (
    CONF_FIRMWARE_FILE,
    CONF_FLOORS,
    CONF_OFFLINE,
    CONF_OTA_PASSWORD,
    CONF_REPOSITORY_URL,
    CONF_SHA256,
    CONF_USE_MANUAL_IMAGE,
    CONF_VERSION,
    DOMAIN,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_IMAGE_INVALID,
)
from custom_components.home_ventilation.images import ImageStore
from fakes import FakeEntry, FakeHass, add_upload


def test_floor_and_host_validators() -> None:
    """Enforce firmware floor IDs, password lengths, and host overrides."""
    assert validate_floor_id("ground-floor2") == "ground-floor2"
    assert validate_password("x") == "x"
    assert validate_password("p" * 64) == "p" * 64
    assert validate_password("é" * 32) == "é" * 32  # Exactly 64 UTF-8 bytes.
    assert validate_password("a\tb") == "a\tb"
    assert validate_host("192.0.2.10") == "192.0.2.10"
    assert validate_host("ha.local") == "ha.local"
    assert validate_host("host.123") == "host.123"
    for value in ("", "Ground", "a--b", "-abc", "a" * 33):
        with pytest.raises(vol.Invalid):
            validate_floor_id(value)
    for value in ("", "p" * 65, "é" * 64, "a\x00b", "a\nb", "a\x7fb"):
        with pytest.raises(vol.Invalid):
            validate_password(value)
    for value in (
        "bad host",
        "host:8266",
        "-bad.example",
        "a..b",
        "1.2.3.999",
        "256.1.1.1",
    ):
        with pytest.raises(vol.Invalid):
            validate_host(value)


def test_surrogate_password_rejection_retains_no_codec_exception() -> None:
    """Reject an unpaired surrogate without chaining its secret-bearing error."""
    canary = "CANARY-password-\ud800"
    with pytest.raises(vol.Invalid) as caught:
        validate_password(canary)
    error = caught.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "CANARY" not in repr(error.args)


def test_initial_schema_requires_password() -> None:
    """Use voluptuous and selectors, with a required protected floor."""
    schema = _initial_schema()
    validated = schema({"floor_id": "ground", "ota_password": "secret"})
    assert validated["floor_id"] == "ground"
    assert "display_name" not in validated
    assert all("display_name" not in str(key) for key in schema.schema)
    with pytest.raises(vol.Invalid):
        schema({"floor_id": "ground"})


def test_initial_flow_creates_singleton_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create one entry with one authoritative password copy."""

    async def run() -> None:
        hass = FakeHass(tmp_path)
        flow = HomeVentilationConfigFlow()
        flow.hass = hass
        flow.handler = DOMAIN
        flow.flow_id = "flow1"
        flow.context = {"source": "user"}

        async def set_unique_id(value: str) -> None:
            flow.context["unique_id"] = value

        monkeypatch.setattr(flow, "async_set_unique_id", set_unique_id)
        monkeypatch.setattr(flow, "_abort_if_unique_id_configured", lambda: None)
        result = await flow.async_step_user(
            {"floor_id": "ground", "ota_password": "secret"}
        )
        assert result["type"].value == "create_entry"
        assert flow.context["unique_id"] == DOMAIN
        floors = result["data"][CONF_FLOORS]
        assert floors[0][CONF_OTA_PASSWORD] == "secret"
        assert result["data"][CONF_OFFLINE] is False

    asyncio.run(run())


def test_options_save_is_complete_and_options_stay_empty(tmp_path: Path) -> None:
    """Save all floor credentials in entry.data, never duplicated in options."""

    async def run() -> None:
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: "https://github.com/zwarf12/ha-esp-home-ventilation",
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        hass = FakeHass(tmp_path, [entry])
        flow = HomeVentilationOptionsFlow()
        flow.hass = hass
        flow.handler = entry.entry_id
        flow.flow_id = "options1"
        flow.context = {"source": "options"}
        result = await flow.async_step_settings(
            {
                CONF_OFFLINE: True,
                CONF_REPOSITORY_URL: "https://github.com/example/project",
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        assert result["type"].value == "create_entry"
        assert result["data"] == {}
        assert entry.data[CONF_OFFLINE] is True
        assert entry.data[CONF_FLOORS][0][CONF_OTA_PASSWORD] == "secret"
        assert entry.options == {}
        assert len(hass.config_entries.updates) == 1
        assert hass.config_entries.reloads == []

    asyncio.run(run())


def test_manual_image_errors_map_to_their_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Separate version, digest, checksum, and file/read form failures."""

    async def run() -> None:
        entry = FakeEntry(
            {
                CONF_FLOORS: [{"floor_id": "ground", "ota_password": "secret"}],
                CONF_OFFLINE: False,
                CONF_REPOSITORY_URL: "https://github.com/zwarf12/ha-esp-home-ventilation",
                CONF_USE_MANUAL_IMAGE: False,
            }
        )
        hass = FakeHass(tmp_path, [entry])
        data = b"manual-image"
        valid: dict[str, object] = {
            CONF_FIRMWARE_FILE: "upload",
            CONF_VERSION: "2.0.0",
            CONF_SHA256: hashlib.sha256(data).hexdigest(),
            CONF_USE_MANUAL_IMAGE: True,
        }

        async def submit(**changes: object) -> dict[str, str]:
            flow = HomeVentilationOptionsFlow()
            flow.hass = hass
            flow.handler = entry.entry_id
            flow.flow_id = "options-manual-errors"
            flow.context = {"source": "options"}
            result = await flow.async_step_manual_image({**valid, **changes})
            assert result["type"].value == "form"
            return result["errors"]

        assert await submit(**{CONF_VERSION: "dev", CONF_SHA256: "malformed"}) == {
            CONF_VERSION: STATUS_IMAGE_INVALID
        }
        assert await submit(**{CONF_SHA256: "malformed"}) == {
            CONF_SHA256: STATUS_IMAGE_INVALID
        }

        add_upload(hass, "upload", data, "firmware.bin")
        assert await submit(**{CONF_SHA256: "0" * 64}) == {
            CONF_SHA256: STATUS_CHECKSUM_MISMATCH
        }

        async def fail_read(*args: object, **kwargs: object) -> None:
            del args, kwargs
            raise OSError("read failed")

        monkeypatch.setattr(ImageStore, "async_consume_upload", fail_read)
        assert await submit() == {CONF_FIRMWARE_FILE: STATUS_IMAGE_INVALID}

    asyncio.run(run())


def test_repository_url_validation() -> None:
    """Reject non-GitHub, non-HTTPS, and extra-path repositories."""
    from custom_components.home_ventilation.repository import parse_repository_url

    assert parse_repository_url("https://github.com/owner/repo") == ("owner", "repo")
    for value in (
        "http://github.com/owner/repo",
        "https://example.com/owner/repo",
        "https://github.com/owner/repo/issues",
        "https://github.com/owner/repo?tab=readme",
    ):
        with pytest.raises(ValueError):
            parse_repository_url(value)
