# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Tests for strict firmware versions."""

import pytest

from custom_components.home_ventilation.version import (
    is_newer,
    is_valid_version,
    parse_version,
)


def test_strict_versionParsing() -> None:
    """Accept only canonical X.Y.Z versions."""
    assert parse_version("0.0.0") == (0, 0, 0)
    assert parse_version("2.10.3") == (2, 10, 3)
    assert is_valid_version("10.20.30")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "1",
        "1.2",
        "1.2.3.4",
        "01.2.3",
        "1.02.3",
        "1.2.03",
        "v1.2.3",
        "1.2.3-rc1",
        " 1.2.3",
        123,
    ],
)
def test_invalid_versions(value: object) -> None:
    """Reject suffixes, whitespace, missing parts, and leading zeroes."""
    assert not is_valid_version(value)
    with pytest.raises(ValueError):
        parse_version(value)  # type: ignore[arg-type]


def test_strict_comparison() -> None:
    """Compare numerically rather than lexicographically."""
    assert is_newer("2.0.0", "1.9.9")
    assert is_newer("1.10.0", "1.9.9")
    assert not is_newer("1.0.0", "1.0.0")
    assert not is_newer("1.0.0", "1.0.1")
