"""TTL cache so panel polling does not spawn a CLI on every tick.

Successful probes are cached for `ttl` seconds. Failures are never cached, but the last
good reading is retained and served with `stale: true` so a transient hiccup blanks a
timestamp rather than the whole widget.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from .models import CONTRACT_VERSION, ProviderUsage, parse_iso_datetime

DEFAULT_TTL_SECONDS = 300.0


def cache_dir() -> Path:
    root = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(root) / "ai-usage-widget"


def cache_path() -> Path:
    return cache_dir() / "usage.json"


@contextmanager
def _lock() -> Generator[None]:
    """Serialize refreshes so a manual run and a panel tick cannot double-probe."""
    directory = cache_dir()
    handle = None
    locked = False
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / "refresh.lock").open("a", encoding="utf-8")
        fcntl.flock(handle, fcntl.LOCK_EX)
        locked = True
    except OSError:
        if handle is not None:
            with suppress(OSError):
                handle.close()
        yield
        return
    try:
        yield
    finally:
        if locked:
            with suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)
        with suppress(OSError):
            handle.close()


def load() -> dict[str, ProviderUsage]:
    return _load_state()[0]


def _has_legacy_antigravity_summary(parsed: ProviderUsage) -> bool:
    """Detect pre-fix Antigravity caches that also flagged non-Gemini weekly pools."""
    summaries = [w for w in parsed.windows if w.is_weekly_summary]
    return len(summaries) > 1 or any(
        w.label.casefold() == "weekly (claude and gpt models)" for w in summaries
    )


def _load_state() -> tuple[dict[str, ProviderUsage], set[str]]:
    path = cache_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, set()
    if not isinstance(raw, dict) or raw.get("version") != CONTRACT_VERSION:
        return {}, set()
    entries = raw.get("providers")
    if not isinstance(entries, dict):
        return {}, set()

    cached: dict[str, ProviderUsage] = {}
    legacy: set[str] = set()
    for provider_id, entry in entries.items():
        if not isinstance(provider_id, str) or not isinstance(entry, dict):
            continue
        with suppress(KeyError, TypeError, ValueError):
            parsed = ProviderUsage.from_dict(entry)
            if parsed.id == provider_id and parsed.ok:
                legacy_antigravity = (
                    provider_id == "antigravity" and _has_legacy_antigravity_summary(parsed)
                )
                if legacy_antigravity:
                    parsed = replace(
                        parsed,
                        windows=tuple(replace(w, is_weekly_summary=False) for w in parsed.windows),
                    )
                cached[provider_id] = parsed
                # Re-probe pre-weekly and pre-Gemini-only Antigravity reports once,
                # retaining details for offline fallback without showing a wrong ring.
                if any("isWeeklySummary" not in w for w in entry["windows"]) or legacy_antigravity:
                    legacy.add(provider_id)
    retry = raw.get("retry", [])
    return cached, legacy | {pid for pid in cached if not isinstance(retry, list) or pid in retry}


def save(entries: dict[str, ProviderUsage], *, retry: set[str] | None = None) -> None:
    directory = cache_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return

    payload = {
        "version": CONTRACT_VERSION,
        "retry": sorted(retry or ()),
        "providers": {
            pid: usage.to_dict() for pid, usage in entries.items() if usage.ok and usage.id == pid
        },
    }
    # Write atomically so a concurrent reader never sees a truncated file.
    temp_path: Path | None = None
    try:
        handle_fd, raw_temp = tempfile.mkstemp(dir=directory, prefix=".usage-", suffix=".json")
        temp_path = Path(raw_temp)
        with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=1, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(cache_path())
    except OSError:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink()
    except BaseException:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink()
        raise


def age_seconds(usage: ProviderUsage, now: datetime) -> float:
    checked = parse_iso_datetime(usage.checked_at)
    if checked is None:
        return float("inf")
    try:
        if now.tzinfo is None:
            now = now.astimezone()
        return (now.astimezone(UTC) - checked.astimezone(UTC)).total_seconds()
    except (TypeError, ValueError, OverflowError, OSError):
        return float("inf")


def resolve(
    provider_ids: list[str],
    now: datetime | Callable[[], datetime],
    probe: Callable[[list[str]], list[ProviderUsage]],
    ttl: float = DEFAULT_TTL_SECONDS,
    force: bool = False,
) -> list[ProviderUsage]:
    """Return usage for each provider, probing only what the cache cannot satisfy."""
    unique_ids = list(dict.fromkeys(provider_ids))
    with _lock():
        current_now = now if isinstance(now, datetime) else now()
        stored, retry = _load_state()
        # A window that has reset since the last probe makes the whole reading due, even
        # inside the TTL, so the ring never sits on a finished period until the next tick.
        # Checking `0 <= age < ttl` also fails closed on negative ages (backward clock jump
        # or future checkedAt) and NaN TTLs.
        needed = [
            pid
            for pid in unique_ids
            if force
            or pid in retry
            or pid not in stored
            or not stored[pid].ok
            or not (0.0 <= age_seconds(stored[pid], current_now) < ttl)
            or any(window.has_reset(current_now) for window in stored[pid].windows)
        ]
        # A percentage measured before its window reset describes a period that is over.
        # Drop finished windows before serving any cached fallback, without mutating `stored`.
        cached = {pid: usage.without_reset_windows(current_now) for pid, usage in stored.items()}

        fresh = {usage.id: usage for usage in probe(needed)} if needed else {}

        merged: dict[str, ProviderUsage] = {}
        for pid in unique_ids:
            probed = fresh.get(pid)
            previous = cached.get(pid)
            if probed is not None and probed.ok:
                merged[pid] = probed
            elif previous is not None and previous.ok:
                # A cache hit inside the TTL is current, not stale. Only a reading we
                # tried and failed to refresh gets the stale marker, along with why.
                attempted = pid in needed
                if attempted:
                    refresh_error = (
                        probed.error if probed is not None else "refresh produced no reading"
                    )
                else:
                    refresh_error = None
                merged[pid] = replace(
                    previous,
                    stale=attempted,
                    error=refresh_error,
                )
            elif probed is not None:
                merged[pid] = probed

        # Persist only successful probes over what was stored, never the pruned or
        # stale-decorated copies served above. A stored reading keeps its original
        # `checkedAt` and any window that has since reset, so it stays due and is retried
        # until a probe succeeds, including across calls scoped to other providers.
        persisted = dict(stored)
        persisted.update({usage.id: usage for usage in fresh.values() if usage.ok})
        # A failed forced refresh can happen well inside the TTL. Invalidate only
        # that provider until it succeeds, without storing any error or failed data.
        if needed:
            retry.update(pid for pid in needed if pid in stored)
            retry.difference_update(pid for pid, usage in fresh.items() if usage.ok)
            save(persisted, retry=retry)
        return [merged[pid] for pid in unique_ids if pid in merged]
