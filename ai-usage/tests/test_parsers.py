"""Parser tests.

The parsers are the only place this project can be silently *wrong* rather than merely
unavailable, so the cases below focus on the failure modes that matter: Claude's
yearless reset stamps, Grok's absent usage percentage, and output the parsers must
refuse to guess at.
"""

from __future__ import annotations

import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ai_usage.models import UsageWindow, valid_percent
from ai_usage.parsers import (
    build_provider,
    parse_antigravity_usage,
    parse_claude_usage,
    parse_claude_usage_report,
    parse_codex_banked_resets,
    parse_codex_rate_limits,
    parse_grok_billing,
    parse_grok_usage,
)

FIXTURES = Path(__file__).parent / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")
# When each captured Claude fixture was probed; its reset stamps only resolve near then.
FIXTURE_PROBED_AT = {
    "claude_usage.json": datetime(2026, 8, 4, 20, 46, tzinfo=CHICAGO),
    "claude_usage_at.json": datetime(2026, 11, 3, 10, 30, tzinfo=CHICAGO),
}


def envelope(result: str) -> str:
    return json.dumps({"type": "result", "subtype": "success", "result": result})


def claude_line(label: str, percent: str, when: str) -> str:
    return f"Current {label}: {percent}% used \u00b7 resets {when} (America/Chicago)"


@pytest.fixture
def checked_at() -> datetime:
    return datetime(2026, 8, 4, 20, 46, tzinfo=CHICAGO)


class TestClaudeParsing:
    def test_parses_real_output(self, checked_at: datetime) -> None:
        raw = (FIXTURES / "claude_usage.json").read_text(encoding="utf-8")
        windows = parse_claude_usage(raw, checked_at)

        assert [w.label for w in windows] == ["Session", "Weekly", "Weekly (Fable)"]
        assert [w.used_percent for w in windows] == [3.0, 12.0, 47.5]
        assert [w.window_duration_mins for w in windows] == [300, 10080, 10080]
        assert windows[0].is_primary is True
        assert windows[1].is_primary is False

    def test_parses_real_output_with_at_separator(self) -> None:
        """Claude Code 2.1.317 writes "Nov 3 at 12:30pm" instead of "Nov 3, 12:30pm"."""
        raw = (FIXTURES / "claude_usage_at.json").read_text(encoding="utf-8")
        windows = parse_claude_usage(raw, datetime(2026, 11, 3, 10, 30, tzinfo=CHICAGO))

        assert [w.label for w in windows] == ["Session", "Weekly", "Weekly (Fable)"]
        assert [w.used_percent for w in windows] == [71.0, 10.0, 16.0]
        assert [w.resets_at for w in windows] == [
            "2026-11-03T12:30:00-06:00",
            "2026-11-10T00:00:00-06:00",
            "2026-11-09T23:59:00-06:00",
        ]

    def test_resolves_reset_year_and_timezone(self, checked_at: datetime) -> None:
        windows = parse_claude_usage(
            envelope(claude_line("session", "3", "Aug 5, 1am")), checked_at
        )
        assert windows[0].resets_at == "2026-08-05T01:00:00-05:00"

    def test_reset_across_new_year_picks_next_year(self) -> None:
        """A January reset probed in December belongs to the following year."""
        checked = datetime(2026, 12, 31, 22, 0, tzinfo=CHICAGO)
        windows = parse_claude_usage(envelope(claude_line("session", "50", "Jan 1, 3am")), checked)
        assert windows[0].resets_at == "2027-01-01T03:00:00-06:00"

    def test_reset_just_after_new_year_stays_in_current_year(self) -> None:
        checked = datetime(2027, 1, 1, 1, 0, tzinfo=CHICAGO)
        windows = parse_claude_usage(envelope(claude_line("session", "50", "Jan 1, 3am")), checked)
        assert windows[0].resets_at == "2027-01-01T03:00:00-06:00"

    @pytest.mark.parametrize(
        ("label", "when", "checked", "expected"),
        [
            pytest.param(
                "week (all models)",
                "Nov 10, 12am",
                datetime(2026, 11, 10, 0, 5, tzinfo=CHICAGO),
                "2026-11-10T00:00:00-06:00",
                id="weekly",
            ),
            pytest.param(
                "session",
                "Aug 5, 1am",
                datetime(2026, 8, 5, 1, 20, tzinfo=CHICAGO),
                "2026-08-05T01:00:00-05:00",
                id="session",
            ),
            pytest.param(
                "week (all models)",
                "Jan 1, 12am",
                datetime(2027, 1, 1, 0, 10, tzinfo=CHICAGO),
                "2027-01-01T00:00:00-06:00",
                id="weekly-on-new-year",
            ),
        ],
    )
    def test_just_passed_reset_stays_in_the_past(
        self, label: str, when: str, checked: datetime, expected: str
    ) -> None:
        """Claude can still print a reset minutes after it passes, before the window rolls.

        That is the same day's instant, not the same date a year from now.
        """
        windows = parse_claude_usage(envelope(claude_line(label, "30", when)), checked)
        assert windows[0].resets_at == expected

    def test_reset_far_outside_its_window_fails_the_reading(self) -> None:
        """A weekly reset months away means the output was misread.

        Returning the other lines would hide a window Claude reported, which reads as no
        limit, so the whole reading fails instead.
        """
        checked = datetime(2026, 11, 3, 10, 30, tzinfo=CHICAGO)
        result = "\n".join(
            [
                claude_line("session", "71", "Nov 3, 12:30pm"),
                claude_line("week (all models)", "10", "Mar 3, 1am"),
                claude_line("week (Fable)", "16", "Nov 9, 11:59pm"),
            ]
        )
        assert parse_claude_usage(envelope(result), checked) == ()

    @pytest.mark.parametrize(
        ("when", "checked", "kept"),
        [
            # Upper edge: one 5-hour window plus the hour of slack.
            pytest.param(
                "Aug 5, 2am", datetime(2026, 8, 4, 20, 0, tzinfo=CHICAGO), True, id="upper-at"
            ),
            pytest.param(
                "Aug 5, 2:01am", datetime(2026, 8, 4, 20, 0, tzinfo=CHICAGO), False, id="upper-past"
            ),
            # Lower edge: one 5-hour window before the probe, with no slack.
            pytest.param(
                "Aug 5, 1am", datetime(2026, 8, 5, 6, 0, tzinfo=CHICAGO), True, id="lower-at"
            ),
            pytest.param(
                "Aug 5, 1am", datetime(2026, 8, 5, 6, 1, tzinfo=CHICAGO), False, id="lower-past"
            ),
        ],
    )
    def test_session_reset_range_edges(self, when: str, checked: datetime, kept: bool) -> None:
        windows = parse_claude_usage(envelope(claude_line("session", "30", when)), checked)
        assert (len(windows) == 1) is kept

    def test_window_range_is_measured_in_real_time_across_dst(self) -> None:
        """US DST ended Nov 1 2026, so 1am CDT Oct 25 to 2am CST Nov 1 is 7 days 2 hours.

        On the wall clock it looks like 7 days 1 hour, inside a week plus slack. In real
        time it is past that, so the reset contradicts the window.
        """
        checked = datetime(2026, 10, 25, 1, 0, tzinfo=CHICAGO)
        windows = parse_claude_usage(
            envelope(claude_line("week (all models)", "30", "Nov 1, 2am")), checked
        )
        assert windows == ()

    @pytest.mark.parametrize(
        ("when", "checked", "expected"),
        [
            # US DST ended 2am CDT Nov 1 2026, so 1:30am happened twice: -05:00 then -06:00.
            pytest.param(
                "Nov 1, 1:30am",
                datetime(2026, 11, 1, 6, 45, tzinfo=UTC),  # 1:45am CDT
                None,
                id="repeated-hour-both-readings-fit",
            ),
            pytest.param(
                "Nov 1, 1:30am",
                datetime(2026, 11, 1, 12, 30, tzinfo=UTC),  # 6:30am CST
                "2026-11-01T01:30:00-06:00",
                id="repeated-hour-only-second-reading-fits",
            ),
            # DST began 2am CST Mar 8 2026, so 2:30am never happened.
            pytest.param(
                "Mar 8, 2:30am",
                datetime(2026, 3, 8, 7, 0, tzinfo=UTC),  # 1am CST
                None,
                id="skipped-hour",
            ),
        ],
    )
    def test_session_reset_in_a_dst_transition_hour(
        self, when: str, checked: datetime, expected: str | None
    ) -> None:
        """A wall time DST repeats or skips must not resolve to a guessed instant."""
        windows = parse_claude_usage(envelope(claude_line("session", "40", when)), checked)
        assert [(w.used_percent, w.resets_at) for w in windows] == [(40.0, expected)]

    def test_parses_minutes_and_meridiem(self, checked_at: datetime) -> None:
        windows = parse_claude_usage(
            envelope(claude_line("week (all models)", "1", "Aug 5, 12:30pm")), checked_at
        )
        assert windows[0].resets_at == "2026-08-05T12:30:00-05:00"

    def test_midnight_is_hour_zero(self, checked_at: datetime) -> None:
        windows = parse_claude_usage(
            envelope(claude_line("session", "1", "Aug 5, 12am")), checked_at
        )
        assert windows[0].resets_at == "2026-08-05T00:00:00-05:00"

    def test_all_models_week_is_not_suffixed(self, checked_at: datetime) -> None:
        windows = parse_claude_usage(
            envelope(claude_line("week (all models)", "12", "Aug 11, 1am")), checked_at
        )
        assert windows[0].label == "Weekly"

    def test_out_of_range_percent_is_rejected(self, checked_at: datetime) -> None:
        """Better to show nothing than to clamp a misread number into something plausible."""
        windows = parse_claude_usage(
            envelope(claude_line("session", "137", "Aug 5, 1am")), checked_at
        )
        assert windows == ()

    def test_hundred_percent_is_kept(self, checked_at: datetime) -> None:
        windows = parse_claude_usage(
            envelope(claude_line("session", "100", "Aug 5, 1am")), checked_at
        )
        assert windows[0].used_percent == 100.0

    def test_window_kept_when_reset_is_unparseable(self, checked_at: datetime) -> None:
        """A bad timezone loses the timestamp, not the percentage."""
        line = "Current session: 3% used \u00b7 resets Aug 5, 1am (Mars/Olympus)"
        windows = parse_claude_usage(envelope(line), checked_at)
        assert len(windows) == 1
        assert windows[0].used_percent == 3.0
        assert windows[0].resets_at is None

    def test_window_kept_when_reset_date_is_impossible(self, checked_at: datetime) -> None:
        """No year has a Feb 30, so nothing can contradict the window: keep the percentage."""
        windows = parse_claude_usage(
            envelope(claude_line("week (all models)", "12", "Feb 30, 1am")), checked_at
        )
        assert [(w.used_percent, w.resets_at) for w in windows] == [(12.0, None)]

    @pytest.mark.parametrize(
        ("fixture", "old", "new"),
        [
            pytest.param(
                "claude_usage.json",
                "resets Aug 5, 1am",
                "resets Aug 5 sometime after midnight",
                id="session-reset-reworded",
            ),
            pytest.param(
                "claude_usage.json",
                "Current week (all models): 12% used",
                "Current week (all models): 12 percent used",
                id="weekly-percent-reworded",
            ),
            pytest.param(
                "claude_usage_at.json",
                "resets Nov 10 at 12am",
                "resets Nov 10",
                id="at-format-weekly-reset-without-time",
            ),
            pytest.param(
                "claude_usage.json",
                "Current week (Fable): 47.5%",
                "  Current week (Fable): 47.5%",
                id="indented-window-line",
            ),
            pytest.param(
                "claude_usage.json",
                "Current week (Fable)",
                "Current week (   )",
                id="blank-model-suffix",
            ),
        ],
    )
    def test_one_unparseable_window_fails_the_whole_reading(
        self, fixture: str, old: str, new: str
    ) -> None:
        """Returning the other windows would hide how close the account is to a limit."""
        raw = (FIXTURES / fixture).read_text(encoding="utf-8")
        assert old in raw
        # Probe each fixture at the time it was captured, so the untouched lines parse and
        # only the reworded one can fail the reading.
        assert len(parse_claude_usage(raw, FIXTURE_PROBED_AT[fixture])) == 3
        assert parse_claude_usage(raw.replace(old, new), FIXTURE_PROBED_AT[fixture]) == ()

    def test_out_of_range_percent_among_valid_windows_fails_the_whole_reading(
        self, checked_at: datetime
    ) -> None:
        raw = (FIXTURES / "claude_usage.json").read_text(encoding="utf-8")
        assert "Current week (all models): 12%" in raw
        mangled = raw.replace("Current week (all models): 12%", "Current week (all models): 137%")
        assert parse_claude_usage(mangled, checked_at) == ()

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param("not json at all", id="malformed-json"),
            pytest.param("", id="empty"),
            pytest.param(json.dumps({"type": "result"}), id="missing-result"),
            pytest.param(json.dumps({"result": {"nested": True}}), id="result-not-a-string"),
            pytest.param(json.dumps([1, 2, 3]), id="not-an-object"),
            pytest.param(envelope("Session usage is now 40 percent of the limit"), id="reworded"),
            pytest.param(envelope("You are currently using your subscription"), id="no-windows"),
            pytest.param(
                envelope(claude_line("session", "3", "Aug 5 around 1am")), id="unknown-separator"
            ),
        ],
    )
    def test_fails_closed(self, raw: str, checked_at: datetime) -> None:
        assert parse_claude_usage(raw, checked_at) == ()

    def test_error_envelope_fails_closed(self, checked_at: datetime) -> None:
        raw = json.dumps(
            {
                "type": "result",
                "subtype": "error",
                "is_error": True,
                "result": claude_line("session", "3", "Aug 5, 1am"),
            }
        )
        assert parse_claude_usage(raw, checked_at) == ()

    def test_unrecognized_month_name_drops_timestamp(self, checked_at: datetime) -> None:
        """Prefix matching must not accept bogus tokens like 'Augxyz' as August."""
        windows = parse_claude_usage(
            envelope(claude_line("session", "3", "Augxyz 5, 1am")), checked_at
        )
        assert [(w.used_percent, w.resets_at) for w in windows] == [(3.0, None)]

    def test_bare_week_is_an_account_week(self, checked_at: datetime) -> None:
        windows = parse_claude_usage(envelope(claude_line("week", "12", "Aug 11, 1am")), checked_at)
        assert [(w.label, w.is_weekly_summary) for w in windows] == [("Weekly", True)]


class TestCodexParsing:
    def test_parses_real_response_including_extra_buckets(self) -> None:
        """The default bucket alone would hide the model-specific Spark limit."""
        response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))
        windows = parse_codex_rate_limits(response)

        assert [w.label for w in windows] == ["Weekly", "Weekly (GPT-5.3-Codex-Spark)"]
        assert [w.used_percent for w in windows] == [27.0, 0.0]
        assert windows[0].is_primary is True
        assert windows[0].resets_at is not None

    def test_parses_banked_resets_from_real_response(self) -> None:
        response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))

        resets = parse_codex_banked_resets(response)

        assert resets is not None
        assert resets.available_count == 1
        assert len(resets.credits) == 1
        assert resets.credits[0].title == "Full reset"
        assert resets.credits[0].expires_at is not None

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param({}, id="missing"),
            pytest.param({"rateLimitResetCredits": None}, id="not-an-object"),
            pytest.param(
                {"rateLimitResetCredits": {"availableCount": -1, "credits": []}},
                id="negative-count",
            ),
            pytest.param(
                {"rateLimitResetCredits": {"availableCount": True, "credits": []}},
                id="boolean-count",
            ),
        ],
    )
    def test_banked_resets_fail_closed(self, response: object) -> None:
        assert parse_codex_banked_resets(response) is None

    def test_banked_resets_ignore_unavailable_credit_details(self) -> None:
        resets = parse_codex_banked_resets(
            {
                "rateLimitResetCredits": {
                    "availableCount": 0,
                    "credits": [{"status": "expired", "title": "Old reset"}],
                }
            }
        )

        assert resets is not None
        assert resets.available_count == 0
        assert resets.credits == ()

    def test_labels_short_windows_as_session(self) -> None:
        windows = parse_codex_rate_limits(
            {
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 42, "windowDurationMins": 300},
                    "secondary": {"usedPercent": 8, "windowDurationMins": 10080},
                }
            }
        )
        assert [w.label for w in windows] == ["Session", "Weekly"]
        assert windows[0].is_primary is True

    def test_falls_back_when_bucket_map_is_absent(self) -> None:
        windows = parse_codex_rate_limits(
            {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 5}}}
        )
        assert len(windows) == 1
        assert windows[0].label == "Session"

    def test_named_bucket_falls_back_to_limit_id(self) -> None:
        windows = parse_codex_rate_limits(
            {
                "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 1}},
                "rateLimitsByLimitId": {
                    "codex": {"limitId": "codex", "primary": {"usedPercent": 1}},
                    "codex_mystery": {
                        "limitId": "codex_mystery",
                        "limitName": None,
                        "primary": {"usedPercent": 2},
                    },
                },
            }
        )
        assert [w.label for w in windows] == ["Session", "Session (codex_mystery)"]

    def test_bucket_order_is_stable(self) -> None:
        response = {
            "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 1}},
            "rateLimitsByLimitId": {
                "zzz": {"limitId": "zzz", "limitName": "Zeta", "primary": {"usedPercent": 3}},
                "aaa": {"limitId": "aaa", "limitName": "Alpha", "primary": {"usedPercent": 2}},
                "codex": {"limitId": "codex", "primary": {"usedPercent": 1}},
            },
        }
        assert [w.label for w in parse_codex_rate_limits(response)] == [
            "Session",
            "Session (Alpha)",
            "Session (Zeta)",
        ]

    def test_absurd_reset_timestamp_is_dropped(self) -> None:
        windows = parse_codex_rate_limits(
            {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 5, "resetsAt": 1e30}}}
        )
        assert len(windows) == 1
        assert windows[0].resets_at is None

    def test_null_secondary_is_a_normal_absent_window(self) -> None:
        windows = parse_codex_rate_limits(
            {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 5}, "secondary": None}}
        )
        assert [w.used_percent for w in windows] == [5.0]

    @pytest.mark.parametrize(
        "bucket",
        [
            pytest.param("weekly", id="secondary-not-an-object"),
            pytest.param({"usedPercent": 137}, id="secondary-percent-above-range"),
            pytest.param({"windowDurationMins": 10080}, id="secondary-without-percent"),
        ],
    )
    def test_malformed_non_null_window_fails_the_whole_reading(self, bucket: object) -> None:
        """A valid primary beside a broken secondary must not read as a complete account."""
        response = {
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 5, "windowDurationMins": 300},
                "secondary": bucket,
            }
        }
        assert parse_codex_rate_limits(response) == ()

    def test_malformed_bucket_map_does_not_fall_back_to_the_default_bucket(self) -> None:
        """The default bucket alone would hide the model-specific limits the map carried."""
        response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))
        response["rateLimitsByLimitId"] = list(response["rateLimitsByLimitId"].values())
        assert parse_codex_rate_limits(response) == ()

    def test_malformed_extra_bucket_fails_the_whole_reading(self) -> None:
        response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))
        response["rateLimitsByLimitId"]["codex_bengalfox"] = "oops"
        assert parse_codex_rate_limits(response) == ()

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param(None, id="none"),
            pytest.param({}, id="empty"),
            pytest.param("nope", id="not-an-object"),
            pytest.param({"rateLimits": {"primary": None, "secondary": None}}, id="no-windows"),
            pytest.param(
                {"rateLimits": {"primary": {"usedPercent": "lots"}}}, id="percent-not-a-number"
            ),
            pytest.param(
                {"rateLimits": {"primary": {"usedPercent": True}}}, id="percent-is-a-bool"
            ),
            pytest.param(
                {"rateLimits": {"primary": {"usedPercent": 137}}}, id="percent-above-range"
            ),
            pytest.param(
                {"rateLimits": {"primary": {"usedPercent": -4}}}, id="percent-below-range"
            ),
            pytest.param(
                {"rateLimits": {"primary": {"usedPercent": float("nan")}}}, id="percent-not-finite"
            ),
        ],
    )
    def test_fails_closed(self, response: object) -> None:
        assert parse_codex_rate_limits(response) == ()

    def test_nonsense_window_duration_does_not_crash(self) -> None:
        windows = parse_codex_rate_limits(
            {
                "rateLimits": {
                    "limitId": "codex",
                    "primary": {"usedPercent": 5, "windowDurationMins": float("nan")},
                }
            }
        )
        assert len(windows) == 1
        assert windows[0].window_duration_mins is None

    def test_non_string_or_blank_limit_name_falls_back_to_limit_id(self) -> None:
        response = {
            "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 1}},
            "rateLimitsByLimitId": {
                "codex": {"limitId": "codex", "primary": {"usedPercent": 1}},
                "num_bucket": {
                    "limitId": "num_bucket",
                    "limitName": 123,
                    "primary": {"usedPercent": 2},
                },
                "blank_bucket": {
                    "limitId": "blank_bucket",
                    "limitName": "   ",
                    "primary": {"usedPercent": 3},
                },
                "alpha": {"limitId": "alpha", "limitName": "Alpha", "primary": {"usedPercent": 4}},
            },
        }
        assert [w.label for w in parse_codex_rate_limits(response)] == [
            "Session",
            "Session (Alpha)",
            "Session (blank_bucket)",
            "Session (num_bucket)",
        ]

    def test_malformed_default_rate_limits_fails_closed_even_with_bucket_map(self) -> None:
        response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))
        response["rateLimits"] = "broken"
        assert parse_codex_rate_limits(response) == ()

    def test_default_bucket_omitted_from_bucket_map_is_preserved(self) -> None:
        response = {
            "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 80}},
            "rateLimitsByLimitId": {
                "codex_spark": {
                    "limitId": "codex_spark",
                    "limitName": "Spark",
                    "primary": {"usedPercent": 10},
                }
            },
        }
        windows = parse_codex_rate_limits(response)
        assert [(w.label, w.used_percent, w.is_primary) for w in windows] == [
            ("Session", 80.0, True),
            ("Session (Spark)", 10.0, False),
        ]

    @pytest.mark.parametrize("ts", [0, -1, float("nan"), float("inf")])
    def test_non_positive_or_non_finite_reset_timestamp_is_absent(self, ts: float) -> None:
        windows = parse_codex_rate_limits(
            {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 5, "resetsAt": ts}}}
        )
        assert len(windows) == 1
        assert windows[0].resets_at is None


def grok_billing(**config: object) -> dict[str, object]:
    """A Grok billing payload with the period fields every response carries."""
    return {
        "config": {
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "start": "2026-08-09T13:45:42.888040+00:00",
                "end": "2026-08-16T13:45:42.888040+00:00",
            },
            **config,
        },
        "subscription_tier": "X Premium+",
    }


class TestGrokParsing:
    def test_parses_real_response(self) -> None:
        response = json.loads((FIXTURES / "grok_billing.json").read_text(encoding="utf-8"))
        windows = parse_grok_billing(response)

        assert len(windows) == 1
        assert windows[0].label == "Weekly"
        # Cross-checked against the 1% Grok's own /usage screen printed for this payload,
        # which is what pins creditUsagePercent to a 0-100 scale rather than a fraction.
        assert windows[0].used_percent == 1.0
        assert windows[0].window_duration_mins == 10080
        assert windows[0].is_primary is True

    def test_absent_percent_is_not_reported_as_zero(self) -> None:
        """The case that matters most.

        Grok omits `creditUsagePercent` until a period has usage on it, and its own TUI
        renders that omission as "0%". Reporting nothing is recoverable; reporting a
        confident 0% for a plan we never actually read is not.
        """
        response = json.loads((FIXTURES / "grok_billing.json").read_text(encoding="utf-8"))
        del response["config"]["creditUsagePercent"]
        assert parse_grok_billing(response) == ()

    def test_reports_included_pool_when_percent_is_present(self) -> None:
        windows = parse_grok_billing(grok_billing(creditUsagePercent=42.5))

        assert len(windows) == 1
        assert windows[0].label == "Weekly"
        assert windows[0].used_percent == 42.5
        assert windows[0].window_duration_mins == 10080
        assert windows[0].is_primary is True

    def test_reset_is_the_end_of_the_current_period(self) -> None:
        windows = parse_grok_billing(grok_billing(creditUsagePercent=1))
        assert windows[0].resets_at is not None
        assert datetime.fromisoformat(windows[0].resets_at) == datetime.fromisoformat(
            "2026-08-16T13:45:42.888040+00:00"
        )

    def test_monthly_period_is_labelled_monthly(self) -> None:
        response = grok_billing(creditUsagePercent=10)
        response["config"]["currentPeriod"]["type"] = "USAGE_PERIOD_TYPE_MONTHLY"
        assert parse_grok_billing(response)[0].label == "Monthly"

    def test_unknown_period_type_is_labelled_generically(self) -> None:
        response = grok_billing(creditUsagePercent=10)
        response["config"]["currentPeriod"]["type"] = "USAGE_PERIOD_TYPE_FORTNIGHTLY"
        assert parse_grok_billing(response)[0].label == "Plan"

    def test_on_demand_credits_become_a_window(self) -> None:
        windows = parse_grok_billing(
            grok_billing(onDemandCap={"val": 50}, onDemandUsed={"val": 20})
        )
        assert len(windows) == 1
        assert windows[0].label == "On-demand credits"
        assert windows[0].used_percent == 40.0
        assert not windows[0].is_weekly_summary
        assert windows[0].is_primary is True

    def test_included_pool_outranks_on_demand_for_primary_window(self) -> None:
        windows = parse_grok_billing(
            grok_billing(
                creditUsagePercent=12,
                onDemandCap={"val": 50},
                onDemandUsed={"val": 20},
            )
        )
        assert [w.label for w in windows] == ["Weekly", "On-demand credits"]
        assert [w.is_primary for w in windows] == [True, False]

    def test_on_demand_window_carries_no_reset_schedule(self) -> None:
        """Grok reports no refill schedule for the spend cap, so we assert none."""
        windows = parse_grok_billing(
            grok_billing(onDemandCap={"val": 50}, onDemandUsed={"val": 20})
        )
        assert windows[0].resets_at is None
        assert windows[0].window_duration_mins is None

    def test_overrun_on_demand_cap_reads_as_fully_consumed(self) -> None:
        """Used above cap is an overrun we computed, not a percentage we misread."""
        windows = parse_grok_billing(
            grok_billing(onDemandCap={"val": 10}, onDemandUsed={"val": 25})
        )
        assert windows[0].used_percent == 100.0

    def test_bare_numbers_are_accepted_for_amounts(self) -> None:
        windows = parse_grok_billing(grok_billing(onDemandCap=40, onDemandUsed=10))
        assert windows[0].used_percent == 25.0

    def test_falls_back_to_billing_period_when_current_period_is_absent(self) -> None:
        response = {
            "config": {
                "creditUsagePercent": 5,
                "billingPeriodStart": "2026-08-09T13:45:42.888040+00:00",
                "billingPeriodEnd": "2026-08-16T13:45:42.888040+00:00",
            }
        }
        windows = parse_grok_billing(response)
        assert windows[0].label == "Plan"
        assert windows[0].window_duration_mins == 10080

    def test_unparseable_period_loses_the_dates_not_the_percentage(self) -> None:
        response = grok_billing(creditUsagePercent=7)
        response["config"]["currentPeriod"]["start"] = "not a timestamp"
        response["config"]["currentPeriod"]["end"] = "also not a timestamp"
        response["config"].pop("billingPeriodEnd", None)

        windows = parse_grok_billing(response)
        assert len(windows) == 1
        assert windows[0].used_percent == 7.0
        assert windows[0].resets_at is None
        assert windows[0].window_duration_mins is None

    @pytest.mark.parametrize("percent", [137, -4, "lots", True, float("nan")])
    def test_unreadable_percent_does_not_fall_back_to_on_demand(self, percent: object) -> None:
        """A reported-but-invalid included pool must not be masked by the on-demand ring."""
        response = grok_billing(
            creditUsagePercent=percent, onDemandCap={"val": 50}, onDemandUsed={"val": 20}
        )
        assert parse_grok_billing(response) == ()

    @pytest.mark.parametrize(
        ("cap", "used"),
        [
            pytest.param({"val": 50}, {"val": "unknown"}, id="used-unreadable"),
            pytest.param({"val": 50}, {"val": -1}, id="used-negative"),
            pytest.param({"val": "fifty"}, {"val": 20}, id="cap-unreadable"),
            pytest.param({"val": -50}, {"val": 20}, id="cap-negative"),
        ],
    )
    def test_unreadable_on_demand_fails_beside_a_valid_pool(
        self, cap: object, used: object
    ) -> None:
        """Returning only the included pool would hide a cap we know is configured."""
        response = grok_billing(creditUsagePercent=10, onDemandCap=cap, onDemandUsed=used)
        assert parse_grok_billing(response) == ()

    def test_absent_on_demand_spend_keeps_the_included_pool(self) -> None:
        """Absent is not unreadable: no `onDemandUsed` means no on-demand window, not a fault."""
        windows = parse_grok_billing(grok_billing(creditUsagePercent=10, onDemandCap={"val": 50}))
        assert [w.label for w in windows] == ["Weekly"]

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param(None, id="none"),
            pytest.param({}, id="empty"),
            pytest.param("nope", id="not-an-object"),
            pytest.param({"config": "nope"}, id="config-not-an-object"),
            pytest.param({"subscription_tier": "X Premium+"}, id="no-config"),
            pytest.param(grok_billing(creditUsagePercent="lots"), id="percent-not-a-number"),
            pytest.param(grok_billing(creditUsagePercent=True), id="percent-is-a-bool"),
            pytest.param(grok_billing(creditUsagePercent=137), id="percent-above-range"),
            pytest.param(grok_billing(creditUsagePercent=-4), id="percent-below-range"),
            pytest.param(grok_billing(creditUsagePercent=float("nan")), id="percent-not-finite"),
            pytest.param(
                grok_billing(onDemandCap={"val": 0}, onDemandUsed={"val": 5}), id="zero-cap"
            ),
            pytest.param(
                grok_billing(onDemandCap={"val": 10}, onDemandUsed={"val": -1}),
                id="negative-used",
            ),
            pytest.param(
                grok_billing(onDemandCap={"val": "ten"}, onDemandUsed={"val": 5}),
                id="cap-not-a-number",
            ),
            pytest.param(grok_billing(onDemandUsed={"val": 5}), id="used-without-cap"),
        ],
    )
    def test_fails_closed(self, response: object) -> None:
        assert parse_grok_billing(response) == ()

    @pytest.mark.parametrize(
        "raw_end",
        [
            pytest.param("0001-01-01T00:00:00Z", id="go-zero-utc"),
            pytest.param("1970-01-01T00:00:00Z", id="unix-epoch-zero"),
        ],
    )
    def test_aware_zero_timestamps_do_not_crash_and_stay_in_the_past(
        self, raw_end: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TZ", "America/Chicago")
        time.tzset()
        try:
            response = grok_billing(creditUsagePercent=7)
            response["config"]["currentPeriod"]["end"] = raw_end
            windows = parse_grok_billing(response)
            assert len(windows) == 1
            assert windows[0].used_percent == 7.0
            assert windows[0].has_reset(datetime(2026, 8, 4, 20, 0, tzinfo=UTC)) is True
        finally:
            monkeypatch.undo()
            time.tzset()

    def test_naive_year_one_timestamp_does_not_crash(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TZ", "America/Chicago")
        time.tzset()
        try:
            response = grok_billing(creditUsagePercent=7)
            response["config"]["currentPeriod"]["end"] = "0001-01-01T00:00:00"
            windows = parse_grok_billing(response)
            assert len(windows) == 1
            assert windows[0].used_percent == 7.0
            assert windows[0].resets_at is None
        finally:
            monkeypatch.undo()
            time.tzset()


def antigravity_envelope(groups: object, *, status: str = "SUCCESS", name: str = "usage") -> str:
    return json.dumps(
        {
            "conversation_id": "",
            "status": status,
            "response": "",
            "duration_seconds": 0,
            "num_turns": 0,
            "command": {"name": name, "data": {"groups": groups}},
        }
    )


class TestAntigravityParsing:
    def test_parses_real_output(self) -> None:
        raw = (FIXTURES / "antigravity_usage.json").read_text(encoding="utf-8")
        windows = parse_antigravity_usage(raw)

        assert [w.label for w in windows] == [
            "5h (Gemini Models)",
            "Weekly (Gemini Models)",
            "5h (Claude and GPT models)",
            "Weekly (Claude and GPT models)",
        ]
        assert [w.used_percent for w in windows] == pytest.approx(
            [
                (1.0 - 0.9721701145172119) * 100.0,
                (1.0 - 0.9163342118263245) * 100.0,
                0.0,
                0.0,
            ]
        )
        assert [w.window_duration_mins for w in windows] == [300, 10080, 300, 10080]
        assert windows[0].resets_at is not None
        assert datetime.fromisoformat(windows[0].resets_at) == datetime.fromisoformat(
            "2026-12-02T16:56:08+00:00"
        )
        assert windows[1].resets_at is not None
        assert datetime.fromisoformat(windows[1].resets_at) == datetime.fromisoformat(
            "2026-12-08T06:22:06+00:00"
        )
        # Unused buckets report Unix epoch zero instead of an active rolling timer.
        assert windows[2].resets_at is None
        assert windows[3].resets_at is None

        checked_at = datetime(2026, 12, 2, 12, 20, tzinfo=UTC)
        provider = build_provider("antigravity", "Antigravity", "agyUsage", checked_at, windows)
        assert provider.ok
        assert len(provider.windows) == 4
        assert provider.primary_window is not None
        assert provider.primary_window.label == "5h (Gemini Models)"

    def test_primary_window_picks_most_consumed_shortest_window(self) -> None:
        raw = antigravity_envelope(
            [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.9},
                        {"window": "5h", "remaining_fraction": 0.95},
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"window": "weekly", "remaining_fraction": 0.5},
                        {"window": "5h", "remaining_fraction": 0.2},
                    ],
                },
            ]
        )
        windows = parse_antigravity_usage(raw)
        provider = build_provider(
            "antigravity",
            "Antigravity",
            "agyUsage",
            datetime(2026, 12, 2, 1, 0, tzinfo=UTC),
            windows,
        )
        assert provider.primary_window is not None
        assert provider.primary_window.label == "5h (Claude and GPT models)"
        assert provider.primary_window.used_percent == pytest.approx(80.0)

    def test_real_past_reset_is_preserved_so_finished_windows_drop(self) -> None:
        raw = antigravity_envelope(
            [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "window": "5h",
                            "remaining_fraction": 0.5,
                            "reset_time": "2026-12-01T00:00:00Z",
                        },
                        {
                            "window": "weekly",
                            "remaining_fraction": 0.8,
                            "reset_time": "2026-12-08T00:00:00Z",
                        },
                    ],
                }
            ]
        )
        windows = parse_antigravity_usage(raw)
        provider = build_provider(
            "antigravity",
            "Antigravity",
            "agyUsage",
            datetime(2026, 12, 2, 1, 0, tzinfo=UTC),
            windows,
        )
        assert [w.label for w in provider.windows] == ["Weekly (Gemini Models)"]

    def test_exhausted_bucket_reports_hundred_percent(self) -> None:
        raw = antigravity_envelope(
            [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0}]}]
        )
        windows = parse_antigravity_usage(raw)
        assert len(windows) == 1
        assert windows[0].used_percent == 100.0

    def test_unknown_window_uses_cleaned_bucket_name(self) -> None:
        raw = antigravity_envelope(
            [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "window": "daily",
                            "name": "Daily Limit Remaining",
                            "remaining_fraction": 0.75,
                            "reset_time": "not a date",
                        }
                    ],
                }
            ]
        )
        windows = parse_antigravity_usage(raw)
        assert len(windows) == 1
        assert windows[0].label == "Daily (Gemini Models)"
        assert windows[0].used_percent == pytest.approx(25.0)
        assert windows[0].window_duration_mins is None
        assert windows[0].resets_at is None

    @pytest.mark.parametrize(
        "bad_bucket",
        [
            pytest.param("not-a-dict", id="bucket-not-an-object"),
            pytest.param({"window": "5h"}, id="missing-remaining-fraction"),
            pytest.param({"window": "5h", "remaining_fraction": None}, id="null-remaining"),
            pytest.param({"window": "5h", "remaining_fraction": True}, id="bool-remaining"),
            pytest.param({"window": "5h", "remaining_fraction": "0.5"}, id="string-remaining"),
            pytest.param({"window": "5h", "remaining_fraction": -0.01}, id="below-zero"),
            pytest.param({"window": "5h", "remaining_fraction": 1.01}, id="above-one"),
            pytest.param({"window": "5h", "remaining_fraction": 95}, id="percent-not-fraction"),
            pytest.param({"window": "5h", "remaining_fraction": float("nan")}, id="nan"),
        ],
    )
    def test_one_malformed_bucket_fails_the_whole_reading(self, bad_bucket: object) -> None:
        """Returning only the valid buckets would hide a limit we failed to read."""
        raw = antigravity_envelope(
            [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"window": "5h", "remaining_fraction": 0.9},
                        bad_bucket,
                    ],
                }
            ]
        )
        assert parse_antigravity_usage(raw) == ()

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param("", id="empty"),
            pytest.param("not json", id="malformed-json"),
            pytest.param(json.dumps([1, 2]), id="not-an-object"),
            pytest.param(antigravity_envelope([], status="ERROR"), id="error-status"),
            pytest.param(antigravity_envelope([], name="models"), id="wrong-command"),
            pytest.param(antigravity_envelope([]), id="no-groups"),
            pytest.param(antigravity_envelope(None), id="null-groups"),
            pytest.param(antigravity_envelope(["not-a-group"]), id="group-not-an-object"),
            pytest.param(
                antigravity_envelope([{"name": "Gemini", "buckets": "nope"}]),
                id="buckets-not-a-list",
            ),
            pytest.param(
                json.dumps({"status": "SUCCESS", "command": {"name": "usage"}}), id="no-data"
            ),
        ],
    )
    def test_fails_closed(self, raw: str) -> None:
        assert parse_antigravity_usage(raw) == ()

    def test_naive_year_one_reset_does_not_crash_and_padded_timestamp_parses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TZ", "America/Chicago")
        time.tzset()
        try:
            raw = antigravity_envelope(
                [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "window": "5h",
                                "remaining_fraction": 0.9,
                                "reset_time": "0001-01-01T00:00:00",
                            },
                            {
                                "window": "weekly",
                                "remaining_fraction": 0.8,
                                "reset_time": " 2026-12-08T06:22:06Z ",
                            },
                        ],
                    }
                ]
            )
            windows = parse_antigravity_usage(raw)
            assert len(windows) == 2
            assert windows[0].resets_at is None
            assert windows[1].resets_at is not None
            assert datetime.fromisoformat(windows[1].resets_at) == datetime.fromisoformat(
                "2026-12-08T06:22:06+00:00"
            )
        finally:
            monkeypatch.undo()
            time.tzset()


def test_valid_percent_normalizes_negative_zero() -> None:
    value = valid_percent(-0.0)
    assert value == 0.0
    assert math.copysign(1.0, value) > 0


def test_claude_rejects_malformed_progress_even_with_valid_second_window() -> None:
    raw = (FIXTURES / "claude_usage_progress.json").read_text(encoding="utf-8")
    checked = datetime(2026, 12, 11, 23, tzinfo=UTC)
    assert len(parse_claude_usage(raw, checked)) == 2
    for bad in ("day 0 of 7", "day 8 of 7", "week 4 of 7", "day 3 of 14", "12% left"):
        assert parse_claude_usage(raw.replace("day 4 of 7", bad), checked) == ()


def test_codex_limit_state_is_bucket_scoped() -> None:
    response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))
    bucket = response["rateLimitsByLimitId"]["codex_bengalfox"]
    bucket["rateLimitReachedType"] = "workspace_member_credits_depleted"
    bucket["secondary"] = {"usedPercent": 22}
    windows = parse_codex_rate_limits(response)
    assert [w.rate_limit_reached_type for w in windows] == [
        None,
        "workspace_member_credits_depleted",
        "workspace_member_credits_depleted",
    ]
    bucket["rateLimitReachedType"] = False
    assert parse_codex_rate_limits(response) == ()


@pytest.mark.parametrize("allowed", [0, "false", {}, []])
def test_codex_never_infers_permission_from_malformed_account_state(allowed) -> None:
    assert (
        parse_codex_rate_limits(
            {"rateLimits": {"primary": {"usedPercent": 1}}, "ordinaryUsageAllowed": allowed}
        )
        == ()
    )


@pytest.mark.parametrize(("used", "expected"), [(0, 0), (125, 25), (550, 100)])
def test_native_grok_limited_plan_preserves_explicit_zero_and_caps(used, expected) -> None:
    plan, extra = parse_grok_usage(
        json.dumps(
            {
                "status": "ok",
                "period": "monthly",
                "usedPercent": 0,
                "payAsYouGo": {"mode": "limited", "usedCents": used, "limitCents": 500},
            }
        )
    )
    assert plan.label == "Monthly" and plan.is_primary and plan.used_percent == 0
    assert plan.window_duration_mins is None
    assert extra.label == "On-demand credits" and not extra.is_primary
    assert extra.used_percent == expected and extra.resets_at is None


@pytest.mark.parametrize(
    "override",
    [
        {"status": "error"},
        {"partialFailure": "unavailable"},
        {"period": "quarterly"},
        {"usedPercent": None},
        {"usedPercent": False},
        {"usedPercent": -1},
        {"usedPercent": 101},
        {"resetsAt": "invalid"},
        {"payAsYouGo": []},
        {"payAsYouGo": {"mode": "other"}},
        {"payAsYouGo": {"mode": "limited", "limitCents": 100}},
        {"payAsYouGo": {"mode": "limited", "usedCents": -1, "limitCents": 100}},
        {"payAsYouGo": {"mode": "limited", "usedCents": False, "limitCents": 100}},
        {"payAsYouGo": {"mode": "limited", "usedCents": 0, "limitCents": 0}},
        {"payAsYouGo": {"mode": "unlimited", "limitCents": 100}},
    ],
)
def test_native_grok_rejects_partial_or_corrupt_windows(override) -> None:
    captured = json.loads((FIXTURES / "grok_usage.json").read_text(encoding="utf-8"))
    assert parse_grok_usage(json.dumps(captured | override)) == ()


def test_default_codex_reason_only_fills_missing_field_in_matching_bucket() -> None:
    response = json.loads((FIXTURES / "codex_rate_limits.json").read_text(encoding="utf-8"))
    reason = "workspace_member_credits_depleted"
    response["rateLimits"]["rateLimitReachedType"] = reason
    windows = parse_codex_rate_limits(response)
    assert [w.rate_limit_reached_type for w in windows] == [reason, None]
    response["rateLimitsByLimitId"]["codex"]["rateLimitReachedType"] = None
    windows = parse_codex_rate_limits(response)
    assert [w.rate_limit_reached_type for w in windows] == [None, None]


def test_only_account_weeklies_are_menu_candidates():
    claude = parse_claude_usage(
        (FIXTURES / "claude_usage_at.json").read_text(), FIXTURE_PROBED_AT["claude_usage_at.json"]
    )
    codex = parse_codex_rate_limits(json.loads((FIXTURES / "codex_rate_limits.json").read_text()))
    grok = parse_grok_usage((FIXTURES / "grok_usage.json").read_text())
    legacy = parse_grok_billing(json.loads((FIXTURES / "grok_billing.json").read_text()))
    for windows in (claude, codex, grok, legacy):
        assert [w.label for w in windows if w.to_dict()["isWeeklySummary"]] == ["Weekly"]

    agy = parse_antigravity_usage((FIXTURES / "antigravity_usage.json").read_text())
    assert [w.label for w in agy if w.to_dict()["isWeeklySummary"]] == [
        "Weekly (Gemini Models)",
    ]


@pytest.mark.parametrize(
    ("group_name", "bucket", "expected"),
    [
        pytest.param(
            "Gemini Models",
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9},
            True,
            id="gemini-weekly-id",
        ),
        pytest.param(
            "Google Gemini",
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9},
            True,
            id="gemini-weekly-id-renamed-group",
        ),
        pytest.param(
            None,
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9},
            True,
            id="gemini-weekly-id-without-group-name",
        ),
        pytest.param(
            "Claude and GPT models",
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.1},
            False,
            id="third-party-weekly-id",
        ),
        pytest.param(
            "Gemini Models",
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.1},
            False,
            id="gemini-5h-bucket",
        ),
        pytest.param(
            "Gemini Models",
            {"id": "gemini-weekly", "window": "5h", "remaining_fraction": 0.1},
            False,
            id="gemini-weekly-id-on-5h-window",
        ),
        pytest.param(
            "Gemini Models",
            {"id": "gemini-pro-weekly", "window": "weekly", "remaining_fraction": 0.1},
            False,
            id="sub-model-gemini-id",
        ),
        pytest.param(
            "Gemini Models",
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.1},
            False,
            id="non-gemini-id-in-gemini-group",
        ),
        pytest.param(
            "Gemini Models",
            {"id": "", "window": "weekly", "remaining_fraction": 0.1},
            False,
            id="empty-id-fails-closed",
        ),
        pytest.param(
            "Gemini Models",
            {"id": 123, "window": "weekly", "remaining_fraction": 0.1},
            False,
            id="non-string-id-fails-closed",
        ),
        pytest.param(
            "Gemini Models",
            {"window": "weekly", "remaining_fraction": 0.9},
            True,
            id="no-id-gemini-models-group",
        ),
        pytest.param(
            "gemini",
            {"window": "weekly", "remaining_fraction": 0.9},
            True,
            id="no-id-gemini-group-case-insensitive",
        ),
        pytest.param(
            "Claude and GPT models",
            {"window": "weekly", "remaining_fraction": 0.1},
            False,
            id="no-id-third-party-group",
        ),
        pytest.param(
            "Gemini Flash",
            {"window": "weekly", "remaining_fraction": 0.1},
            False,
            id="no-id-gemini-submodel-group",
        ),
        pytest.param(
            None,
            {"window": "weekly", "remaining_fraction": 0.1},
            False,
            id="no-id-unnamed-group",
        ),
    ],
)
def test_antigravity_weekly_summary_selects_only_gemini_weekly(
    group_name: str | None, bucket: dict[str, object], expected: bool
) -> None:
    group: dict[str, object] = {"buckets": [bucket]}
    if group_name is not None:
        group["name"] = group_name
    windows = parse_antigravity_usage(antigravity_envelope([group]))
    assert len(windows) == 1
    assert windows[0].is_weekly_summary is expected


def test_antigravity_weekly_summary_ignores_heavier_third_party_usage() -> None:
    raw = antigravity_envelope(
        [
            {
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.91},
                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.93},
                ],
            },
            {
                "name": "Claude and GPT models",
                "buckets": [
                    {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.5},
                    {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.0},
                ],
            },
        ]
    )
    windows = parse_antigravity_usage(raw)
    assert [w.label for w in windows if w.is_weekly_summary] == ["Weekly (Gemini Models)"]


def test_weekly_summary_never_substitutes_another_period_or_model(checked_at):
    claude = parse_claude_usage(
        envelope(claude_line("week (Fable)", "95", "Aug 11, 1am")), checked_at
    )
    codex = parse_codex_rate_limits(
        {"rateLimits": {"primary": {"windowDurationMins": 43200, "usedPercent": 15}}}
    )
    grok = parse_grok_usage(json.dumps({"status": "ok", "period": "monthly", "usedPercent": 98}))
    agy = parse_antigravity_usage(
        antigravity_envelope(
            [
                {
                    "name": "Claude and GPT models",
                    "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.2}],
                }
            ]
        )
    )
    for windows in (claude, codex, grok, agy):
        assert len(windows) == 1
        assert windows[0].to_dict()["isWeeklySummary"] is False


def claude_stream(limits: object, *, is_error: bool = False, text: str = "") -> str:
    """The three stream-json messages Claude Code prints for `/usage`."""
    messages = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "usage_report": {"session": {}, "rate_limits": {"limits": limits}}},
        {"type": "result", "is_error": is_error, "result": text},
    ]
    return "\n".join(json.dumps(message, ensure_ascii=False) for message in messages) + "\n"


def claude_limit(**overrides: object) -> dict[str, object]:
    return {
        "kind": "weekly_all",
        "group": "weekly",
        "percent": 23,
        "resets_at": "2026-12-29T06:00:00+00:00",
        "scope": None,
        "severity": "normal",
        "is_active": True,
        **overrides,
    }


class TestClaudeUsageReport:
    def test_parses_real_stream(self) -> None:
        raw = (FIXTURES / "claude_usage_stream.jsonl").read_text(encoding="utf-8")
        windows = parse_claude_usage_report(raw)
        assert windows is not None
        assert [(w.label, w.used_percent, w.window_duration_mins) for w in windows] == [
            ("Weekly", 23.0, 10080),
            ("Weekly (Fable)", 0.0, 10080),
        ]
        assert [w.is_weekly_summary for w in windows] == [True, False]
        assert all(
            datetime.fromisoformat(w.resets_at) == datetime(2026, 12, 29, 6, tzinfo=UTC)
            for w in windows
        )

    def test_report_and_text_agree_on_the_same_output(self) -> None:
        """The text stays the fallback, so both readers must name and measure alike."""
        raw = (FIXTURES / "claude_usage_stream.jsonl").read_text(encoding="utf-8")
        from_text = parse_claude_usage(raw, datetime(2026, 12, 22, 21, tzinfo=UTC))
        from_report = parse_claude_usage_report(raw)

        def essence(windows):
            return [
                (
                    w.label,
                    w.used_percent,
                    w.window_duration_mins,
                    w.is_primary,
                    w.is_weekly_summary,
                    datetime.fromisoformat(w.resets_at),
                )
                for w in windows
            ]

        assert essence(from_report) == essence(from_text)

    def test_session_row_is_primary_and_may_have_no_reset(self) -> None:
        windows = parse_claude_usage_report(
            claude_stream([claude_limit(kind="session", group="session", resets_at=None)])
        )
        assert windows == (UsageWindow("Session", 23.0, 300, None, is_primary=True),)

    @pytest.mark.parametrize(
        ("overrides", "label", "duration"),
        [
            pytest.param(
                {"kind": "weekly_scoped", "scope": {"surface": {"display_name": "Cowork"}}},
                "Weekly (Cowork)",
                10080,
                id="surface",
            ),
            pytest.param(
                {"kind": "weekly_scoped", "scope": None}, "Weekly (other)", 10080, id="unnamed"
            ),
            pytest.param(
                {"kind": "team_daily", "group": "daily"}, "Team daily", None, id="unknown-meter"
            ),
        ],
    )
    def test_other_meters_are_shown_but_never_as_the_account_week(
        self, overrides: dict[str, object], label: str, duration: int | None
    ) -> None:
        windows = parse_claude_usage_report(claude_stream([claude_limit(**overrides)]))
        assert windows is not None
        assert [(w.label, w.window_duration_mins) for w in windows] == [(label, duration)]
        assert windows[0].is_weekly_summary is False

    @pytest.mark.parametrize(
        "bad_row",
        [
            pytest.param("nope", id="not-an-object"),
            pytest.param(claude_limit(percent=None), id="null-percent"),
            pytest.param(claude_limit(percent="23"), id="string-percent"),
            pytest.param(claude_limit(percent=230), id="out-of-range"),
            pytest.param(claude_limit(kind=None), id="no-kind"),
            pytest.param(claude_limit(resets_at="soon"), id="unreadable-reset"),
        ],
    )
    def test_one_unreadable_row_fails_the_whole_reading(self, bad_row: object) -> None:
        """An empty tuple, not None: falling back to text could hide the same limit."""
        assert parse_claude_usage_report(claude_stream([claude_limit(), bad_row])) == ()

    def test_reset_jitter_between_polls_names_the_same_instant(self) -> None:
        """Alert keys use the exact reset, so 0.2s of drift would notify twice."""
        resets = {
            parse_claude_usage_report(claude_stream([claude_limit(resets_at=stamp)]))[0].resets_at
            for stamp in ("2026-12-29T05:59:59.9+00:00", "2026-12-29T06:00:00.1+00:00")
        }
        assert [datetime.fromisoformat(r) for r in resets] == [
            datetime(2026, 12, 29, 6, tzinfo=UTC)
        ]

    def test_failed_command_yields_no_windows(self) -> None:
        assert parse_claude_usage_report(claude_stream([claude_limit()], is_error=True)) == ()

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param(claude_stream(None), id="rows-not-fetched"),
            pytest.param(
                json.dumps({"type": "assistant", "usage_report": {"rate_limits": None}}),
                id="no-rate-limits",
            ),
            pytest.param(json.dumps({"type": "result", "result": "text"}), id="older-cli"),
            pytest.param("not json", id="not-json"),
        ],
    )
    def test_missing_report_defers_to_the_text(self, raw: str) -> None:
        assert parse_claude_usage_report(raw) is None

    def test_text_is_read_from_a_stream_holding_unicode_line_separators(self) -> None:
        text = (
            "Current week (all models): 23% used \u00b7 resets Dec 29, 12am (America/Chicago)\n"
            "\nnote\u2028more"
        )
        windows = parse_claude_usage(
            claude_stream(None, text=text), datetime(2026, 12, 22, 21, tzinfo=UTC)
        )
        assert [(w.label, w.used_percent) for w in windows] == [("Weekly", 23.0)]


def test_codex_reached_limit_with_current_schema_fields() -> None:
    """Codex 0.179.0 adds account, upsell, and alias fields beside an exhausted week."""
    raw = json.loads((FIXTURES / "codex_rate_limits_reached.json").read_text(encoding="utf-8"))
    windows = parse_codex_rate_limits(raw)
    assert [(w.label, w.used_percent, w.rate_limit_reached_type) for w in windows] == [
        ("Weekly", 100.0, "rate_limit_reached")
    ]
    assert windows[0].is_weekly_summary


@pytest.mark.parametrize(
    "info_group",
    [
        pytest.param({"name": "Shared pool", "description": "Pooled."}, id="no-buckets-key"),
        pytest.param({"name": "Shared pool", "buckets": None}, id="null-buckets"),
        pytest.param({"name": "Shared pool", "buckets": []}, id="empty-buckets"),
    ],
)
def test_antigravity_informational_group_does_not_hide_metered_ones(info_group: object) -> None:
    metered = {"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]}
    windows = parse_antigravity_usage(antigravity_envelope([info_group, metered]))
    assert [w.label for w in windows] == ["5h (Gemini Models)"]


@pytest.mark.parametrize(
    "group",
    [
        {},
        {"name": "Gemini Models", "limits": [{"window": "5h"}]},
        {"name": "Gemini Models", "buckets": None, "limits": [{"window": "5h"}]},
        {"name": "Gemini Models", "buckets": [], "limits": [{"window": "5h"}]},
    ],
)
def test_antigravity_group_with_a_possibly_renamed_limit_fails_the_reading(group: object) -> None:
    metered = {"name": "Other", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]}
    assert parse_antigravity_usage(antigravity_envelope([metered, group])) == ()
