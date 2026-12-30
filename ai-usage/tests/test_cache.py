"""Cache behaviour tests.

The cache decides what the panel shows when a probe is skipped or fails, so the cases
below pin down exactly when a reading counts as current, stale, or absent.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ai_usage import cache
from ai_usage.cli import render_plain
from ai_usage.models import BankedResets, ProviderUsage, ResetCredit, UsageWindow, failed

NOW = datetime(2026, 8, 4, 20, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return tmp_path


def usage(provider_id: str, percent: float, checked_at: datetime) -> ProviderUsage:
    return ProviderUsage(
        id=provider_id,
        display_name=provider_id.title(),
        source="test",
        checked_at=checked_at.isoformat(),
        windows=(UsageWindow(label="Session", used_percent=percent, is_primary=True),),
    )


class Recorder:
    """A probe stub that records which providers it was actually asked to refresh."""

    def __init__(self, *results: ProviderUsage) -> None:
        self.results = {result.id: result for result in results}
        self.calls: list[list[str]] = []

    def __call__(self, provider_ids: list[str]) -> list[ProviderUsage]:
        self.calls.append(list(provider_ids))
        return [self.results[pid] for pid in provider_ids if pid in self.results]


def test_probes_when_cache_is_empty() -> None:
    probe = Recorder(usage("codex", 27, NOW))
    result = cache.resolve(["codex"], NOW, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 27
    assert result[0].stale is False


def test_cache_hit_within_ttl_skips_the_probe_and_is_not_stale() -> None:
    """A hit inside the TTL is current data; marking it stale would be a lie."""
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)

    probe = Recorder(usage("codex", 99, NOW))
    later = NOW + timedelta(seconds=120)
    result = cache.resolve(["codex"], later, probe, ttl=300)

    assert probe.calls == []
    assert result[0].windows[0].used_percent == 27
    assert result[0].stale is False


def test_banked_resets_survive_cache_round_trip() -> None:
    codex = usage("codex", 27, NOW)
    codex = ProviderUsage(
        id=codex.id,
        display_name=codex.display_name,
        source=codex.source,
        checked_at=codex.checked_at,
        windows=codex.windows,
        banked_resets=BankedResets(
            available_count=1,
            credits=(ResetCredit(title="Full reset", expires_at="2026-09-20T12:00:00Z"),),
        ),
    )

    cache.resolve(["codex"], NOW, Recorder(codex), ttl=300)
    cached = cache.load()["codex"].banked_resets

    assert cached is not None
    assert cached.available_count == 1
    assert cached.credits[0].title == "Full reset"


def test_expired_cache_triggers_a_probe() -> None:
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)

    later = NOW + timedelta(seconds=400)
    probe = Recorder(usage("codex", 44, later))
    result = cache.resolve(["codex"], later, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 44
    assert result[0].stale is False


def test_failed_refresh_serves_last_good_reading_as_stale() -> None:
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)

    later = NOW + timedelta(seconds=400)
    probe = Recorder(failed("codex", "Codex", later.isoformat(), "offline"))
    result = cache.resolve(["codex"], later, probe, ttl=300)

    assert result[0].windows[0].used_percent == 27
    assert result[0].stale is True
    assert result[0].error == "offline"
    assert result[0].ok is False
    assert result[0].has_reading is True
    serialized = result[0].to_dict()
    assert serialized["ok"] is False
    assert serialized["hasReading"] is True


def windowed(provider_id: str, checked_at: datetime, *windows: UsageWindow) -> ProviderUsage:
    return ProviderUsage(
        id=provider_id,
        display_name=provider_id.title(),
        source="test",
        checked_at=checked_at.isoformat(),
        windows=windows,
    )


def test_reading_from_a_finished_period_is_never_served() -> None:
    """A stale percentage from before the reset describes a period that is over.

    This is the signed-out Grok case: the last good reading said 4% of a week that ended
    weeks ago, and the panel kept drawing it.
    """
    week = UsageWindow("Weekly", 4, 10080, (NOW + timedelta(days=1)).isoformat(), True)
    cache.resolve(["grok"], NOW, Recorder(windowed("grok", NOW, week)), ttl=300)

    later = NOW + timedelta(days=2)
    probe = Recorder(failed("grok", "Grok", later.isoformat(), "signed out"))
    result = cache.resolve(["grok"], later, probe, ttl=300)

    assert result[0].has_reading is False
    assert result[0].error == "signed out"


def test_stale_reading_keeps_only_windows_that_have_not_reset() -> None:
    session = UsageWindow("Session", 80, 300, (NOW + timedelta(hours=1)).isoformat(), True)
    week = UsageWindow("Weekly", 30, 10080, (NOW + timedelta(days=3)).isoformat())
    cache.resolve(["claude"], NOW, Recorder(windowed("claude", NOW, session, week)), ttl=300)

    later = NOW + timedelta(hours=2)
    probe = Recorder(failed("claude", "Claude", later.isoformat(), "offline"))
    result = cache.resolve(["claude"], later, probe, ttl=300)

    assert [window.label for window in result[0].windows] == ["Weekly"]
    assert result[0].stale is True
    assert result[0].primary_window == week


def test_failed_refresh_after_a_reset_is_retried_on_the_next_call() -> None:
    """Serving a pruned reading must not persist it as if the refresh had succeeded."""
    session = UsageWindow("Session", 80, 300, (NOW + timedelta(seconds=60)).isoformat(), True)
    week = UsageWindow("Weekly", 30, 10080, (NOW + timedelta(days=3)).isoformat())
    cache.resolve(["claude"], NOW, Recorder(windowed("claude", NOW, session, week)), ttl=300)

    later = NOW + timedelta(seconds=120)
    offline = Recorder(failed("claude", "Claude", later.isoformat(), "offline"))
    cache.resolve(["claude"], later, offline, ttl=300)

    again = later + timedelta(seconds=30)
    probe = Recorder(failed("claude", "Claude", again.isoformat(), "still offline"))
    result = cache.resolve(["claude"], again, probe, ttl=300)

    assert probe.calls == [["claude"]]
    assert result[0].stale is True
    assert result[0].error == "still offline"


def test_other_provider_call_keeps_a_reset_reading_due() -> None:
    session = UsageWindow("Session", 80, 300, (NOW + timedelta(seconds=60)).isoformat(), True)
    week = UsageWindow("Weekly", 30, 10080, (NOW + timedelta(days=3)).isoformat())
    claude = windowed("claude", NOW, session, week)
    cache.resolve(["claude", "codex"], NOW, Recorder(claude, usage("codex", 5, NOW)), ttl=300)

    later = NOW + timedelta(seconds=120)
    cache.resolve(["codex"], later, Recorder(), ttl=300)

    probe = Recorder(usage("claude", 2, later))
    cache.resolve(["claude"], later, probe, ttl=300)

    assert probe.calls == [["claude"]]


def test_window_reset_inside_ttl_triggers_a_probe() -> None:
    session = UsageWindow("Session", 80, 300, (NOW + timedelta(seconds=60)).isoformat(), True)
    cache.resolve(["claude"], NOW, Recorder(windowed("claude", NOW, session)), ttl=300)

    later = NOW + timedelta(seconds=120)
    probe = Recorder(usage("claude", 2, later))
    result = cache.resolve(["claude"], later, probe, ttl=300)

    assert probe.calls == [["claude"]]
    assert result[0].windows[0].used_percent == 2


def test_stale_reading_serializes_with_its_refresh_error() -> None:
    """Consumers can render the last reading while clearly marking it stale."""
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)
    later = NOW + timedelta(seconds=400)
    result = cache.resolve(
        ["codex"], later, Recorder(failed("codex", "Codex", later.isoformat(), "offline")), ttl=300
    )

    payload = json.loads(json.dumps(result[0].to_dict()))
    assert payload == {
        "id": "codex",
        "displayName": "Codex",
        "ok": False,
        "hasReading": True,
        "error": "offline",
        "stale": True,
        "source": "test",
        "checkedAt": NOW.isoformat(),
        "primaryUsedPercent": 27,
        "primaryLabel": "Session",
        "maxUsedPercent": 27,
        "windows": [
            {
                "label": "Session",
                "usedPercent": 27,
                "windowDurationMins": None,
                "resetsAt": None,
                "isPrimary": True,
                "isWeeklySummary": False,
            }
        ],
        "bankedResets": None,
    }


def test_plain_output_keeps_stale_windows_and_refresh_error() -> None:
    stale = ProviderUsage(
        id="codex",
        display_name="Codex",
        source="test",
        checked_at=NOW.isoformat(),
        windows=(UsageWindow(label="Session", used_percent=27, is_primary=True),),
        error="offline",
        stale=True,
    )

    assert render_plain([stale]) == (
        "Codex (stale):\n  Refresh failed: offline\n  Session                       73.0% left"
    )


def test_stale_entry_is_retried_on_the_next_call() -> None:
    """A stale reading keeps its original timestamp, so it stays due for a refresh."""
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)
    later = NOW + timedelta(seconds=400)
    cache.resolve(
        ["codex"], later, Recorder(failed("codex", "Codex", later.isoformat(), "x")), ttl=300
    )

    even_later = later + timedelta(seconds=10)
    probe = Recorder(usage("codex", 31, even_later))
    result = cache.resolve(["codex"], even_later, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 31
    assert result[0].stale is False


def test_force_refresh_ignores_a_fresh_cache() -> None:
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)

    probe = Recorder(usage("codex", 55, NOW))
    result = cache.resolve(["codex"], NOW, probe, ttl=300, force=True)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 55


def test_one_provider_failing_does_not_affect_the_other() -> None:
    probe = Recorder(usage("codex", 27, NOW), failed("claude", "Claude", NOW.isoformat(), "boom"))
    result = cache.resolve(["codex", "claude"], NOW, probe, ttl=300)

    by_id = {provider.id: provider for provider in result}
    assert by_id["codex"].ok is True
    assert by_id["claude"].ok is False
    assert by_id["claude"].error == "boom"


def test_only_expired_providers_are_probed() -> None:
    cache.resolve(
        ["codex", "claude"],
        NOW,
        Recorder(usage("codex", 27, NOW), usage("claude", 3, NOW)),
        ttl=300,
    )

    later = NOW + timedelta(seconds=400)
    entries = cache.load()
    entries["claude"] = usage("claude", 3, later)
    cache.save(entries)

    probe = Recorder(usage("codex", 33, later))
    result = cache.resolve(["codex", "claude"], later, probe, ttl=300)

    assert probe.calls == [["codex"]]
    by_id = {provider.id: provider for provider in result}
    assert by_id["codex"].windows[0].used_percent == 33
    assert by_id["claude"].windows[0].used_percent == 3
    assert by_id["claude"].stale is False


def test_corrupt_cache_file_is_ignored() -> None:
    cache.cache_dir().mkdir(parents=True, exist_ok=True)
    cache.cache_path().write_text("{ not json", encoding="utf-8")

    probe = Recorder(usage("codex", 27, NOW))
    result = cache.resolve(["codex"], NOW, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 27


def test_failures_are_never_persisted() -> None:
    cache.resolve(
        ["codex"], NOW, Recorder(failed("codex", "Codex", NOW.isoformat(), "nope")), ttl=300
    )
    assert cache.load() == {}


def test_narrow_request_keeps_other_providers_cached() -> None:
    """Asking for one provider must not evict the other's last good reading."""
    cache.resolve(
        ["codex", "claude"],
        NOW,
        Recorder(usage("codex", 27, NOW), usage("claude", 24, NOW)),
        ttl=300,
    )

    later = NOW + timedelta(minutes=10)
    cache.resolve(["codex"], later, Recorder(usage("codex", 31, later)), ttl=300)

    stored = cache.load()
    assert set(stored) == {"codex", "claude"}
    assert stored["claude"].windows[0].used_percent == 24
    assert stored["codex"].windows[0].used_percent == 31


@pytest.mark.parametrize(
    "corrupt_entry",
    [
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 150}],
            },
            id="percent-above-range",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": -5}],
            },
            id="percent-below-range",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": True}],
            },
            id="percent-is-bool",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": "NaN"}],
            },
            id="percent-is-nan-string",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10, "windowDurationMins": "five"}],
            },
            id="duration-not-a-number",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10, "windowDurationMins": -5}],
            },
            id="duration-negative",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10, "resetsAt": 12345}],
            },
            id="resets-at-not-a-string",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": None, "usedPercent": 10}],
            },
            id="label-is-null",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": {"not": "a list"},
            },
            id="windows-not-a-list",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "stale": True,
                "windows": [{"label": "Session", "usedPercent": 10}],
            },
            id="stale-entry-without-error",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10}],
                "bankedResets": {"availableCount": -1, "credits": []},
            },
            id="banked-resets-negative",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10}],
                "bankedResets": {"availableCount": True, "credits": []},
            },
            id="banked-resets-bool",
        ),
        pytest.param(
            {
                "id": "codex",
                "displayName": "Codex",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10}],
                "bankedResets": {"availableCount": 1, "credits": "bad"},
            },
            id="banked-resets-credits-not-a-list",
        ),
        pytest.param(
            {
                "id": "claude",
                "displayName": "Claude",
                "checkedAt": NOW.isoformat(),
                "windows": [{"label": "Session", "usedPercent": 10}],
            },
            id="key-id-mismatch",
        ),
    ],
)
def test_corrupt_cached_entry_is_rejected_and_reprobed(corrupt_entry: dict) -> None:
    cache.cache_dir().mkdir(parents=True, exist_ok=True)
    cache.cache_path().write_text(
        json.dumps({"version": 1, "providers": {"codex": corrupt_entry}}), encoding="utf-8"
    )
    assert cache.load() == {}

    probe = Recorder(usage("codex", 42, NOW))
    result = cache.resolve(["codex"], NOW, probe, ttl=300)
    assert probe.calls == [["codex"]]
    assert [r.id for r in result] == ["codex"]
    assert result[0].windows[0].used_percent == 42


def test_future_checked_at_triggers_refresh_instead_of_pinning_cache() -> None:
    future = NOW + timedelta(hours=2)
    cache.save({"codex": usage("codex", 27, future)})

    probe = Recorder(usage("codex", 51, NOW))
    result = cache.resolve(["codex"], NOW, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 51


def test_nan_ttl_fails_closed_and_probes() -> None:
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)

    later = NOW + timedelta(seconds=10)
    probe = Recorder(usage("codex", 35, later))
    result = cache.resolve(["codex"], later, probe, ttl=float("nan"))

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 35


def test_age_seconds_handles_naive_now() -> None:
    naive_now = (NOW + timedelta(seconds=300)).astimezone().replace(tzinfo=None)
    age = cache.age_seconds(usage("codex", 10, NOW), naive_now)
    assert age == pytest.approx(300.0)


def test_duplicate_provider_ids_are_deduplicated() -> None:
    probe = Recorder(usage("codex", 27, NOW))
    result = cache.resolve(["codex", "codex"], NOW, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert [r.id for r in result] == ["codex"]


def test_resolve_samples_callable_clock_inside_lock() -> None:
    session = UsageWindow("Session", 80, 300, (NOW + timedelta(seconds=30)).isoformat(), True)
    cache.resolve(["codex"], NOW, Recorder(windowed("codex", NOW, session)), ttl=300)

    # Simulate a clock that advances past the reset before the lock body reads it.
    after_reset = NOW + timedelta(seconds=60)
    probe = Recorder(usage("codex", 5, after_reset))
    result = cache.resolve(["codex"], lambda: after_reset, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 5


def test_unwritable_cache_dir_degrades_gracefully(tmp_path, monkeypatch) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.setenv("XDG_CACHE_HOME", str(blocker))

    probe = Recorder(usage("codex", 27, NOW))
    result = cache.resolve(["codex"], NOW, probe, ttl=300)

    assert probe.calls == [["codex"]]
    assert result[0].windows[0].used_percent == 27


def test_stale_reading_is_not_ok_and_never_persisted() -> None:
    stale = replace(usage("codex", 27, NOW), stale=True)
    assert stale.ok is False
    cache.save({"codex": stale})
    assert cache.load() == {}


def test_missing_probe_result_marks_cached_reading_stale_with_error() -> None:
    cache.resolve(["codex"], NOW, Recorder(usage("codex", 27, NOW)), ttl=300)

    later = NOW + timedelta(seconds=400)
    result = cache.resolve(["codex"], later, Recorder(), ttl=300)

    assert len(result) == 1
    assert result[0].stale is True
    assert result[0].ok is False
    assert result[0].error is not None


def test_failed_forced_refresh_stays_due_until_success() -> None:
    cache.save({"codex": usage("codex", 40, NOW), "claude": usage("claude", 30, NOW)})
    offline = Recorder(failed("codex", "Codex", NOW.isoformat(), "private failure"))
    assert cache.resolve(["codex"], NOW, offline, force=True)[0].stale
    assert "private failure" not in cache.cache_path().read_text()
    cache.resolve(["claude"], NOW, Recorder(usage("claude", 31, NOW)), force=True)
    again = cache.resolve(["codex"], NOW, offline)[0]
    assert again.stale and again.error == "private failure"
    assert again.checked_at == NOW.isoformat()
    latest = usage("codex", 42, NOW + timedelta(seconds=5))
    assert cache.resolve(["codex"], NOW, Recorder(latest)) == [latest]
    skipped = Recorder()
    assert cache.resolve(["codex"], NOW + timedelta(seconds=6), skipped) == [latest]
    assert not skipped.calls


def test_cache_preserves_codex_restrictions() -> None:
    week = UsageWindow("Weekly", 40, rate_limit_reached_type="workspace_member_usage_limit_reached")
    current = replace(windowed("codex", NOW, week), ordinary_usage_allowed=False)
    cache.save({"codex": current})
    assert cache.load()["codex"] == current
    report = current.to_dict()
    assert report["ordinaryUsageAllowed"] is False
    assert report["windows"][0]["rateLimitReachedType"] == week.rate_limit_reached_type


@pytest.mark.parametrize(
    ("used", "minutes_left", "expected"),
    [
        (65, 150, True),
        (64.99, 150, False),
        (100, 1, False),
        (0, 300, False),
        (85, 301, None),
        (85, 0, None),
        (85, None, None),
    ],
)
def test_pacing_requires_a_live_window_and_a_fifteen_point_lead(used, minutes_left, expected):
    reset = (
        (NOW + timedelta(minutes=minutes_left)).isoformat() if minutes_left is not None else None
    )
    reading = windowed("claude", NOW, UsageWindow("Session", used, 300, reset))
    assert reading.to_dict()["windows"][0].get("aheadOfPace") is expected
    assert "aheadOfPace" not in reading.as_stale().to_dict()["windows"][0]


def test_pace_uses_elapsed_time_across_daylight_saving_change():
    checked = datetime.fromisoformat("2026-11-01T00:30:00-04:00")
    reset = "2026-11-01T02:00:00-05:00"
    reading = windowed("claude", checked, UsageWindow("Session", 68, 300, reset))
    assert reading.to_dict()["windows"][0]["aheadOfPace"] is True


def test_plain_output_distinguishes_blocked_access_from_pacing() -> None:
    reset = (NOW + timedelta(minutes=240)).isoformat()
    active = UsageWindow("Session", 60, 300, reset, rate_limit_reached_type="rate_limit_reached")
    current = replace(windowed("codex", NOW, active), ordinary_usage_allowed=False)
    output = render_plain([current])
    assert "Included usage unavailable" in output
    assert "rate limit reached" in output
    assert "ahead of pace" in output
    stale_output = render_plain([current.as_stale()])
    assert "40.0% left" in stale_output
    assert "ahead of pace" not in stale_output
    assert "Included usage unavailable" not in stale_output
    assert "rate limit reached" not in stale_output


def test_weekly_indicator_survives_cache_and_plain_output_keeps_real_zero():
    week = UsageWindow("Weekly", 100, 10080, is_weekly_summary=True)
    session = UsageWindow("5h", 0, 300)
    reading = windowed("antigravity", NOW, session, week)
    cache.save({"antigravity": reading})
    saved = cache.load()["antigravity"]
    assert saved.windows == (session, week)
    assert [w["usedPercent"] for w in saved.to_dict()["windows"]] == [0, 100]
    assert [w["isWeeklySummary"] for w in saved.to_dict()["windows"]] == [False, True]
    assert [line.split() for line in render_plain([saved]).splitlines()[1:]] == [
        ["5h", "100.0%", "left"],
        ["Weekly", "0.0%", "left"],
    ]


def test_old_cache_reprobes_to_identify_weekly_windows():
    old = usage("codex", 12, NOW).to_dict()
    old["windows"][0].pop("isWeeklySummary", None)
    cache.cache_dir().mkdir(parents=True, exist_ok=True)
    cache.cache_path().write_text(json.dumps({"version": 1, "providers": {"codex": old}}))
    weekly = UsageWindow("Weekly", 60, 10080, is_weekly_summary=True)
    fresh = windowed("codex", NOW, weekly)
    probe = Recorder(fresh)
    assert cache.resolve(["codex"], NOW, probe) == [fresh]
    assert probe.calls == [["codex"]]


@pytest.mark.parametrize(("flag", "duration"), [("yes", 10080), (True, 300)])
def test_invalid_weekly_metadata_does_not_hide_other_cached_providers(flag, duration):
    entry = usage("codex", 42, NOW).to_dict()
    entry["windows"][0].update(isWeeklySummary=flag, windowDurationMins=duration)
    other = usage("claude", 24, NOW)
    cache.cache_dir().mkdir(parents=True, exist_ok=True)
    cache.cache_path().write_text(
        json.dumps({"version": 1, "providers": {"codex": entry, "claude": other.to_dict()}})
    )
    assert cache.load() == {"claude": other}


@pytest.mark.parametrize(
    "legacy_windows",
    [
        pytest.param(
            (
                UsageWindow("Weekly (Gemini Models)", 9, 10080, is_weekly_summary=True),
                UsageWindow("Weekly (Claude and GPT models)", 50, 10080, is_weekly_summary=True),
            ),
            id="both-groups-marked",
        ),
        pytest.param(
            (UsageWindow("Weekly (Claude and GPT models)", 50, 10080, is_weekly_summary=True),),
            id="only-third-party-marked",
        ),
    ],
)
def test_legacy_antigravity_weekly_cache_reprobes_and_hides_wrong_summary_when_offline(
    legacy_windows: tuple[UsageWindow, ...],
) -> None:
    cache.save({"antigravity": windowed("antigravity", NOW, *legacy_windows)})

    offline = Recorder(failed("antigravity", "Antigravity", NOW.isoformat(), "offline"))
    stale = cache.resolve(["antigravity"], NOW + timedelta(seconds=10), offline, ttl=300)
    assert offline.calls == [["antigravity"]]
    assert stale[0].stale is True
    assert stale[0].error == "offline"
    assert [w.label for w in stale[0].windows] == [w.label for w in legacy_windows]
    assert all(w.is_weekly_summary is False for w in stale[0].windows)

    fresh = windowed(
        "antigravity",
        NOW + timedelta(seconds=20),
        UsageWindow("Weekly (Gemini Models)", 9, 10080, is_weekly_summary=True),
        UsageWindow("Weekly (Claude and GPT models)", 50, 10080, is_weekly_summary=False),
    )
    online = Recorder(fresh)
    recovered = cache.resolve(["antigravity"], NOW + timedelta(seconds=20), online, ttl=300)
    assert online.calls == [["antigravity"]]
    assert recovered == [fresh]

    skipped = Recorder()
    cached = cache.resolve(["antigravity"], NOW + timedelta(seconds=30), skipped, ttl=300)
    assert skipped.calls == []
    assert cached == [fresh]
