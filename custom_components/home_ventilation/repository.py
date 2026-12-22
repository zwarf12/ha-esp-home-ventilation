# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Safe tagged-release polling and verified firmware downloads."""

from __future__ import annotations

import asyncio
import json
import random
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .const import (
    EXPECTED_CORE,
    EXPECTED_FQBN,
    GITHUB_API_VERSION,
    HTTP_TIMEOUT_SECONDS,
    MAX_CHECKSUM_SIZE,
    MAX_FIRMWARE_SIZE,
    MAX_METADATA_SIZE,
    MAX_REPOSITORY_BACKOFF_SECONDS,
    MAX_VERSION_RESPONSE_SIZE,
    POLL_INTERVAL_SECONDS,
    POLL_JITTER_SECONDS,
    REQUIRED_ASSETS,
    STATUS_OFFLINE,
    USER_AGENT,
)
from .images import valid_sha256, verify_image_bytes
from .models import FirmwareImage, InstallationError, ReleaseCandidate
from .version import parse_version

_REPOSITORY_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")
_MAX_RELEASE_RESPONSE_SIZE = 1024 * 1024


def parse_repository_url(value: str) -> tuple[str, str]:
    """Validate an HTTPS GitHub owner/repo URL and return its two segments."""
    try:
        parsed = urlsplit(value)
        segments = parsed.path.split("/")[1:]
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
            or len(segments) != 2
            or not all(_REPOSITORY_SEGMENT.fullmatch(part) for part in segments)
        ):
            raise ValueError("Invalid repository URL")
        return segments[0], segments[1]
    except (ValueError, UnicodeError) as err:
        raise ValueError(
            "Repository must be an HTTPS github.com/owner/repo URL"
        ) from err


class RepositoryError(Exception):
    """A safe repository failure, optionally with server-directed backoff."""

    def __init__(
        self, status: str = STATUS_OFFLINE, retry_after: float | None = None
    ) -> None:
        """Store a stable status and optional delay, never response secrets."""
        super().__init__(status)
        self.status = status
        self.retry_after = retry_after


def _retry_delay(headers: Any, now: float) -> float | None:
    """Honor Retry-After and x-ratelimit-reset, returning the later delay."""
    delays: list[float] = []
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        try:
            delays.append(max(0.0, float(retry_after)))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(retry_after)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                delays.append(max(0.0, parsed.timestamp() - now))
            except (TypeError, ValueError, OverflowError):
                pass
    reset = headers.get("x-ratelimit-reset")
    if reset is not None:
        try:
            delays.append(max(0.0, float(reset) - now))
        except ValueError:
            pass
    return max(delays) if delays else None


class GitHubRepository:
    """Download and validate releases through HA's shared aiohttp session."""

    def __init__(self, session: aiohttp.ClientSession, repository_url: str) -> None:
        """Initialize repository URLs and cache no unverified candidate."""
        self.owner, self.repo = parse_repository_url(repository_url)
        self.session = session
        self.enabled = True
        self._candidate: ReleaseCandidate | None = None
        self._headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        self._timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)

    @property
    def candidate(self) -> ReleaseCandidate | None:
        """Return the last fully verified candidate."""
        return self._candidate

    def set_enabled(self, enabled: bool) -> None:
        """Fail closed when disabled and forget any offered candidate."""
        self.enabled = enabled
        if not enabled:
            self._candidate = None

    def _lightweight_url(self) -> str:
        return (
            f"https://github.com/{self.owner}/{self.repo}/releases/latest/"
            "download/version.txt"
        )

    def _api_url(self, version: str) -> str:
        return (
            f"https://api.github.com/repos/{self.owner}/{self.repo}/"
            f"releases/tags/v{version}"
        )

    def _asset_url(self, tag: str, name: str) -> str:
        return (
            f"https://github.com/{self.owner}/{self.repo}/releases/"
            f"download/{tag}/{name}"
        )

    async def _get_bytes(self, url: str, limit: int) -> bytes | None:
        if not self.enabled:
            return None
        try:
            async with self.session.get(
                url, headers=self._headers, timeout=self._timeout
            ) as response:
                if response.status in (403, 429):
                    raise RepositoryError(
                        retry_after=_retry_delay(
                            response.headers, datetime.now(UTC).timestamp()
                        )
                    )
                if response.status == 404:
                    return None
                if response.status != 200:
                    raise RepositoryError()
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.content.iter_chunked(4096):
                    size += len(chunk)
                    if size > limit:
                        raise RepositoryError()
                    chunks.append(chunk)
                if not self.enabled:
                    return None
                return b"".join(chunks)
        except RepositoryError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise RepositoryError() from err

    @staticmethod
    def _decode_version(data: bytes) -> str:
        try:
            version = data.decode("utf-8").strip()
            parse_version(version)
            return version
        except (UnicodeDecodeError, ValueError) as err:
            raise RepositoryError() from err

    async def async_poll(self) -> ReleaseCandidate | None:
        """Poll lightweight version first; fetch the full API only on change."""
        if not self.enabled:
            return None
        data = await self._get_bytes(self._lightweight_url(), MAX_VERSION_RESPONSE_SIZE)
        if data is None:
            if not self.enabled:
                return None
            # Expected before the first tagged release: clear, but keep polling.
            self._candidate = None
            return None
        version = self._decode_version(data)
        if self._candidate is not None and self._candidate.image.version == version:
            return self._candidate

        release_data = await self._get_bytes(
            self._api_url(version), _MAX_RELEASE_RESPONSE_SIZE
        )
        if release_data is None:
            raise RepositoryError()
        try:
            release = json.loads(release_data)
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise RepositoryError() from err
        tag = f"v{version}"
        if (
            not isinstance(release, dict)
            or release.get("draft") is not False
            or release.get("prerelease") is not False
            or release.get("tag_name") != tag
            or not isinstance(release.get("assets"), list)
        ):
            raise RepositoryError()

        assets: dict[str, str] = {}
        for asset in release["assets"]:
            if not isinstance(asset, dict):
                raise RepositoryError()
            name = asset.get("name")
            url = asset.get("browser_download_url")
            if name in REQUIRED_ASSETS:
                if not isinstance(url, str) or url != self._asset_url(tag, name):
                    raise RepositoryError()
                assets[name] = url
        if set(assets) != set(REQUIRED_ASSETS):
            raise RepositoryError()

        downloaded: dict[str, bytes] = {}
        limits = {
            "version.txt": MAX_VERSION_RESPONSE_SIZE,
            "firmware.bin.sha256": MAX_CHECKSUM_SIZE,
            "build-metadata.json": MAX_METADATA_SIZE,
            "firmware.bin": MAX_FIRMWARE_SIZE + 1,
        }
        for name in (
            "version.txt",
            "firmware.bin.sha256",
            "build-metadata.json",
            "firmware.bin",
        ):
            asset_data = await self._get_bytes(assets[name], limits[name])
            if asset_data is None:
                raise RepositoryError()
            downloaded[name] = asset_data

        asset_version = self._decode_version(downloaded["version.txt"])
        if asset_version != version:
            raise RepositoryError()
        try:
            checksum_text = downloaded["firmware.bin.sha256"].decode("ascii").strip()
            checksum_parts = checksum_text.split()
            metadata = json.loads(downloaded["build-metadata.json"])
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise RepositoryError() from err
        if (
            not checksum_parts
            or not valid_sha256(checksum_parts[0])
            or len(checksum_parts) > 2
            or (
                len(checksum_parts) == 2
                and checksum_parts[1].lstrip("*") != "firmware.bin"
            )
            or not isinstance(metadata, dict)
        ):
            raise RepositoryError()
        sha256 = checksum_parts[0]
        if (
            metadata.get("version") != version
            or metadata.get("tag") != tag
            or metadata.get("sha256") != sha256
            or metadata.get("fqbn") != EXPECTED_FQBN
            or metadata.get("core") != EXPECTED_CORE
        ):
            raise RepositoryError()

        firmware = downloaded["firmware.bin"]
        # Verification is completed before this candidate can be offered.
        verify_image_bytes(firmware, version, sha256)
        expected_release_url = (
            f"https://github.com/{self.owner}/{self.repo}/releases/tag/{tag}"
        )
        release_url = release.get("html_url", expected_release_url)
        if release_url != expected_release_url:
            raise RepositoryError()
        name = release.get("name")
        if not isinstance(name, str) or len(name) > 255:
            name = tag
        self._candidate = ReleaseCandidate(
            image=FirmwareImage(
                version=version,
                sha256=sha256,
                size=len(firmware),
                source="github",
                data=firmware,
                release_url=release_url,
            ),
            tag=tag,
            release_url=release_url,
            name=name,
        )
        return self._candidate


class RepositoryPoller:
    """Own the six-hour poller, jitter, backoff, and immediate suspension."""

    def __init__(
        self,
        repository: GitHubRepository,
        on_candidate: Callable[[ReleaseCandidate | None], None],
        on_error: Callable[[str | None], None],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[int], int] = lambda maximum: random.randint(0, maximum),
    ) -> None:
        """Initialize injectable timing for deterministic tests."""
        self.repository = repository
        self.on_candidate = on_candidate
        self.on_error = on_error
        self._sleep = sleep
        self._jitter = jitter
        self._task: asyncio.Task[None] | None = None
        self._suspended = False

    def async_start(self) -> None:
        """Start one poller if running and not suspended."""
        if not self._suspended and (self._task is None or self._task.done()):
            self.repository.set_enabled(True)
            self._task = asyncio.create_task(self._run())

    async def async_stop(self) -> None:
        """Cancel the poller and any in-flight HTTP request immediately."""
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def async_set_suspended(self, suspended: bool) -> None:
        """Suspend all repository contact, or resume one fresh poller."""
        self._suspended = suspended
        self.repository.set_enabled(not suspended)
        if suspended:
            self.on_candidate(None)
            await self.async_stop()
        else:
            self.async_start()

    async def _run(self) -> None:
        failures = 0
        while True:
            delay = POLL_INTERVAL_SECONDS + self._jitter(POLL_JITTER_SECONDS)
            try:
                candidate = await self.repository.async_poll()
                self.on_candidate(candidate)
                self.on_error(None)
                failures = 0
            except asyncio.CancelledError:
                raise
            except InstallationError as err:
                failures += 1
                self.on_error(err.status)
                delay = min(MAX_REPOSITORY_BACKOFF_SECONDS, 300 * (2 ** (failures - 1)))
            except RepositoryError as err:
                failures += 1
                self.on_error(err.status)
                if err.retry_after is not None:
                    delay = max(1.0, err.retry_after)
                else:
                    delay = min(
                        MAX_REPOSITORY_BACKOFF_SECONDS, 300 * (2 ** (failures - 1))
                    )
            except Exception:  # noqa: BLE001 - fail closed at the task boundary
                # Image validation and malformed data fail closed without secrets.
                failures += 1
                self.on_error(STATUS_OFFLINE)
                delay = min(MAX_REPOSITORY_BACKOFF_SECONDS, 300 * (2 ** (failures - 1)))
            await self._sleep(delay)
