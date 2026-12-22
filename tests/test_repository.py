# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Tests for release validation, polling cache, offline mode, and backoff."""

import asyncio
import hashlib
import json

import pytest
from fakes import FakeClock, FakeResponse, FakeSession

from custom_components.home_ventilation.const import (
    EXPECTED_CORE,
    EXPECTED_FQBN,
    REQUIRED_ASSETS,
    STATUS_CHECKSUM_MISMATCH,
    STATUS_OFFLINE,
)
from custom_components.home_ventilation.models import InstallationError
from custom_components.home_ventilation.repository import (
    GitHubRepository,
    RepositoryError,
    RepositoryPoller,
)

REPOSITORY_URL = "https://github.com/example/project"


def _urls(version: str) -> dict[str, str]:
    tag = f"v{version}"
    base = "https://github.com/example/project"
    return {
        "lightweight": f"{base}/releases/latest/download/version.txt",
        "api": f"https://api.github.com/repos/example/project/releases/tags/{tag}",
        **{name: f"{base}/releases/download/{tag}/{name}" for name in REQUIRED_ASSETS},
    }


def _valid_session(
    version: str = "2.0.0", firmware: bytes = b"firmware-image"
) -> FakeSession:
    urls = _urls(version)
    tag = f"v{version}"
    digest = hashlib.sha256(firmware).hexdigest()
    metadata = {
        "version": version,
        "tag": tag,
        "sha256": digest,
        "fqbn": EXPECTED_FQBN,
        "core": EXPECTED_CORE,
    }
    release = {
        "draft": False,
        "prerelease": False,
        "tag_name": tag,
        "name": tag,
        "html_url": f"https://github.com/example/project/releases/tag/{tag}",
        "assets": [
            {"name": name, "browser_download_url": urls[name]}
            for name in REQUIRED_ASSETS
        ],
    }
    session = FakeSession()
    session.add(urls["lightweight"], FakeResponse(body=f"{version}\n"))
    session.add(urls["api"], FakeResponse(body=release))
    session.add(urls["version.txt"], FakeResponse(body=f"{version}\n"))
    session.add(
        urls["firmware.bin.sha256"],
        FakeResponse(body=f"{digest}  firmware.bin\n"),
    )
    session.add(urls["build-metadata.json"], FakeResponse(body=metadata))
    session.add(urls["firmware.bin"], FakeResponse(body=firmware, chunk_size=3))
    return session


def test_verified_release_and_lightweight_cache() -> None:
    """Verify all assets before offering and avoid full API on an unchanged version."""

    async def run() -> None:
        session = _valid_session()
        repository = GitHubRepository(session, REPOSITORY_URL)  # type: ignore[arg-type]
        candidate = await repository.async_poll()
        assert candidate is not None
        assert candidate.image.version == "2.0.0"
        assert candidate.image.data == b"firmware-image"
        api_url = _urls("2.0.0")["api"]
        assert sum(request.url == api_url for request in session.requests) == 1
        assert all(
            "Authorization" not in request.headers for request in session.requests
        )
        assert all(
            request.headers["X-GitHub-Api-Version"] == "2022-11-28"
            for request in session.requests
        )

        cached = await repository.async_poll()
        assert cached == candidate
        assert sum(request.url == api_url for request in session.requests) == 1
        assert (
            sum(
                request.url == _urls("2.0.0")["lightweight"]
                for request in session.requests
            )
            == 2
        )

    asyncio.run(run())


def test_pre_release_404_and_offline_zero_contact() -> None:
    """Treat lightweight 404 as no candidate and disabled mode as zero I/O."""

    async def run() -> None:
        session = FakeSession()
        repository = GitHubRepository(session, REPOSITORY_URL)  # type: ignore[arg-type]
        assert await repository.async_poll() is None
        assert len(session.requests) == 1
        repository.set_enabled(False)
        assert await repository.async_poll() is None
        assert len(session.requests) == 1

    asyncio.run(run())


def test_checksum_failure_never_offers_candidate() -> None:
    """Fail closed when downloaded bytes do not match signed-out metadata."""

    async def run() -> None:
        session = _valid_session()
        urls = _urls("2.0.0")
        session.add(urls["firmware.bin"], FakeResponse(body=b"tampered"))
        repository = GitHubRepository(session, REPOSITORY_URL)  # type: ignore[arg-type]
        with pytest.raises(InstallationError) as caught:
            await repository.async_poll()
        assert caught.value.status == STATUS_CHECKSUM_MISMATCH
        assert repository.candidate is None

    asyncio.run(run())


def test_missing_asset_and_rate_limit_backoff() -> None:
    """Require every asset and honor server-directed rate-limit delays."""

    async def run() -> None:
        session = _valid_session()
        urls = _urls("2.0.0")
        release = {
            "draft": False,
            "prerelease": False,
            "tag_name": "v2.0.0",
            "assets": [],
        }
        session.add(urls["api"], FakeResponse(body=release))
        repository = GitHubRepository(session, REPOSITORY_URL)  # type: ignore[arg-type]
        with pytest.raises(RepositoryError):
            await repository.async_poll()

        limited = FakeSession()
        limited.add(
            urls["lightweight"],
            FakeResponse(403, headers={"Retry-After": "120"}),
        )
        limited_repository = GitHubRepository(limited, REPOSITORY_URL)  # type: ignore[arg-type]
        errors: list[str | None] = []
        clock = FakeClock()
        poller = RepositoryPoller(
            limited_repository,
            lambda candidate: None,
            errors.append,
            sleep=clock.sleep,
            jitter=lambda maximum: 0,
        )
        poller.async_start()
        for _ in range(6):
            await asyncio.sleep(0)
        await poller.async_stop()
        assert clock.delays == [120.0]
        assert errors == [STATUS_OFFLINE]

    asyncio.run(run())


def test_metadata_must_match_tag_version_and_build() -> None:
    """Reject a metadata version/tag/FQBN/core mismatch."""

    async def run() -> None:
        session = _valid_session()
        urls = _urls("2.0.0")
        digest = hashlib.sha256(b"firmware-image").hexdigest()
        metadata = {
            "version": "2.0.1",
            "tag": "v2.0.0",
            "sha256": digest,
            "fqbn": EXPECTED_FQBN,
            "core": EXPECTED_CORE,
        }
        session.add(
            urls["build-metadata.json"], FakeResponse(body=json.dumps(metadata))
        )
        repository = GitHubRepository(session, REPOSITORY_URL)  # type: ignore[arg-type]
        with pytest.raises(RepositoryError):
            await repository.async_poll()

    asyncio.run(run())
