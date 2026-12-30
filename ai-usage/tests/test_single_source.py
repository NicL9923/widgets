"""Cross-boundary drift guards keeping Python, Plasma QML/JS, macOS Swift, and packaging aligned.

Each platform ships independently (Plasma installs `plasmoid/`, macOS compiles `macos/*.swift`
alongside a bundled copy of `src/ai_usage/`), so thin boundary declarations stay per-language.
These tests read the real source files and fail immediately if any provider list, threshold,
contract version, version string, env allowlist, or identifier drifts out of sync.
"""

from __future__ import annotations

import json
import re
import tomllib
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_usage import __version__, cli, models, probes
from ai_usage.providers import (
    CONTRACT_VERSION,
    CRITICAL_PERCENT,
    ELEVATED_PERCENT,
    FORWARDED_ENV_VARS,
    MACOS_BASE_ENV_VARS,
    MARK_PREFIX,
    PLASMOID_ID,
    PROVIDER_IDS,
    PROVIDER_NAMES,
    PROVIDERS,
)

REPO = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (REPO / relative).read_text(encoding="utf-8")


def _extract_js_providers(source: str) -> list[dict[str, str]]:
    block_match = re.search(r"var PROVIDERS\s*=\s*\[(.*?)\];", source, re.DOTALL)
    assert block_match is not None, "PROVIDERS array missing from UsageState.js"
    entries: list[dict[str, str]] = []
    for object_match in re.finditer(r"\{([^}]+)\}", block_match.group(1)):
        fields = dict(re.findall(r'(\w+)\s*:\s*"([^"]*)"', object_match.group(1)))
        entries.append(fields)
    return entries


def _extract_swift_providers(source: str) -> list[dict[str, str | None]]:
    block_match = re.search(
        r"static let all\s*=\s*\[(.*?)\]\s*\n\s*static let allIDs", source, re.DOTALL
    )
    assert block_match is not None, "UsageProvider.all missing from AIUsageApp.swift"
    block = block_match.group(1)
    entries: list[dict[str, str | None]] = []
    marker = "UsageProvider("
    pos = 0
    while True:
        start = block.find(marker, pos)
        if start == -1:
            break
        depth = 0
        index = start + len(marker) - 1
        while index < len(block):
            char = block[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    break
            index += 1
        assert depth == 0, "Unbalanced parentheses in UsageProvider.all"
        body = block[start + len(marker) : index]
        pos = index + 1
        id_match = re.search(r'id:\s*"([^"]+)"', body)
        name_match = re.search(r'name:\s*"([^"]+)"', body)
        url_match = re.search(r'resetsURL:\s*URL\(string:\s*"([^"]+)"\)', body)
        label_match = re.search(r'resetsLabel:\s*"([^"]+)"', body)
        assert id_match and name_match, f"Unparseable UsageProvider entry: {body}"
        entries.append(
            {
                "id": id_match.group(1),
                "name": name_match.group(1),
                "resets_url": url_match.group(1) if url_match else None,
                "resets_label": label_match.group(1) if label_match else None,
            }
        )
    return entries


def test_python_modules_derive_from_provider_registry() -> None:
    assert tuple(cli.ALL_PROVIDERS) == PROVIDER_IDS
    assert tuple(probes.PROBES) == PROVIDER_IDS
    assert probes.PROVIDER_NAMES == PROVIDER_NAMES


def test_plasmoid_state_and_config_match_provider_registry() -> None:
    js = _read("plasmoid/contents/ui/UsageState.js")
    assert int(re.search(r"var CONTRACT_VERSION\s*=\s*(\d+);", js).group(1)) == CONTRACT_VERSION
    assert int(re.search(r"var ELEVATED_PERCENT\s*=\s*(\d+);", js).group(1)) == ELEVATED_PERCENT
    assert int(re.search(r"var CRITICAL_PERCENT\s*=\s*(\d+);", js).group(1)) == CRITICAL_PERCENT
    assert re.search(r'var MARK_PREFIX\s*=\s*"([^"]+)";', js).group(1) == MARK_PREFIX

    js_providers = _extract_js_providers(js)
    assert [(p["id"], p["displayName"]) for p in js_providers] == [
        (p.id, p.display_name) for p in PROVIDERS
    ]
    assert [(p["resetsUrl"] or None, p["resetsLabel"] or None) for p in js_providers] == [
        (p.resets_url, p.resets_label) for p in PROVIDERS
    ]

    # Every provider config key declared in UsageState.js must exist in main.xml,
    # and every enabledKey must be editable via configGeneral.qml.
    root = ET.fromstring(_read("plasmoid/contents/config/main.xml"))  # noqa: S314 - local repo kcfg
    declared_keys = {
        entry.attrib["name"]
        for entry in root.iter()
        if entry.tag.endswith("entry") and "name" in entry.attrib
    }
    config_qml = _read("plasmoid/contents/ui/configGeneral.qml")
    cfg_aliases = set(re.findall(r"property alias cfg_(\w+)\s*:", config_qml))
    for entry in js_providers:
        assert entry["enabledKey"] in declared_keys
        assert entry["panelKey"] in declared_keys
        assert entry["enabledKey"] in cfg_aliases

    # Bundled marks must match the exact set of registered providers with the required prefix.
    icons_dir = REPO / "plasmoid/contents/icons"
    actual_icons = {path.name for path in icons_dir.iterdir() if path.is_file()}
    assert actual_icons == {provider.mark_filename for provider in PROVIDERS}


def test_macos_swift_constants_match_python_registry() -> None:
    usage_swift = _read("macos/Usage.swift")
    app_swift = _read("macos/AIUsageApp.swift")
    icon_swift = _read("macos/MenuBarIcon.swift")

    version_match = re.search(r"static let contractVersion\s*=\s*(\d+)", usage_swift)
    elevated_match = re.search(r"static let elevatedThreshold\s*=\s*(\d+(?:\.\d+)?)", usage_swift)
    critical_match = re.search(r"static let criticalThreshold\s*=\s*(\d+(?:\.\d+)?)", usage_swift)
    assert version_match and elevated_match and critical_match
    assert int(version_match.group(1)) == CONTRACT_VERSION
    assert float(elevated_match.group(1)) == ELEVATED_PERCENT
    assert float(critical_match.group(1)) == CRITICAL_PERCENT

    base_env_block = re.search(
        r"static let baseEnvironmentKeys\s*=\s*\[(.*?)\]", usage_swift, re.DOTALL
    )
    assert base_env_block is not None
    swift_base_env_keys = tuple(re.findall(r'"([^"]+)"', base_env_block.group(1)))
    assert swift_base_env_keys == MACOS_BASE_ENV_VARS

    env_block = re.search(
        r"static let forwardedEnvironmentKeys\s*=\s*\[(.*?)\]", usage_swift, re.DOTALL
    )
    assert env_block is not None
    swift_env_keys = tuple(re.findall(r'"([^"]+)"', env_block.group(1)))
    assert swift_env_keys == FORWARDED_ENV_VARS

    swift_providers = _extract_swift_providers(app_swift)
    assert [(p["id"], p["name"]) for p in swift_providers] == [
        (p.id, p.display_name) for p in PROVIDERS
    ]
    assert [(p["resets_url"], p["resets_label"]) for p in swift_providers] == [
        (p.resets_url, p.resets_label) for p in PROVIDERS
    ]

    assert re.search(r'static let markPrefix\s*=\s*"([^"]+)"', icon_swift).group(1) == MARK_PREFIX


def test_versions_and_package_ids_stay_aligned() -> None:
    pyproject = tomllib.loads(_read("pyproject.toml"))
    assert pyproject["project"]["version"] == __version__

    metadata = json.loads(_read("plasmoid/metadata.json"))
    assert metadata["KPlugin"]["Version"] == __version__
    assert metadata["KPlugin"]["Id"] == PLASMOID_ID

    install_sh = _read("scripts/install.sh")
    assert "plasmoid/metadata.json" in install_sh


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-08-04T20:00:00+00:00", datetime(2026, 8, 4, 20, 0, tzinfo=UTC)),
        ("2026-08-04T20:00:00Z", datetime(2026, 8, 4, 20, 0, tzinfo=UTC)),
        ("", None),
        ("not-a-timestamp", None),
        (None, None),
        (12345, None),
    ],
)
def test_parse_iso_datetime_handles_valid_and_invalid_inputs(
    raw: object, expected: datetime | None
) -> None:
    assert models.parse_iso_datetime(raw) == expected


def test_parse_iso_datetime_localizes_naive_timestamps() -> None:
    parsed = models.parse_iso_datetime("2026-08-04T20:00:00")
    assert parsed is not None
    assert parsed.tzinfo is not None
