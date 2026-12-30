"""Normalized usage shapes shared by probes, cache, and the JSON contract."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from .providers import CONTRACT_VERSION as CONTRACT_VERSION  # noqa: PLC0414 - re-export public contract version

SESSION_WINDOW_MINS = 5 * 60
WEEKLY_WINDOW_MINS = 7 * 24 * 60

PERCENT_TOLERANCE = 0.5
PACE_LEAD_POINTS = 15


def parse_iso_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp, assuming local time when it carries no zone."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    try:
        return parsed.astimezone()
    except (ValueError, OverflowError, OSError):
        # Aware extreme timestamps (for example Go's 0001-01-01T00:00:00Z) can underflow
        # datetime.MINYEAR when converted to a western local timezone; keep the aware
        # instant as-is so downstream UTC comparisons still see it in the past.
        return parsed if parsed.tzinfo is not None else None


def valid_percent(value: Any) -> float | None:
    """Return `value` as a percentage, or None if it is not a credible one.

    An out-of-range reading means we misread the output — a different field, a fraction
    where a percentage was expected, a changed unit. Clamping would turn that mistake
    into a plausible-looking number, so reject it and show nothing for that window
    instead. The small tolerance absorbs a provider reporting a hair over 100.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 100.0 + PERCENT_TOLERANCE:
        return None
    return 0.0 if number == 0.0 else min(100.0, number)


def _require_str(value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected str, got {type(value).__name__}")
    if not allow_empty and not value.strip():
        raise ValueError("expected non-empty string")
    return value


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"expected str or None, got {type(value).__name__}")
    return value


def valid_duration_mins(value: Any) -> int | None:
    """Return `value` as a non-negative whole number of minutes, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # The CLI supplies whole int64 minutes. Check bounds before any float conversion
    # so a malformed JSON integer cannot break serialization of the entire report.
    if not 0 <= value < 2**63 or (isinstance(value, float) and not value.is_integer()):
        return None
    return int(value)


@dataclass(frozen=True, slots=True)
class UsageWindow:
    """A single rate-limit window, e.g. "Session" or "Weekly (Fable)"."""

    label: str
    used_percent: float
    window_duration_mins: int | None = None
    resets_at: str | None = None
    is_primary: bool = False
    rate_limit_reached_type: str | None = None
    # Only account-wide weeklies and Antigravity's Gemini weekly bucket qualify.
    is_weekly_summary: bool = False

    def ahead_of_pace(self, checked_at: datetime | None) -> bool | None:
        """Compare measured usage with an even budget at the time of the reading."""
        reset = parse_iso_datetime(self.resets_at)
        if not self.window_duration_mins or reset is None or checked_at is None:
            return None
        try:
            remaining = (reset.astimezone(UTC) - checked_at.astimezone(UTC)).total_seconds()
        except (ValueError, OverflowError, OSError):
            return None
        duration = self.window_duration_mins * 60
        if not 0 < remaining <= duration:
            return None
        elapsed_percent = 100 * (duration - remaining) / duration
        return self.used_percent >= elapsed_percent + PACE_LEAD_POINTS

    def has_reset(self, now: datetime) -> bool:
        """Whether this window's reset is at or before `now`.

        The one rule for a finished period: a percentage measured in a window that has
        already reset describes a period that is over, so no reading, fresh or cached,
        may carry it. A window with no (or an unreadable) reset time never counts as reset.
        """
        resets = parse_iso_datetime(self.resets_at)
        if resets is None:
            return False
        try:
            if now.tzinfo is None:
                now = now.astimezone()
            return resets.astimezone(UTC) <= now.astimezone(UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            return False

    def to_dict(self, checked_at: datetime | None = None) -> dict[str, Any]:
        payload = {
            "label": self.label,
            "usedPercent": self.used_percent,
            "windowDurationMins": self.window_duration_mins,
            "resetsAt": self.resets_at,
            "isPrimary": self.is_primary,
            "isWeeklySummary": self.is_weekly_summary,
        }
        if self.rate_limit_reached_type is not None:
            payload["rateLimitReachedType"] = self.rate_limit_reached_type
        ahead = self.ahead_of_pace(checked_at)
        if ahead is not None:
            payload["aheadOfPace"] = ahead
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> UsageWindow:
        if not isinstance(raw, dict):
            raise TypeError("window must be a mapping")
        used_percent = valid_percent(raw["usedPercent"])
        if used_percent is None:
            raise ValueError("invalid usedPercent")
        raw_duration = raw.get("windowDurationMins")
        duration = None
        if raw_duration is not None:
            duration = valid_duration_mins(raw_duration)
            if duration is None:
                raise ValueError("invalid windowDurationMins")
        weekly = raw.get("isWeeklySummary")
        if weekly is not None and not isinstance(weekly, bool):
            raise TypeError("isWeeklySummary must be a bool or null")
        if weekly and duration not in (None, WEEKLY_WINDOW_MINS):
            raise ValueError("invalid weekly duration")
        raw_primary = raw.get("isPrimary", False)
        if not isinstance(raw_primary, bool):
            raise TypeError("isPrimary must be a bool")
        return cls(
            label=_require_str(raw["label"]),
            used_percent=used_percent,
            window_duration_mins=duration,
            resets_at=_optional_str(raw.get("resetsAt")),
            is_primary=raw_primary,
            is_weekly_summary=weekly is True,
            rate_limit_reached_type=_optional_str(raw.get("rateLimitReachedType")),
        )


@dataclass(frozen=True, slots=True)
class ResetCredit:
    """A banked Codex rate-limit reset."""

    title: str
    expires_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "expiresAt": self.expires_at}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ResetCredit:
        if not isinstance(raw, dict):
            raise TypeError("reset credit must be a mapping")
        return cls(
            title=_require_str(raw["title"]),
            expires_at=_optional_str(raw.get("expiresAt")),
        )


@dataclass(frozen=True, slots=True)
class BankedResets:
    """Summary and details for Codex reset credits."""

    available_count: int
    credits: tuple[ResetCredit, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "availableCount": self.available_count,
            "credits": [credit.to_dict() for credit in self.credits],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BankedResets:
        if not isinstance(raw, dict):
            raise TypeError("bankedResets must be a mapping")
        count = raw["availableCount"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("invalid availableCount")
        raw_credits = raw.get("credits", [])
        if not isinstance(raw_credits, list):
            raise TypeError("credits must be a list")
        return cls(
            available_count=count,
            credits=tuple(ResetCredit.from_dict(credit) for credit in raw_credits),
        )


@dataclass(frozen=True, slots=True)
class ProviderUsage:
    """Everything the widget needs to render one provider."""

    id: str
    display_name: str
    source: str
    checked_at: str
    windows: tuple[UsageWindow, ...]
    banked_resets: BankedResets | None = None
    error: str | None = None
    stale: bool = False
    ordinary_usage_allowed: bool | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and not self.stale and bool(self.windows)

    @property
    def has_reading(self) -> bool:
        """Whether this provider still has usage data the widget can display.

        A failed refresh may carry the last successful windows alongside its error.  That
        reading is stale, but it is still more useful than an empty panel.
        """
        return bool(self.windows)

    @property
    def primary_window(self) -> UsageWindow | None:
        """The primary detail window in the v1 report, independent of the weekly ring.

        Prefers the window explicitly flagged by the provider, then the shortest
        window (the one that bites first), then whatever is most consumed.
        """
        if not self.windows:
            return None
        for window in self.windows:
            if window.is_primary:
                return window
        with_duration = [w for w in self.windows if w.window_duration_mins]
        if with_duration:
            return min(with_duration, key=lambda w: (w.window_duration_mins, -w.used_percent))
        return max(self.windows, key=lambda w: w.used_percent)

    @property
    def max_used_percent(self) -> float:
        return max((w.used_percent for w in self.windows), default=0.0)

    def as_stale(self) -> ProviderUsage:
        return replace(self, stale=True)

    def without_reset_windows(self, now: datetime) -> ProviderUsage:
        """Return a copy with windows whose reset time is at or before `now` removed."""
        current = tuple(window for window in self.windows if not window.has_reset(now))
        return self if len(current) == len(self.windows) else replace(self, windows=current)

    def to_dict(self) -> dict[str, Any]:
        primary = self.primary_window
        checked = parse_iso_datetime(self.checked_at) if self.ok else None
        payload = {
            "id": self.id,
            "displayName": self.display_name,
            "ok": self.ok,
            "hasReading": self.has_reading,
            "error": self.error,
            "stale": self.stale,
            "source": self.source,
            "checkedAt": self.checked_at,
            "primaryUsedPercent": primary.used_percent if primary else None,
            "primaryLabel": primary.label if primary else None,
            "maxUsedPercent": self.max_used_percent if self.windows else None,
            "windows": [w.to_dict(checked) for w in self.windows],
            "bankedResets": self.banked_resets.to_dict() if self.banked_resets else None,
        }
        if self.ordinary_usage_allowed is not None:
            payload["ordinaryUsageAllowed"] = self.ordinary_usage_allowed
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ProviderUsage:
        if not isinstance(raw, dict):
            raise TypeError("provider usage must be a mapping")
        raw_windows = raw.get("windows", [])
        if not isinstance(raw_windows, list):
            raise TypeError("windows must be a list")
        raw_banked = raw.get("bankedResets")
        allowed = raw.get("ordinaryUsageAllowed")
        if allowed is not None and not isinstance(allowed, bool):
            raise TypeError("ordinaryUsageAllowed must be a bool or null")
        raw_stale = raw.get("stale", False)
        if not isinstance(raw_stale, bool):
            raise TypeError("stale must be a bool")
        return cls(
            id=_require_str(raw["id"]),
            display_name=_require_str(raw["displayName"]),
            source=_require_str(raw.get("source", ""), allow_empty=True),
            checked_at=_require_str(raw.get("checkedAt", ""), allow_empty=True),
            windows=tuple(UsageWindow.from_dict(w) for w in raw_windows),
            banked_resets=BankedResets.from_dict(raw_banked) if raw_banked is not None else None,
            error=_optional_str(raw.get("error")),
            stale=raw_stale,
            ordinary_usage_allowed=allowed,
        )


ALL_WINDOWS_RESET_ERROR = (
    "every reported window has already reset; waiting for the provider to start the new period"
)


def without_finished_windows(usage: ProviderUsage, now: datetime) -> ProviderUsage:
    """Drop windows that have reset by `now`, explaining an emptied reading.

    The last guard before output: a window can reset while a probe runs or while a
    refresh waits on another one, after every earlier check passed.
    """
    pruned = usage.without_reset_windows(now)
    if pruned is usage or pruned.windows:
        return pruned
    return replace(pruned, error=usage.error or ALL_WINDOWS_RESET_ERROR)


def failed(provider_id: str, display_name: str, checked_at: str, error: str) -> ProviderUsage:
    return ProviderUsage(
        id=provider_id,
        display_name=display_name,
        source="",
        checked_at=checked_at,
        windows=(),
        error=error,
    )
