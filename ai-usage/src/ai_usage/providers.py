"""Canonical provider metadata and cross-platform contract constants."""

from __future__ import annotations

from dataclasses import dataclass

CONTRACT_VERSION = 1

# Shared warning and critical usage thresholds across the Plasma widget and macOS app.
ELEVATED_PERCENT = 70
CRITICAL_PERCENT = 85

MARK_PREFIX = "aiusage-mark-"

# Minimal macOS session variables kept when launching the app or its bundled helper.
# Locale LC_* variables are also preserved alongside these keys.
MACOS_BASE_ENV_VARS: tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "LANG",
    "TZ",
    "SSH_AUTH_SOCK",
    "__CF_USER_TEXT_ENCODING",
)

# Configuration path env vars forwarded into the bundled macOS helper (never API keys).
FORWARDED_ENV_VARS: tuple[str, ...] = (
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
)

PLASMOID_ID = "com.nicl9923.aiusage"
MACOS_BUNDLE_ID = "com.nicl9923.aiusage.macos"


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    """Static metadata for one supported AI usage provider."""

    id: str
    display_name: str
    cli: str
    resets_url: str | None = None
    resets_label: str | None = None

    @property
    def mark_filename(self) -> str:
        return f"{MARK_PREFIX}{self.id}.svg"


# Canonical display order shared by the CLI, Plasma widget, and macOS menu bar app.
PROVIDERS: tuple[ProviderSpec, ...] = (
    ProviderSpec(id="codex", display_name="Codex", cli="codex"),
    ProviderSpec(
        id="claude",
        display_name="Claude Code",
        cli="claude",
        resets_url="https://claude.ai/settings/usage",
        resets_label="Check resets on claude.ai",
    ),
    ProviderSpec(id="grok", display_name="Grok", cli="grok"),
    ProviderSpec(id="antigravity", display_name="Antigravity", cli="agy"),
)

PROVIDERS_BY_ID: dict[str, ProviderSpec] = {provider.id: provider for provider in PROVIDERS}
PROVIDER_IDS: tuple[str, ...] = tuple(provider.id for provider in PROVIDERS)
PROVIDER_NAMES: dict[str, str] = {provider.id: provider.display_name for provider in PROVIDERS}
PROVIDER_CLIS: tuple[str, ...] = tuple(provider.cli for provider in PROVIDERS)
