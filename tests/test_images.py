# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Tests for manual-image validation, storage, and rehashing."""

import asyncio
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest
from fakes import FakeHass, add_upload

import custom_components.home_ventilation.images as images_module
from custom_components.home_ventilation.const import (
    MAX_FIRMWARE_SIZE,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_IMAGE_INVALID,
    STATUS_IMAGE_TOO_LARGE,
)
from custom_components.home_ventilation.images import ImageStore, verify_image_bytes
from custom_components.home_ventilation.models import FirmwareImage, InstallationError


def test_upload_store_load_and_tamper_detection(tmp_path: Path) -> None:
    """Consume uploads in the executor and rehash on every load."""

    async def run() -> None:
        hass = FakeHass(tmp_path)
        store = ImageStore(hass, tmp_path / "home_ventilation")
        data = b"verified-firmware" * 100
        digest = hashlib.sha256(data).hexdigest()
        add_upload(hass, "upload1", data, "firmware.bin")
        image = await store.async_consume_upload("upload1", "2.0.0", digest)
        assert image.size == len(data)
        assert store.image_path.read_bytes() == data
        metadata = json.loads(store.metadata_path.read_text())
        assert metadata["source"] == "manual"
        assert metadata["version"] == "2.0.0"
        assert metadata["generation"] == 1
        assert image.generation == 1
        assert not (tmp_path / "uploads" / "upload1").exists()

        loaded = await store.async_load()
        assert loaded is not None and loaded.sha256 == digest
        assert await store.async_read_verified(loaded) == data

        store.image_path.write_bytes(b"tampered")
        with pytest.raises(InstallationError) as caught:
            await store.async_load()
        assert caught.value.status == STATUS_CHECKSUM_MISMATCH

    asyncio.run(run())


def test_invalid_replacement_preserves_known_good(tmp_path: Path) -> None:
    """Validate a new upload before replacing the current image and metadata."""

    async def run() -> None:
        hass = FakeHass(tmp_path)
        store = ImageStore(hass, tmp_path / "home_ventilation")
        good = b"good-image"
        good_digest = hashlib.sha256(good).hexdigest()
        add_upload(hass, "good", good, "firmware.bin")
        await store.async_consume_upload("good", "2.0.0", good_digest)
        metadata_before = store.metadata_path.read_bytes()

        bad = b"bad-image"
        add_upload(hass, "bad", bad, "firmware.bin")
        with pytest.raises(InstallationError) as caught:
            await store.async_consume_upload("bad", "2.0.1", good_digest)
        assert caught.value.status == STATUS_CHECKSUM_MISMATCH
        assert store.image_path.read_bytes() == good
        assert store.metadata_path.read_bytes() == metadata_before

    asyncio.run(run())


def test_install_time_read_race_is_translated(tmp_path: Path) -> None:
    """Map a file disappearing after offering to image_invalid."""

    async def run() -> None:
        hass = FakeHass(tmp_path)
        store = ImageStore(hass, tmp_path / "home_ventilation")
        missing = FirmwareImage(
            "2.0.0", "a" * 64, 1, "manual", path=tmp_path / "missing.bin"
        )
        with pytest.raises(InstallationError) as caught:
            await store.async_read_verified(missing)
        assert caught.value.status == STATUS_IMAGE_INVALID

    asyncio.run(run())


def test_size_limits_fail_closed() -> None:
    """Reject empty and over-limit images before installation."""
    digest = hashlib.sha256(b"x").hexdigest()
    with pytest.raises(InstallationError) as empty:
        verify_image_bytes(b"", "2.0.0", digest)
    assert empty.value.status == STATUS_IMAGE_TOO_LARGE
    with pytest.raises(InstallationError) as large:
        verify_image_bytes(b"x" * (MAX_FIRMWARE_SIZE + 1), "2.0.0", digest)
    assert large.value.status == STATUS_IMAGE_TOO_LARGE


def test_concurrent_stores_share_writer_lock_and_keep_pair_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serialize distinct store instances and fsync the parent after renames."""

    async def run() -> None:
        hass = FakeHass(tmp_path)
        base = tmp_path / "home_ventilation"
        stores = [ImageStore(hass, base), ImageStore(hass, base)]
        first = b"first-image"
        second = b"second-image"
        add_upload(hass, "first", first, "first.bin")
        add_upload(hass, "second", second, "second.bin")
        active = 0
        maximum_active = 0
        state_lock = threading.Lock()
        directory_fsyncs = 0
        original_consume = ImageStore._consume_upload_sync_locked
        original_fsync = images_module.os.fsync

        def tracked_consume(self: ImageStore, *args: object) -> object:
            nonlocal active, maximum_active
            with state_lock:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.02)
            try:
                return original_consume(self, *args)
            finally:
                with state_lock:
                    active -= 1

        def tracked_fsync(fd: int) -> None:
            nonlocal directory_fsyncs
            original_fsync(fd)
            if images_module.os.path.isdir(fd):
                directory_fsyncs += 1

        monkeypatch.setattr(ImageStore, "_consume_upload_sync_locked", tracked_consume)
        monkeypatch.setattr(images_module.os, "fsync", tracked_fsync)
        images = await asyncio.gather(
            stores[0].async_consume_upload(
                "first", "2.0.0", hashlib.sha256(first).hexdigest(), generation=1
            ),
            stores[1].async_consume_upload(
                "second", "3.0.0", hashlib.sha256(second).hexdigest(), generation=1
            ),
        )
        assert maximum_active == 1
        assert {image.generation for image in images} == {1, 2}
        assert directory_fsyncs == 2
        loaded = await stores[0].async_load()
        assert loaded is not None
        metadata = json.loads(stores[0].metadata_path.read_text())
        assert loaded.generation == metadata["generation"]
        assert (
            loaded.sha256
            == hashlib.sha256(stores[0].image_path.read_bytes()).hexdigest()
        )

    asyncio.run(run())
