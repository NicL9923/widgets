"""Shared UI acceptance cases and opt-in real CLI checks. Never record a raw response."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ai_usage.models import ProviderUsage, UsageWindow
from ai_usage.providers import CONTRACT_VERSION, PROVIDERS

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "docs/usage.schema.json").read_text())
CASES = json.loads((ROOT / "tests/fixtures/contract_cases.json").read_text())


def valid_report(report):
    if not Draft202012Validator(SCHEMA).is_valid(report):
        return False
    providers = report["providers"]
    return len({p["id"] for p in providers}) == len(providers) and all(
        not p["windows"]
        or any(
            (w["label"], w["usedPercent"]) == (p["primaryLabel"], p["primaryUsedPercent"])
            for w in p["windows"]
        )
        for p in providers
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_shared_contract(case):
    assert valid_report(case["report"]) == case["valid"]


def test_helper_serialization_matches_schema():
    Draft202012Validator.check_schema(SCHEMA)
    provider = ProviderUsage(
        "codex",
        "Codex",
        "codexAppServer",
        "2026-12-11T18:00:00Z",
        (UsageWindow("Weekly", 76, 10080, "2026-12-17T18:00:00Z"),),
        ordinary_usage_allowed=False,
    )
    assert valid_report({"version": CONTRACT_VERSION, "providers": [provider.to_dict()]})


def cli_version(executable):
    try:
        version = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=5,
            check=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    match = re.search(r"\b\d+\.\d+\.\d+\b", version.stdout)
    return match.group() if match else "unknown"


@pytest.mark.parametrize("provider", PROVIDERS, ids=lambda provider: provider.id)
def test_live_contract(provider):
    """Opt in with AI_USAGE_LIVE=1 or a comma-separated list of provider IDs."""
    selected = os.environ.get("AI_USAGE_LIVE", "")
    if selected != "1" and provider.id not in selected.split(","):
        pytest.skip("Set AI_USAGE_LIVE to select signed-in CLIs")
    description = f"{provider.id} {cli_version(provider.cli)}"
    result = subprocess.run(
        [sys.executable, "-m", "ai_usage", "--provider", provider.id, "--no-cache"],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        cwd=ROOT,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=40,
        check=False,
    )
    try:
        report = json.loads(result.stdout)
    except ValueError:
        pytest.fail(f"{description} did not return JSON", pytrace=False)
    if not valid_report(report) or [p["id"] for p in report["providers"]] != [provider.id]:
        pytest.fail(f"{description} produced an invalid report", pytrace=False)
    entry = report["providers"][0]
    if result.returncode or not entry.get("ok") or not entry["windows"]:
        pytest.fail(f"{description} unavailable. Check sign-in and the CLI format.", pytrace=False)
    print(f"{description} via {entry['source']}, {len(entry['windows'])} windows")
