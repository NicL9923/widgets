"""Parsers turning raw CLI output into normalized usage windows.

The Claude and Codex parsers began as Python ports of Nicolas Layne's unmerged
pingdotgg/t3code PR #4326 (`apps/server/src/provider/providerUsageLimits.ts`).

Every parser fails closed: unrecognized, malformed, or changed output yields no windows
rather than a wrong number. A missing bar is recoverable; a lying bar is not. That includes
partial changes: if any window the provider reported cannot be parsed, the whole reading
fails instead of returning the rest, so a dropped window never reads as "no limit".
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import (
    SESSION_WINDOW_MINS,
    WEEKLY_WINDOW_MINS,
    BankedResets,
    ProviderUsage,
    ResetCredit,
    UsageWindow,
    parse_iso_datetime,
    valid_duration_mins,
    valid_percent,
    without_finished_windows,
)

MONTH_NUMBERS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

# Matches e.g. "Current session: 3% used · resets Aug 5, 1am (America/Chicago)"
# and         "Current week (Fable): 12.5% used - resets Aug 11, 1:30pm (America/Chicago)"
CLAUDE_WINDOW_RE = re.compile(
    r"^Current (session|week(?: \([^)]+\))?):\s*(\d{1,3}(?:\.\d+)?)% used\s*[\u00b7-]\s*"
    # 2.1.346 adds a day marker on weekly rows. Never parse activity stats as limits.
    r"(?:(day [1-7] of 7)\s*[\u00b7-]\s*)?"
    # Claude Code 2.1.317 changed "Nov 3, 12:30pm" to "Nov 3 at 12:30pm"; accept both.
    r"resets ([A-Za-z]{3,9}) (\d{1,2})(?:,| at) (\d{1,2})(?::(\d{2}))?(am|pm) \(([^)]+)\)$",
    re.IGNORECASE | re.MULTILINE,
)
# Anything that starts like a window line. Each one must also match CLAUDE_WINDOW_RE, or
# the format changed under us and the reading cannot be trusted to be complete.
CLAUDE_WINDOW_LINE_RE = re.compile(r"^\s*Current (?:session|week)\b", re.IGNORECASE | re.MULTILINE)


# A reset may land up to this far past one full window from the probe. It absorbs clock
# skew between this machine and Anthropic's, and rounding in the printed stamp, while
# staying far below the 365 days that separate the candidate years.
CLAUDE_RESET_SLACK = timedelta(hours=1)


class _ResetOutsideWindowError(Exception):
    """The reset stamp parsed, but no year puts it within one window of the probe."""


def _parse_claude_reset(
    *,
    month: str,
    day: str,
    hour: str,
    minute: str | None,
    meridiem: str,
    time_zone: str,
    checked_at: datetime,
    window_duration_mins: int,
) -> str | None:
    """Resolve Claude's yearless reset stamp into an ISO-8601 instant.

    Claude reports resets without a year ("resets Aug 5, 1am"). A window resets at most
    one window length after the probe, and a reset Claude has not rolled yet lies at most
    one window length before it. Pick the single candidate year inside that range, which
    handles both directions of a year boundary (a January reset probed in December, and a
    December reset probed just after New Year in UTC) and reports a just-passed reset as
    the past instant it is rather than a year ahead.

    Returns None when the stamp cannot be resolved (unknown timezone, impossible date),
    which costs only the timestamp. Raises `_ResetOutsideWindowError` when the stamp parses
    but contradicts the window, which means the output was misread and the whole reading
    fails.
    """
    month_index = MONTH_NUMBERS.get(month.lower())
    if month_index is None:
        return None

    try:
        zone = ZoneInfo(time_zone)
    except (ZoneInfoNotFoundError, ValueError):
        return None

    checked_local = checked_at.astimezone(zone)

    day_number = int(day)
    hour_number = int(hour)
    if not 1 <= day_number <= 31 or not 1 <= hour_number <= 12:
        return None
    if hour_number == 12:
        hour_number = 0
    if meridiem.lower() == "pm":
        hour_number += 12
    minute_number = int(minute) if minute else 0
    if not 0 <= minute_number <= 59:
        return None

    # Compare in UTC: aware datetimes sharing a tzinfo compare and subtract by wall
    # clock, which is off by the DST shift when the range spans a transition.
    checked_utc = checked_at.astimezone(UTC)
    window = timedelta(minutes=window_duration_mins)
    earliest = checked_utc - window
    latest = checked_utc + window + CLAUDE_RESET_SLACK
    any_valid_date = False
    skipped_time_in_range = False
    in_range: set[datetime] = set()
    for year in (checked_local.year - 1, checked_local.year, checked_local.year + 1):
        try:
            wall = datetime(  # noqa: DTZ001 - intentional naive wall-clock comparison for DST folds
                year, month_index, day_number, hour_number, minute_number
            )
        except ValueError:
            continue  # e.g. Feb 30, or Feb 29 in a non-leap year
        # A wall time in the hour DST repeats names two instants, and one in the hour it
        # skips names none. Try both folds and keep only instants that round-trip.
        for fold in (0, 1):
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            fits = earliest <= instant <= latest
            if instant.astimezone(zone).replace(tzinfo=None) != wall:
                skipped_time_in_range |= fits
                continue
            any_valid_date = True
            if fits:
                in_range.add(instant)
    if len(in_range) == 1 and not skipped_time_in_range:
        return in_range.pop().astimezone(zone).isoformat()
    if in_range or skipped_time_in_range or not any_valid_date:
        # Both readings of a repeated hour fit, or the time does not exist: the stamp is
        # genuinely uncertain, so keep the percentage and drop only the timestamp.
        return None
    raise _ResetOutsideWindowError


def claude_messages(output: str) -> tuple[dict[str, Any], ...]:
    """Split `claude --print` output into messages.

    `stream-json` prints one message per line and `json` prints a single envelope. Lines
    that are not JSON objects are skipped; the parsers decide whether what is left is enough.
    """
    try:
        whole = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        whole = None
    if isinstance(whole, dict):
        return (whole,)
    if not isinstance(output, str):
        return ()
    messages: list[dict[str, Any]] = []
    # Not splitlines(): JSON strings may legally hold U+2028 and other Unicode breaks.
    for line in output.split("\n"):
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(message, dict):
            messages.append(message)
    return tuple(messages)


def _claude_result(output: str) -> dict[str, Any] | None:
    """Return the final result message, or None when the command failed or never finished."""
    results = [m for m in claude_messages(output) if isinstance(m.get("result"), str)]
    if not results or results[-1].get("is_error") is True:
        return None
    return results[-1]


def _claude_scope_name(scope: Any) -> str | None:
    """Name the model or surface a scoped limit applies to."""
    if not isinstance(scope, dict):
        return None
    names = [
        part["display_name"].strip()
        for part in (scope.get("model"), scope.get("surface"))
        if isinstance(part, dict)
        and isinstance(part.get("display_name"), str)
        and part["display_name"].strip()
    ]
    return ", ".join(names) or None


def _claude_limit_window(limit: Any) -> UsageWindow | None:
    """Map one row of the usage report, or None when it cannot be read."""
    if not isinstance(limit, dict):
        return None
    kind = limit.get("kind")
    used_percent = valid_percent(limit.get("percent"))
    if not isinstance(kind, str) or not kind.strip() or used_percent is None:
        return None
    raw_reset = limit.get("resets_at")
    reset = parse_iso_datetime(raw_reset)
    if raw_reset is not None and reset is None:
        return None
    if reset is not None:
        # Alerts are deduplicated on the exact reset, which the server can restate a
        # fraction of a second apart between polls. The text only ever had minutes.
        try:
            reset = (reset + timedelta(seconds=30)).replace(second=0, microsecond=0)
        except OverflowError:
            return None

    kind = kind.strip()
    scope_name = _claude_scope_name(limit.get("scope"))
    duration_mins: int | None = None
    if kind == "session":
        label, duration_mins = "Session", SESSION_WINDOW_MINS
    elif kind in ("weekly_all", "weekly_scoped"):
        label, duration_mins = "Weekly", WEEKLY_WINDOW_MINS
        if kind == "weekly_scoped" and scope_name is None:
            # An unnamed scoped limit must not read as the account-wide week.
            scope_name = "other"
    else:
        # The server adds meters without a client release. Its percentage is explicit, so
        # show the meter by name, but do not guess how long its window is.
        label = kind.replace("_", " ").capitalize()
    return UsageWindow(
        label=f"{label} ({scope_name})" if scope_name else label,
        used_percent=used_percent,
        window_duration_mins=duration_mins,
        resets_at=reset.isoformat() if reset is not None else None,
        is_primary=kind == "session",
        is_weekly_summary=kind == "weekly_all" and scope_name is None,
    )


def parse_claude_usage_report(output: str) -> tuple[UsageWindow, ...] | None:
    """Parse the `usage_report` that `claude --print /usage` attaches to its stream output.

    Claude Code attaches this structured twin to the message carrying the `/usage` text.
    Returns None when there are no structured rows, either because the CLI predates the
    report or because it could not fetch them; the text is the documented fallback for
    both. Once rows are present they are authoritative: one unreadable row fails the whole
    reading instead of falling back to text that might leave the same limit out.
    """
    reports = [m["usage_report"] for m in claude_messages(output) if "usage_report" in m]
    if not reports:
        return None
    report = reports[-1]
    rate_limits = report.get("rate_limits") if isinstance(report, dict) else None
    limits = rate_limits.get("limits") if isinstance(rate_limits, dict) else None
    if limits is None:
        return None
    if not isinstance(limits, list) or _claude_result(output) is None:
        return ()

    windows: list[UsageWindow] = []
    for limit in limits:
        window = _claude_limit_window(limit)
        if window is None:
            return ()
        windows.append(window)
    return tuple(windows)


def parse_claude_usage(output: str, checked_at: datetime) -> tuple[UsageWindow, ...]:
    """Parse the text of `claude --print /usage`, for CLIs without a structured report.

    The percentages live as prose inside the final message's `result` string. A line that
    looks like a window but does not match the expected shape, or carries an out-of-range
    percent, fails the whole reading.
    """
    message = _claude_result(output)
    if message is None:
        return ()

    result = message["result"].replace("\r\n", "\n")
    matches = list(CLAUDE_WINDOW_RE.finditer(result))
    if len(matches) != len(CLAUDE_WINDOW_LINE_RE.findall(result)):
        return ()

    windows: list[UsageWindow] = []
    for match in matches:
        raw_label, percent, progress, month, day, hour, minute, meridiem, time_zone = match.groups()
        try:
            used_percent = valid_percent(float(percent))
        except ValueError:
            return ()
        if used_percent is None:
            return ()
        is_session = raw_label.lower() == "session"
        if is_session and progress:
            return ()
        suffix_match = re.search(r"\(([^)]+)\)", raw_label)
        suffix = suffix_match.group(1).strip() if suffix_match else None
        if suffix == "":
            return ()
        duration_mins = SESSION_WINDOW_MINS if is_session else WEEKLY_WINDOW_MINS
        try:
            resets_at = _parse_claude_reset(
                month=month,
                day=day,
                hour=hour,
                minute=minute,
                meridiem=meridiem,
                time_zone=time_zone,
                checked_at=checked_at,
                window_duration_mins=duration_mins,
            )
        except _ResetOutsideWindowError:
            # A misread line means the format moved under us. Its percentage can't be
            # trusted, and returning the other lines would hide a window that exists.
            return ()
        if is_session:
            label = "Session"
        elif suffix and suffix.lower() != "all models":
            label = f"Weekly ({suffix})"
        else:
            label = "Weekly"
        windows.append(
            UsageWindow(
                label=label,
                used_percent=used_percent,
                window_duration_mins=duration_mins,
                resets_at=resets_at,
                is_primary=is_session,
                is_weekly_summary=not is_session and (not suffix or suffix.lower() == "all models"),
            )
        )
    return tuple(windows)


def _codex_window_label(bucket_name: str | None, duration_mins: int | None) -> str:
    if duration_mins is not None and duration_mins > WEEKLY_WINDOW_MINS:
        base = "Plan"
    else:
        base = "Weekly" if duration_mins == WEEKLY_WINDOW_MINS else "Session"
    return f"{base} ({bucket_name})" if bucket_name else base


def _codex_timestamp(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=UTC).astimezone().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _map_codex_window(
    window: Any, bucket_name: str | None, is_primary: bool, reached_type: str | None
) -> UsageWindow | None:
    """Map one reported window, or None when it is not a valid window object."""
    if not isinstance(window, dict):
        return None
    used_percent = valid_percent(window.get("usedPercent"))
    if used_percent is None:
        return None
    duration = valid_duration_mins(window.get("windowDurationMins"))
    return UsageWindow(
        label=_codex_window_label(bucket_name, duration),
        used_percent=used_percent,
        window_duration_mins=duration,
        resets_at=_codex_timestamp(window.get("resetsAt")),
        is_primary=is_primary,
        rate_limit_reached_type=reached_type,
        is_weekly_summary=bucket_name is None and duration == WEEKLY_WINDOW_MINS,
    )


def parse_codex_rate_limits(response: Any) -> tuple[UsageWindow, ...]:
    """Parse the `account/rateLimits/read` result from the Codex app-server.

    Unlike the original PR, this reads every bucket in `rateLimitsByLimitId`,
    not just the default one. Plans such as `prolite` carry model-specific limits (e.g.
    GPT-5.3-Codex-Spark) that only appear there, and hiding them would understate how
    close an account is to being cut off. For the same reason a bucket or a non-null
    window that fails validation fails the whole reading; only null or absent windows are
    skipped.
    """
    if not isinstance(response, dict):
        return ()

    allowed = response.get("ordinaryUsageAllowed")
    if allowed is not None and not isinstance(allowed, bool):
        return ()
    default_limits = response.get("rateLimits")
    if default_limits is not None and not isinstance(default_limits, dict):
        return ()
    default_id = default_limits.get("limitId") if isinstance(default_limits, dict) else None

    buckets: list[tuple[str | None, dict[str, Any], bool]] = []
    by_id = response.get("rateLimitsByLimitId")
    if by_id is not None and not isinstance(by_id, dict):
        # Falling back to `rateLimits` here would show the default bucket alone and hide
        # every model-specific limit the map was carrying.
        return ()
    if by_id:
        saw_default = False
        for limit_id, bucket in by_id.items():
            if not isinstance(bucket, dict):
                return ()
            is_default = limit_id == default_id
            saw_default |= is_default
            # The default bucket is the account-wide limit; leave it unlabeled so it
            # reads as "Weekly" rather than "Weekly (codex)".
            raw_name = bucket.get("limitName")
            clean_name = (
                raw_name.strip()
                if isinstance(raw_name, str) and raw_name.strip()
                else str(limit_id)
            )
            name = None if is_default else clean_name
            buckets.append((name, bucket, is_default))
        if (
            not saw_default
            and isinstance(default_limits, dict)
            and default_id is not None
            and (
                default_limits.get("primary") is not None
                or default_limits.get("secondary") is not None
            )
        ):
            buckets.append((None, default_limits, True))
    elif isinstance(default_limits, dict):
        buckets.append((None, default_limits, True))

    # Default bucket first, then remaining buckets in a stable order.
    buckets.sort(key=lambda item: (not item[2], item[0] or ""))

    windows: list[UsageWindow] = []
    for name, bucket, is_default in buckets:
        # A sparse default map entry may omit the reason supplied on the legacy view.
        # An explicit null is authoritative. Never copy it into model-specific buckets.
        fallback = default_limits.get("rateLimitReachedType") if is_default else None
        reached_type = bucket.get("rateLimitReachedType", fallback)
        if reached_type is not None and (
            not isinstance(reached_type, str) or not reached_type.strip()
        ):
            return ()
        for key in ("primary", "secondary"):
            raw_window = bucket.get(key)
            if raw_window is None:
                continue
            window = _map_codex_window(
                raw_window,
                name,
                is_primary=is_default and key == "primary" and not windows,
                reached_type=reached_type,
            )
            if window is None:
                return ()
            windows.append(window)
    return tuple(windows)


def parse_codex_banked_resets(response: Any) -> BankedResets | None:
    """Parse reset credits returned alongside Codex rate limits."""
    if not isinstance(response, dict):
        return None
    raw = response.get("rateLimitResetCredits")
    if not isinstance(raw, dict):
        return None
    count = raw.get("availableCount")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None

    available_credits: list[ResetCredit] = []
    raw_credits = raw.get("credits")
    if isinstance(raw_credits, list):
        for credit in raw_credits:
            if not isinstance(credit, dict) or credit.get("status") != "available":
                continue
            title = credit.get("title")
            available_credits.append(
                ResetCredit(
                    title=title.strip() if isinstance(title, str) and title.strip() else "Reset",
                    expires_at=_codex_timestamp(credit.get("expiresAt")),
                )
            )
    return BankedResets(available_count=count, credits=tuple(available_credits))


def parse_grok_usage(output: str) -> tuple[UsageWindow, ...]:
    """Read the plan report from grok usage --json, never a session's token totals."""
    try:
        report = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(report, dict) or report.get("status") != "ok":
        return ()
    if report.get("partialFailure") is not None:
        return ()
    percent = valid_percent(report.get("usedPercent"))
    if percent is None:
        return ()
    period = report.get("period")
    if period not in ("weekly", "monthly"):
        return ()
    reset = parse_iso_datetime(report.get("resetsAt"))
    if report.get("resetsAt") is not None and reset is None:
        return ()
    plan = UsageWindow(
        label=period.title(),
        used_percent=percent,
        window_duration_mins=WEEKLY_WINDOW_MINS if period == "weekly" else None,
        resets_at=reset.isoformat() if reset is not None else None,
        is_primary=True,
        is_weekly_summary=period == "weekly",
    )

    extra = report.get("payAsYouGo")
    if extra is None:
        return (plan,)
    if not isinstance(extra, dict):
        return ()
    mode = extra.get("mode")
    if mode in ("unlimited", "noPersonalLimit") and extra.get("limitCents") is None:
        return (plan,)
    used, limit = extra.get("usedCents"), extra.get("limitCents")
    if mode != "limited" or type(used) is not int or type(limit) is not int:
        return ()
    if used < 0 or limit <= 0:
        return ()
    return plan, _grok_cap_window(used, limit, is_primary=False)


def _grok_cap_window(used: float, cap: float, *, is_primary: bool) -> UsageWindow:
    # Both values use the same unit, so an overrun really means fully consumed.
    # The CLI reports no refill schedule for this cap. Do not borrow the plan reset.
    return UsageWindow(
        label="On-demand credits",
        used_percent=100.0 if used >= cap else used / cap * 100.0,
        is_primary=is_primary,
    )


GROK_PERIOD_LABELS = {
    "USAGE_PERIOD_TYPE_WEEKLY": "Weekly",
    "USAGE_PERIOD_TYPE_MONTHLY": "Monthly",
}


def _grok_amount(value: Any) -> float | None:
    """Read one of Grok's money fields, which arrive as `{"val": n}` or a bare number."""
    if isinstance(value, dict):
        value = value.get("val")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def parse_grok_billing(response: Any) -> tuple[UsageWindow, ...]:
    """Parse the `_x.ai/billing` result from `grok agent stdio`.

    Grok reports the share of the plan's weekly pool already spent in
    `creditUsagePercent`, a 0-100 number cross-checked against the figure its own TUI
    prints on the `/usage` screen.

    That field is omitted entirely until some of the period has been consumed, and
    Grok's TUI renders the omission as a confident "0%". We refuse to: absent is not the
    same as zero, and inventing a reassuring number for output we did not actually get
    is the one failure this project will not ship. A period with no reading contributes
    no window and the provider reads as unavailable until Grok reports something.
    """
    if not isinstance(response, dict):
        return ()
    config = response.get("config")
    if not isinstance(config, dict):
        return ()

    raw_period = config.get("currentPeriod")
    period = raw_period if isinstance(raw_period, dict) else {}
    starts_at = parse_iso_datetime(period.get("start") or config.get("billingPeriodStart"))
    ends_at = parse_iso_datetime(period.get("end") or config.get("billingPeriodEnd"))

    duration_mins: int | None = None
    if starts_at is not None and ends_at is not None and ends_at > starts_at:
        duration_mins = valid_duration_mins((ends_at - starts_at).total_seconds() / 60)
    resets_at = ends_at.isoformat() if ends_at is not None else None

    raw_type = period.get("type")
    label = GROK_PERIOD_LABELS.get(raw_type, "Plan") if isinstance(raw_type, str) else "Plan"

    windows: list[UsageWindow] = []

    raw_percent = config.get("creditUsagePercent")
    if raw_percent is not None:
        included_percent = valid_percent(raw_percent)
        if included_percent is None:
            # Reported but unreadable is not the same as omitted. Falling back to the
            # on-demand window would hide the unreadable included pool.
            return ()
        windows.append(
            UsageWindow(
                label=label,
                used_percent=included_percent,
                window_duration_mins=duration_mins,
                resets_at=resets_at,
                is_primary=True,
                is_weekly_summary=(
                    raw_type == "USAGE_PERIOD_TYPE_WEEKLY"
                    and duration_mins in (None, WEEKLY_WINDOW_MINS)
                ),
            )
        )

    raw_cap = config.get("onDemandCap")
    raw_used = config.get("onDemandUsed")
    cap = _grok_amount(raw_cap)
    used = _grok_amount(raw_used)
    if raw_cap is not None and (cap is None or cap < 0):
        return ()  # a cap we cannot read may be hiding a consumed one
    if cap is not None and cap > 0 and raw_used is not None and (used is None or used < 0):
        # An active cap with unreadable spend is a window we know exists but cannot
        # read. An absent `onDemandUsed` stays absent, like an absent included percent.
        return ()
    if cap is not None and used is not None and cap > 0:
        windows.append(_grok_cap_window(used, cap, is_primary=not windows))

    return tuple(windows)


ANTIGRAVITY_WINDOWS: dict[str, tuple[str, int]] = {
    "5h": ("5h", SESSION_WINDOW_MINS),
    "weekly": ("Weekly", WEEKLY_WINDOW_MINS),
}
ANTIGRAVITY_GEMINI_WEEKLY_ID = "gemini-weekly"
ANTIGRAVITY_GEMINI_GROUPS = frozenset({"gemini", "gemini models"})
ANTIGRAVITY_NAME_SUFFIX_RE = re.compile(r"\s+limit remaining$", re.IGNORECASE)


def _is_antigravity_gemini_weekly(
    bucket: dict[str, Any], group_name: str | None, window_key: str
) -> bool:
    """Only the Gemini group's weekly bucket qualifies for Antigravity's summary ring."""
    if window_key != "weekly":
        return False
    raw_id = bucket.get("id")
    if raw_id is not None:
        return isinstance(raw_id, str) and raw_id.strip().lower() == ANTIGRAVITY_GEMINI_WEEKLY_ID
    return group_name is not None and group_name.casefold() in ANTIGRAVITY_GEMINI_GROUPS


def _antigravity_reset(value: Any) -> str | None:
    """Read one of Antigravity's RFC-3339 reset timestamps.

    Unused buckets carry the zero Unix epoch ("1970-01-01T00:00:00Z") because no rolling
    window has started yet. Treat that sentinel as absent rather than a reset from 1970,
    while preserving real past timestamps so finished windows are still dropped.
    """
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return None
    try:
        if parsed.timestamp() <= 0:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return parsed.isoformat()


def _antigravity_bucket_window(bucket: Any, group_name: str | None) -> UsageWindow | None:
    if not isinstance(bucket, dict):
        return None
    raw_remaining = bucket.get("remaining_fraction")
    if isinstance(raw_remaining, bool) or not isinstance(raw_remaining, (int, float)):
        return None
    remaining = float(raw_remaining)
    if not math.isfinite(remaining) or remaining < 0.0 or remaining > 1.0:
        return None
    used_percent = valid_percent((1.0 - remaining) * 100.0)
    if used_percent is None:
        return None

    raw_window = bucket.get("window")
    window_key = raw_window.strip().lower() if isinstance(raw_window, str) else ""
    if window_key in ANTIGRAVITY_WINDOWS:
        base_label, duration_mins = ANTIGRAVITY_WINDOWS[window_key]
    else:
        raw_name = bucket.get("name")
        cleaned = (
            ANTIGRAVITY_NAME_SUFFIX_RE.sub("", raw_name.strip())
            if isinstance(raw_name, str) and raw_name.strip()
            else ""
        )
        fallback = raw_window.strip() if isinstance(raw_window, str) and raw_window.strip() else ""
        base_label = cleaned or fallback or "Plan"
        duration_mins = None

    label = f"{base_label} ({group_name})" if group_name else base_label
    return UsageWindow(
        label=label,
        used_percent=used_percent,
        window_duration_mins=duration_mins,
        resets_at=_antigravity_reset(bucket.get("reset_time")),
        is_weekly_summary=_is_antigravity_gemini_weekly(bucket, group_name, window_key),
        is_primary=False,
    )


def _is_antigravity_info_group(group: dict[str, Any]) -> bool:
    """Whether a group only describes the plan and meters nothing.

    Shared-pool Google Workspace plans report these. Only the known descriptive fields
    may accompany missing or empty buckets: anything else could be a renamed limit.
    """
    if group.get("buckets") not in (None, []):
        return False
    return bool(group) and group.keys() <= {"id", "name", "description", "buckets"}


def antigravity_missing_reason(output: str) -> str | None:
    """Explain a successful Antigravity report that yields no windows, when it says why."""
    try:
        report = json.loads(output)
        if report["status"] != "SUCCESS" or report["command"]["name"] != "usage":
            return None
        groups = report["command"]["data"]["groups"]
    except (json.JSONDecodeError, TypeError, KeyError):
        return None
    if groups is None:
        groups = []
    if not isinstance(groups, list) or not all(isinstance(group, dict) for group in groups):
        return None
    if all(_is_antigravity_info_group(group) for group in groups):
        return "Antigravity reported no metered limits for this plan"
    buckets = [b for g in groups if isinstance(g.get("buckets"), list) for b in g["buckets"]]
    if any(isinstance(b, dict) and b.get("remaining_fraction") is None for b in buckets):
        # Since 1.5.28 the CLI omits the fraction for missing and count-based quotas. The
        # limit exists, so showing the others alone would read as "no limit" here.
        return "Antigravity reported a limit without a percentage"
    return None


def parse_antigravity_usage(output: str) -> tuple[UsageWindow, ...]:
    """Parse the JSON envelope emitted by `agy usage --json`.

    Every reported group and bucket must parse cleanly; if any bucket is unreadable or
    out of range, fail the whole reading rather than hiding a limit.
    """
    try:
        decoded = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(decoded, dict) or decoded.get("status") != "SUCCESS":
        return ()

    command = decoded.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return ()
    data = command.get("data")
    if not isinstance(data, dict):
        return ()
    groups = data.get("groups")
    if not isinstance(groups, list):
        return ()

    windows: list[UsageWindow] = []
    for group in groups:
        if not isinstance(group, dict):
            return ()
        buckets = group.get("buckets")
        if _is_antigravity_info_group(group):
            continue
        if not isinstance(buckets, list) or not buckets:
            return ()
        raw_group_name = group.get("name")
        group_name = (
            raw_group_name.strip()
            if isinstance(raw_group_name, str) and raw_group_name.strip()
            else None
        )
        group_windows: list[UsageWindow] = []
        for bucket in buckets:
            window = _antigravity_bucket_window(bucket, group_name)
            if window is None:
                return ()
            group_windows.append(window)
        # Put shorter windows (5h session) ahead of longer ones (weekly) within each group,
        # matching Claude and Codex. Leaving `is_primary=False` lets `ProviderUsage.primary_window`
        # surface whichever shortest window is most consumed.
        group_windows.sort(
            key=lambda w: w.window_duration_mins if w.window_duration_mins is not None else math.inf
        )
        windows.extend(group_windows)

    return tuple(windows)


def build_provider(
    provider_id: str,
    display_name: str,
    source: str,
    checked_at: datetime,
    windows: tuple[UsageWindow, ...],
    banked_resets: BankedResets | None = None,
    ordinary_usage_allowed: bool | None = None,
) -> ProviderUsage:
    """Build a reading, dropping windows whose reset is at or before `checked_at`.

    A vendor can keep reporting a window it has not rolled over yet, right after a reset.
    That percentage describes a finished period, so it is never served as current. If
    nothing is left, the reading fails rather than showing the old period.
    """
    usage = ProviderUsage(
        id=provider_id,
        display_name=display_name,
        source=source,
        checked_at=checked_at.isoformat(),
        windows=windows,
        banked_resets=banked_resets,
        ordinary_usage_allowed=ordinary_usage_allowed,
    )
    return without_finished_windows(usage, checked_at)
