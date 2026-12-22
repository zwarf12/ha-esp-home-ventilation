# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 zwarf12
"""Validate integration/HACS metadata, translations, and SPDX headers."""

import json
from pathlib import Path
from struct import unpack

from custom_components.home_ventilation.const import ERROR_KEYS, INTEGRATION_VERSION

ROOT = Path(__file__).parents[1]
INTEGRATION = ROOT / "custom_components" / "home_ventilation"


def test_manifest_and_hacs_metadata() -> None:
    """Check required HA/HACS fields and the pinned integration version."""
    manifest = json.loads((INTEGRATION / "manifest.json").read_text())
    assert manifest["domain"] == "home_ventilation"
    assert manifest["version"] == "2.0.0"
    assert INTEGRATION_VERSION == manifest["version"]
    assert manifest["dependencies"] == ["mqtt", "file_upload"]
    assert manifest["config_flow"] is True
    assert manifest["single_config_entry"] is True
    assert manifest["iot_class"] == "local_push"
    assert manifest["requirements"] == []
    assert json.loads((ROOT / "hacs.json").read_text()) == {
        "name": "Home Ventilation",
        "content_in_root": False,
        "homeassistant": "2026.11.0",
        "render_readme": True,
    }


def test_hacs_brand_icon() -> None:
    """Provide the local 256px icon required by the HACS brands validator."""
    data = (INTEGRATION / "brand" / "icon.png").read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert unpack(">II", data[16:24]) == (256, 256)


def test_translation_coverage_and_sync() -> None:
    """Cover every stable installation error and the entity name."""
    strings = json.loads((INTEGRATION / "strings.json").read_text())
    english = json.loads((INTEGRATION / "translations" / "en.json").read_text())
    assert english == strings
    assert set(ERROR_KEYS) <= set(strings["exceptions"])
    assert strings["entity"]["update"]["firmware_update"]["name"]
    assert "firmware_file" in strings["options"]["step"]["manual_image"]["data"]


def test_spdx_on_every_python_file() -> None:
    """Require the license and copyright header on integration and test code."""
    files = sorted(INTEGRATION.glob("*.py")) + sorted((ROOT / "tests").glob("*.py"))
    assert files
    for path in files:
        lines = path.read_text().splitlines()
        assert lines[0] == "# SPDX-License-Identifier: GPL-3.0-or-later", path
        assert lines[1] == "# Copyright (C) 2026 zwarf12", path
