# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Firmware image verification and atomic manual-image storage."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.core import HomeAssistant

from .const import (
    MAX_FIRMWARE_SIZE,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_IMAGE_INVALID,
    STATUS_IMAGE_TOO_LARGE,
)
from .models import FirmwareImage, InstallationError
from .version import parse_version

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# All stores share one writer lock, including stores created by separate flows.
_IMAGE_WRITER_LOCK = threading.Lock()


def valid_sha256(value: object) -> bool:
    """Return whether value is a bare lowercase SHA-256 digest."""
    return isinstance(value, str) and _SHA256_RE.fullmatch(value) is not None


def verify_image_bytes(
    data: bytes, version: str, expected_sha256: str, expected_size: int | None = None
) -> None:
    """Fail closed unless size, version and SHA-256 all match."""
    try:
        parse_version(version)
    except ValueError as err:
        raise InstallationError(STATUS_IMAGE_INVALID) from err
    if not valid_sha256(expected_sha256):
        raise InstallationError(STATUS_IMAGE_INVALID)
    if not 1 <= len(data) <= MAX_FIRMWARE_SIZE:
        raise InstallationError(STATUS_IMAGE_TOO_LARGE)
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256:
        raise InstallationError(STATUS_CHECKSUM_MISMATCH)
    if expected_size is not None and len(data) != expected_size:
        raise InstallationError(STATUS_IMAGE_INVALID)


class ImageStore:
    """Store one manual image below Home Assistant's configuration directory."""

    def __init__(self, hass: HomeAssistant, base_path: Path) -> None:
        """Initialize the store without performing filesystem work."""
        self.hass = hass
        self.base_path = base_path
        self.image_path = base_path / "firmware.bin"
        self.metadata_path = base_path / "firmware.json"

    async def async_load(self) -> FirmwareImage | None:
        """Load and rehash the manual image; malformed state fails closed."""
        return await self.hass.async_add_executor_job(self._load_sync)

    def _load_sync(self) -> FirmwareImage | None:
        if not self.image_path.exists() and not self.metadata_path.exists():
            return None
        try:
            metadata = json.loads(self.metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict) or metadata.get("source") != "manual":
                raise ValueError("Invalid metadata")
            version = metadata["version"]
            sha256 = metadata["sha256"]
            size = metadata["size"]
            if isinstance(size, bool) or not isinstance(size, int):
                raise TypeError("Invalid size")
            original_filename = metadata["original_filename"]
            uploaded_at = metadata["uploaded_at"]
            generation = metadata.get("generation")
            if not isinstance(original_filename, str) or not original_filename:
                raise TypeError("Invalid original filename")
            if not isinstance(uploaded_at, str):
                raise TypeError("Invalid upload timestamp")
            if generation is not None and (
                isinstance(generation, bool)
                or not isinstance(generation, int)
                or generation < 1
            ):
                raise TypeError("Invalid upload generation")
            uploaded = datetime.fromisoformat(uploaded_at)
            if uploaded.tzinfo is None or uploaded.utcoffset() != timedelta(0):
                raise ValueError("Upload timestamp must be UTC")
            data = self.image_path.read_bytes()
            verify_image_bytes(data, version, sha256, size)
            return FirmwareImage(
                version=version,
                sha256=sha256,
                size=size,
                source="manual",
                path=self.image_path,
                original_filename=original_filename,
                uploaded_at=uploaded_at,
                generation=generation,
            )
        except InstallationError:
            raise
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as err:
            raise InstallationError(STATUS_IMAGE_INVALID) from err

    async def async_read_verified(self, image: FirmwareImage) -> bytes:
        """Re-read and re-verify an image immediately before installation."""
        if image.data is not None:
            data = image.data
        elif image.path is not None:
            try:
                data = await self.hass.async_add_executor_job(image.path.read_bytes)
            except OSError as err:
                raise InstallationError(STATUS_IMAGE_INVALID) from err
        else:
            raise InstallationError(STATUS_IMAGE_INVALID)
        verify_image_bytes(data, image.version, image.sha256, image.size)
        return data

    async def async_consume_upload(
        self,
        file_id: str,
        version: str,
        expected_sha256: str,
        use_manual_image: bool = True,
        *,
        generation: int | None = None,
    ) -> FirmwareImage:
        """Consume a FileSelector UUID and atomically install a valid image.

        The complete context manager, including cleanup, runs in one executor job.
        Validation finishes before either destination file is replaced. A process-
        wide writer lock serializes every store instance and upload generation.
        """
        del use_manual_image  # Selection is stored in the entry, not image metadata.
        return await self.hass.async_add_executor_job(
            self._consume_upload_sync,
            file_id,
            version,
            expected_sha256,
            generation,
        )

    def _consume_upload_sync(
        self,
        file_id: str,
        version: str,
        expected_sha256: str,
        generation: int | None,
    ) -> FirmwareImage:
        with _IMAGE_WRITER_LOCK:
            return self._consume_upload_sync_locked(
                file_id, version, expected_sha256, generation
            )

    def _consume_upload_sync_locked(
        self,
        file_id: str,
        version: str,
        expected_sha256: str,
        generation: int | None,
    ) -> FirmwareImage:
        try:
            parse_version(version)
            if not valid_sha256(expected_sha256):
                raise ValueError("Invalid SHA-256")
            with process_uploaded_file(self.hass, file_id) as uploaded_path:
                if uploaded_path.suffix.lower() != ".bin":
                    raise InstallationError(STATUS_IMAGE_INVALID)
                if not 1 <= uploaded_path.stat().st_size <= MAX_FIRMWARE_SIZE:
                    raise InstallationError(STATUS_IMAGE_TOO_LARGE)
                data = uploaded_path.read_bytes()
                verify_image_bytes(data, version, expected_sha256)
                original_filename = uploaded_path.name
        except InstallationError:
            raise
        except (OSError, ValueError, KeyError) as err:
            raise InstallationError(STATUS_IMAGE_INVALID) from err

        if generation is not None and (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 1
        ):
            raise InstallationError(STATUS_IMAGE_INVALID)
        try:
            previous_metadata = json.loads(
                self.metadata_path.read_text(encoding="utf-8")
            )
            previous_generation = previous_metadata.get("generation", 0)
        except (OSError, ValueError, TypeError, AttributeError):
            previous_generation = 0
        if (
            isinstance(previous_generation, bool)
            or not isinstance(previous_generation, int)
            or previous_generation < 0
        ):
            previous_generation = 0
        # Allocate under the shared writer lock. The requested value is a
        # minimum from the entry snapshot; disk state breaks concurrent ties.
        next_generation = previous_generation + 1
        generation = (
            next_generation if generation is None else max(generation, next_generation)
        )

        uploaded_at = datetime.now(UTC).isoformat()
        metadata: dict[str, Any] = {
            "version": version,
            "sha256": expected_sha256,
            "size": len(data),
            "source": "manual",
            "original_filename": original_filename,
            "uploaded_at": uploaded_at,
            "generation": generation,
        }
        self.base_path.mkdir(parents=True, exist_ok=True)
        binary_temp: Path | None = None
        metadata_temp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.base_path, prefix=".firmware-", suffix=".bin", delete=False
            ) as handle:
                binary_temp = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            with tempfile.NamedTemporaryFile(
                dir=self.base_path,
                prefix=".firmware-",
                suffix=".json",
                mode="w",
                encoding="utf-8",
                delete=False,
            ) as handle:
                metadata_temp = Path(handle.name)
                json.dump(metadata, handle, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(binary_temp, self.image_path)
            binary_temp = None
            # Metadata is deliberately replaced last and fails closed. A crash
            # between the renames can invalidate the pair and require re-upload.
            os.replace(metadata_temp, self.metadata_path)
            metadata_temp = None
            directory_fd = os.open(
                self.base_path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as err:
            raise InstallationError(STATUS_IMAGE_INVALID) from err
        finally:
            for temporary in (binary_temp, metadata_temp):
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

        return FirmwareImage(
            version=version,
            sha256=expected_sha256,
            size=len(data),
            source="manual",
            path=self.image_path,
            original_filename=original_filename,
            uploaded_at=uploaded_at,
            generation=generation,
        )
