# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Strict semantic version parsing for firmware releases."""

from __future__ import annotations

import re

_VERSION_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")


def parse_version(value: str) -> tuple[int, int, int]:
    """Parse strict X.Y.Z, rejecting suffixes and leading zeroes."""
    if not isinstance(value, str) or (match := _VERSION_RE.fullmatch(value)) is None:
        raise ValueError("Version must be strict X.Y.Z")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def is_valid_version(value: object) -> bool:
    """Return whether value is a strict semantic version string."""
    try:
        parse_version(value)  # type: ignore[arg-type]
    except ValueError:
        return False
    return True


def is_newer(candidate: str, installed: str) -> bool:
    """Return whether candidate is strictly newer than installed."""
    return parse_version(candidate) > parse_version(installed)
