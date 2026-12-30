"""Cross-boundary drift guards for device-battery packaging and udev rules."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from device_battery import __version__, razer

REPO = Path(__file__).resolve().parents[1]


def test_versions_stay_aligned() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    metadata = json.loads((REPO / "plasmoid/metadata.json").read_text(encoding="utf-8"))

    assert pyproject["project"]["version"] == __version__
    assert metadata["KPlugin"]["Version"] == __version__


def test_udev_rules_match_razer_models_registry() -> None:
    rules_text = (REPO / "udev/70-device-battery.rules").read_text(encoding="utf-8")
    rule_ids: set[tuple[int, int]] = set()
    for raw_line in rules_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        vendor_match = re.search(r'ATTRS\{idVendor\}=="([0-9a-fA-F]{4})"', line)
        product_match = re.search(r'ATTRS\{idProduct\}=="([0-9a-fA-F]{4})"', line)
        assert vendor_match is not None and product_match is not None, (
            f"Unparseable udev rule line: {line}"
        )
        rule_ids.add((int(vendor_match.group(1), 16), int(product_match.group(1), 16)))

    expected_ids = {(razer.VENDOR_ID, product_id) for product_id in razer.MODELS}
    assert rule_ids == expected_ids
