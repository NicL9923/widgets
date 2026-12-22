"""Subprocess-level tests for the JSON-RPC probe lifecycle."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_usage import cli, probes
from ai_usage.models import ProviderUsage, UsageWindow
from ai_usage.probes import (
    _antigravity_error_message,
    _grok_error_message,
    _purge_claude_session,
    _stdio_jsonrpc_request,
    probe_all,
    probe_antigravity,
    probe_claude,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fake_executable(directory: Path, name: str, script: str) -> str:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def command(script: str, *arguments: str) -> list[str]:
    return [sys.executable, "-u", "-c", script, *arguments]


def test_stdio_jsonrpc_returns_matching_response() -> None:
    result, error = _stdio_jsonrpc_request(
        command(
            """import json
import sys
for line in sys.stdin:
    request = json.loads(line)
    if request.get('id') == 1:
        print(json.dumps({'id': 1, 'result': {'used': 27}}), flush=True)
        break
"""
        ),
        ({"id": 0, "method": "initialize"}, {"id": 1, "method": "usage"}),
        timeout=2,
    )

    assert error is None
    assert result == {"used": 27}


def test_stdio_jsonrpc_reports_eof_without_waiting_for_timeout() -> None:
    started = time.monotonic()
    result, error = _stdio_jsonrpc_request(
        command("import sys; sys.stdin.readline()"), ({"id": 1, "method": "usage"},), timeout=2
    )

    assert result is None
    assert error is not None
    assert error.endswith("exited before responding")
    assert time.monotonic() - started < 1


def test_stdio_jsonrpc_timeout_kills_and_reaps_child(tmp_path: Path) -> None:
    pid_path = tmp_path / "child.pid"
    result, error = _stdio_jsonrpc_request(
        command(
            """import os
import subprocess
import pathlib
import sys
import time
pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8')
time.sleep(60)
""",
            str(pid_path),
        ),
        ({"id": 1, "method": "usage"},),
        timeout=1,
    )

    assert result is None
    assert error == "timed out after 1s"
    child_pid = int(pid_path.read_text(encoding="utf-8"))
    with_timeout = False
    try:
        os.kill(child_pid, 0)
    except ProcessLookupError:
        with_timeout = True
    assert with_timeout


def test_stdio_jsonrpc_timeout_kills_descendant_holding_stdout_open(tmp_path: Path) -> None:
    descendant_pid_path = tmp_path / "descendant.pid"
    result, error = _stdio_jsonrpc_request(
        command(
            """import pathlib
import subprocess
import sys
import time
descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
pathlib.Path(sys.argv[1]).write_text(str(descendant.pid), encoding='utf-8')
time.sleep(60)
""",
            str(descendant_pid_path),
        ),
        ({"id": 1, "method": "usage"},),
        timeout=1,
    )

    assert result is None
    assert error == "timed out after 1s"
    descendant_pid = int(descendant_pid_path.read_text(encoding="utf-8"))
    # An orphan can briefly remain a zombie until init reaps it. ps works on both
    # Linux and macOS; /proc would silently skip this assertion on macOS.
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(descendant_pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    assert not status or status.startswith("Z")


def test_grok_sign_in_error_says_how_to_fix_it() -> None:
    assert "grok login" in _grok_error_message("Authentication required")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Captured from Grok 1.0.116 after its saved sign-in expired.
        (
            {
                "code": -32603,
                "message": "Internal error",
                "data": "Billing service error: Invalid or expired credentials "
                "(auth_kind=bearer, upstream=PermissionDenied, reason=no auth context)",
            },
            "grok login",
        ),
        (
            {"code": -32603, "message": "Internal error", "data": "Billing service error: busy"},
            "Billing service error: busy",
        ),
        ({"code": -32603, "message": "Internal error", "data": {"a": 1}}, "Internal error"),
        ({"code": -32000, "message": "Overloaded", "data": "trace"}, "Overloaded"),
    ],
)
def test_grok_billing_errors_report_the_cause(tmp_path: Path, error: dict, expected: str) -> None:
    fake = fake_executable(
        tmp_path,
        "grok",
        f"""import json, sys
if sys.argv[1] == 'usage':
    sys.exit("error: unrecognized subcommand 'usage'")
sys.stdin.readline()
request = json.loads(sys.stdin.readline())
print(json.dumps({{'id': request['id'], 'error': {error!r}}}))
""",
    )
    reading = probes.probe_grok(fake, timeout=3)
    assert not reading.ok
    assert expected in reading.error


def test_other_grok_errors_pass_through() -> None:
    assert _grok_error_message("timed out after 25s") == "timed out after 25s"


def test_claude_signed_out_reports_login_instructions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    fake = fake_executable(
        tmp_path,
        "claude",
        """import json, sys
if sys.argv[1:3] == ['auth', 'status']:
    print(json.dumps({'loggedIn': False, 'authMethod': 'none'}))
    sys.exit(1)
print(json.dumps({
    'type': 'result',
    'subtype': 'success',
    'local_command': 'usage',
    'result': 'Estimated cost:        $0.0000\\nUsage:                 0 input, 0 output',
}))
""",
    )
    reading = probe_claude(executable=fake, timeout=5)
    assert reading.ok is False
    assert reading.error is not None
    assert "claude auth login" in reading.error


def test_claude_logged_in_without_windows_keeps_format_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    fake = fake_executable(
        tmp_path,
        "claude",
        """import json, sys
if sys.argv[1:3] == ['auth', 'status']:
    print(json.dumps({'loggedIn': True, 'authMethod': 'apiKey'}))
    sys.exit(0)
print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'Estimated cost: $0.0000'}))
""",
    )
    reading = probe_claude(executable=fake, timeout=5)
    assert reading.ok is False
    assert (
        reading.error
        == "no usage windows in output (subscription required, or output format changed)"
    )


def test_antigravity_sign_in_error_says_how_to_fix_it() -> None:
    assert '"agy"' in _antigravity_error_message("Authentication required")
    assert '"agy"' in _antigravity_error_message(
        "Error: Please sign in to view account usage. Launch the CLI without arguments to sign in."
    )


def test_antigravity_probe_parses_real_fixture(tmp_path: Path, monkeypatch) -> None:
    fixture = (FIXTURES / "antigravity_usage.json").read_text(encoding="utf-8")
    fake = fake_executable(
        tmp_path,
        "agy",
        f"""import os, sys
assert sys.argv[1:] == ['--log-file', os.devnull, 'usage', '--json']
sys.stdout.write({fixture!r})
""",
    )
    monkeypatch.setattr(probes, "_now", lambda: datetime(2026, 12, 2, 12, 20, tzinfo=UTC))
    reading = probe_antigravity(executable=fake, timeout=5)
    assert reading.ok is True
    assert reading.source == "agyUsage"
    assert [w.label for w in reading.windows] == [
        "5h (Gemini Models)",
        "Weekly (Gemini Models)",
        "5h (Claude and GPT models)",
        "Weekly (Claude and GPT models)",
    ]


def test_antigravity_probe_reports_signed_out_usage_subcommand(tmp_path: Path) -> None:
    fake = fake_executable(
        tmp_path,
        "agy",
        """import sys
print(
    'Error: Please sign in to view account usage. Launch the CLI without arguments to sign in.',
    file=sys.stderr,
)
sys.exit(1)
""",
    )
    reading = probe_antigravity(executable=fake, timeout=5)
    assert reading.ok is False
    assert (
        reading.error
        == 'Signed out of the Antigravity CLI. Run "agy login" or, on older versions, "agy".'
    )


def test_antigravity_probe_reports_older_cli_without_usage_subcommand(tmp_path: Path) -> None:
    fake = fake_executable(
        tmp_path,
        "agy",
        """import sys
print(
    'Usage of agy:\\n  --print\\nAvailable subcommands:\\n  update          Update CLI',
    file=sys.stderr,
)
sys.exit(1)
""",
    )
    reading = probe_antigravity(executable=fake, timeout=5)
    assert reading.ok is False
    assert reading.error is not None
    assert '"agy update"' in reading.error


def test_antigravity_probe_aborts_immediately_on_auth_prompt(tmp_path: Path) -> None:
    pid_path = tmp_path / "agy.pid"
    fake = fake_executable(
        tmp_path,
        "agy",
        f"""import os, pathlib, sys, time
pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding='utf-8')
print('Authentication required. Please visit the URL to log in:', file=sys.stderr, flush=True)
time.sleep(60)
""",
    )
    started = time.monotonic()
    reading = probe_antigravity(executable=fake, timeout=10)
    elapsed = time.monotonic() - started

    assert reading.ok is False
    assert reading.error is not None
    assert '"agy"' in reading.error
    assert elapsed < 3
    child_pid = int(pid_path.read_text(encoding="utf-8"))
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(child_pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    assert not status or status.startswith("Z")


def test_antigravity_probe_surfaces_json_error_envelope(tmp_path: Path) -> None:
    fake = fake_executable(
        tmp_path,
        "agy",
        """import json, sys
print(json.dumps({"status": "ERROR", "error": "backend unavailable"}))
sys.exit(1)
""",
    )
    reading = probe_antigravity(executable=fake, timeout=5)
    assert reading.ok is False
    assert reading.error == "backend unavailable"


@pytest.mark.parametrize(
    ("groups", "reason"),
    [
        (None, "no metered limits"),
        ([{"name": "Shared pool", "description": "Pooled."}], "no metered limits"),
        (
            [{"name": "Gemini Models", "buckets": [{"window": "5h"}]}],
            "a limit without a percentage",
        ),
        (
            [{"name": "Gemini Models", "buckets": [{"window": "5h", "remaining_amount": 40}]}],
            "a limit without a percentage",
        ),
        (
            [{"name": "Gemini Models", "buckets": [{"remaining_fraction": 7}]}],
            "output format changed",
        ),
    ],
)
def test_antigravity_probe_says_why_there_is_no_percentage(
    tmp_path: Path, groups: object, reason: str
) -> None:
    report = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": groups}}}
    fake = fake_executable(
        tmp_path, "agy", f"import sys\nsys.stdout.write({json.dumps(report)!r})\n"
    )
    reading = probe_antigravity(executable=fake, timeout=5)
    assert not reading.ok
    assert reason in reading.error


def test_antigravity_failed_report_is_not_called_unmetered(tmp_path: Path) -> None:
    report = {"status": "ERROR", "command": {"name": "usage", "data": {"groups": None}}}
    fake = fake_executable(
        tmp_path, "agy", f"import sys\nsys.stdout.write({json.dumps(report)!r})\n"
    )
    reading = probe_antigravity(executable=fake, timeout=5)
    assert not reading.ok
    assert "output format changed" in reading.error


def test_antigravity_probe_timeout_kills_child(tmp_path: Path) -> None:
    pid_path = tmp_path / "agy-timeout.pid"
    fake = fake_executable(
        tmp_path,
        "agy",
        f"""import os, pathlib, time
pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid()), encoding='utf-8')
time.sleep(60)
""",
    )
    reading = probe_antigravity(executable=fake, timeout=1)
    assert reading.ok is False
    assert reading.error == "timed out after 1s"
    child_pid = int(pid_path.read_text(encoding="utf-8"))
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(child_pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    assert not status or status.startswith("Z")


def test_antigravity_probe_timeout_kills_descendant_holding_stdout_open(tmp_path: Path) -> None:
    descendant_pid_path = tmp_path / "agy-descendant.pid"
    fake = fake_executable(
        tmp_path,
        "agy",
        f"""import pathlib, subprocess, sys
descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
pathlib.Path({str(descendant_pid_path)!r}).write_text(str(descendant.pid), encoding='utf-8')
""",
    )
    reading = probe_antigravity(executable=fake, timeout=1)
    assert reading.ok is False
    assert reading.error == "timed out after 1s"
    descendant_pid = int(descendant_pid_path.read_text(encoding="utf-8"))
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(descendant_pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    assert not status or status.startswith("Z")


def test_purge_claude_session_rejects_path_traversal_and_absolute_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude-config"
    projects = config_dir / "projects"
    real_project = projects / "-home-user-real-project"
    real_project.mkdir(parents=True)
    real_transcript = real_project / "keep-me.jsonl"
    real_transcript.write_text("{}\n", encoding="utf-8")

    # Simulate a brand-new real project created concurrently during the probe.
    concurrent_project = projects / "-home-user-concurrent-project"
    concurrent_project.mkdir()
    concurrent_transcript = concurrent_project / "session.jsonl"
    concurrent_transcript.write_text("{}\n", encoding="utf-8")

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    preexisting = {real_project}
    probe_cwd = tmp_path / "ai-usage-probe-xyz"

    for hostile_id in (
        "../-home-user-real-project/keep-me",
        str(real_transcript.with_suffix("")),
    ):
        _purge_claude_session(hostile_id, probe_cwd, preexisting)

    assert concurrent_project.is_dir()
    assert concurrent_transcript.exists()
    assert real_transcript.exists()


def test_claude_probe_timeout_kills_descendant_holding_stdout_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    descendant_pid_path = tmp_path / "claude-descendant.pid"
    fake = fake_executable(
        tmp_path,
        "claude",
        f"""import pathlib, subprocess, sys, time
descendant = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
pathlib.Path({str(descendant_pid_path)!r}).write_text(str(descendant.pid), encoding='utf-8')
time.sleep(60)
""",
    )
    started = time.monotonic()
    reading = probe_claude(executable=fake, timeout=1)
    elapsed = time.monotonic() - started

    assert reading.ok is False
    assert reading.error == "timed out after 1s"
    assert elapsed < 5
    descendant_pid = int(descendant_pid_path.read_text(encoding="utf-8"))
    status = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(descendant_pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    assert not status or status.startswith("Z")


def test_stdio_jsonrpc_ignores_bool_id_and_null_error() -> None:
    result, error = _stdio_jsonrpc_request(
        command(
            """import json
import sys
for line in sys.stdin:
    request = json.loads(line)
    if request.get('id') == 1:
        print(json.dumps({'id': True, 'result': {'wrong': True}}), flush=True)
        print(json.dumps({'id': 1, 'error': None, 'result': {'used': 42}}), flush=True)
        break
"""
        ),
        ({"id": 1, "method": "usage"},),
        timeout=2,
    )

    assert error is None
    assert result == {"used": 42}


def test_probe_all_deduplicates_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_codex(*, timeout: float = 25.0) -> ProviderUsage:
        assert timeout > 0
        calls.append("codex")
        return ProviderUsage(
            id="codex",
            display_name="Codex",
            source="test",
            checked_at=datetime(2026, 8, 4, 20, 0, tzinfo=UTC).isoformat(),
            windows=(UsageWindow(label="Session", used_percent=10.0, is_primary=True),),
        )

    monkeypatch.setitem(probes.PROBES, "codex", fake_codex)
    results = probe_all(["codex", "codex"], timeout=2)

    assert calls == ["codex"]
    assert [r.id for r in results] == ["codex"]


def test_probe_all_reports_failure_for_hung_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def hung_probe(**_kwargs: object) -> ProviderUsage:
        time.sleep(10)
        raise AssertionError("unreachable")

    monkeypatch.setitem(probes.PROBES, "codex", hung_probe)
    monkeypatch.setattr(probes, "JOIN_GRACE_SECONDS", 0.05)

    started = time.monotonic()
    results = probe_all(["codex"], timeout=0.05)
    elapsed = time.monotonic() - started

    assert elapsed < 2
    assert len(results) == 1
    assert results[0].id == "codex"
    assert results[0].ok is False
    assert results[0].error is not None
    assert "timed out" in results[0].error.lower()


@pytest.mark.parametrize(
    "argv",
    [
        ["--ttl", "nan"],
        ["--ttl", "-1"],
        ["--ttl", "inf"],
        ["--timeout", "0"],
        ["--timeout", "-5"],
        ["--timeout", "nan"],
        ["--timeout", "inf"],
    ],
)
def test_cli_rejects_invalid_ttl_and_timeout(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2


def test_cli_deduplicates_repeated_provider_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_probe_all(
        ids: list[str], timeout: float = 25.0, *, background: bool
    ) -> list[ProviderUsage]:
        assert not background
        assert timeout > 0
        return [
            ProviderUsage(
                id=pid,
                display_name=pid.title(),
                source="test",
                checked_at=datetime(2026, 8, 4, 20, 0, tzinfo=UTC).isoformat(),
                windows=(UsageWindow(label="Session", used_percent=12.0, is_primary=True),),
            )
            for pid in ids
        ]

    monkeypatch.setattr(cli, "probe_all", fake_probe_all)
    code = cli.main(["--no-cache", "--provider", "codex", "--provider", "codex"])
    payload = json.loads(capsys.readouterr().out)

    assert code == 0
    assert [p["id"] for p in payload["providers"]] == ["codex"]


def test_claude_reads_the_structured_report_from_the_stream(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setattr(probes, "_now", lambda: datetime(2026, 12, 22, 21, tzinfo=UTC))
    fake = fake_executable(
        tmp_path,
        "claude",
        f"""import sys, pathlib
arguments = sys.argv[1:]
assert arguments[arguments.index('--output-format') + 1] == 'stream-json'
assert '--verbose' in arguments
print(pathlib.Path({str(FIXTURES / "claude_usage_stream.jsonl")!r}).read_text())
""",
    )
    reading = probe_claude(fake, timeout=3)
    assert reading.ok, reading.error
    assert reading.source == "claudeUsageReport"
    assert [(w.label, w.used_percent) for w in reading.windows] == [
        ("Weekly", 23),
        ("Weekly (Fable)", 0),
    ]


def test_claude_stream_session_id_drives_transcript_cleanup(tmp_path: Path, monkeypatch) -> None:
    """Only the id finds a transcript whose directory name no longer matches the cwd."""
    projects = tmp_path / "claude-config" / "projects"
    kept = projects / "real-project" / "history.jsonl"
    kept.parent.mkdir(parents=True)
    kept.touch()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setattr(probes, "_now", lambda: datetime(2026, 12, 22, 21, tzinfo=UTC))
    fake = fake_executable(
        tmp_path,
        "claude",
        f"""import pathlib
leftover = pathlib.Path({str(projects / "unrelated-slug")!r})
leftover.mkdir()
(leftover / '00000000-0000-4000-8000-000000000000.jsonl').touch()
print(pathlib.Path({str(FIXTURES / "claude_usage_stream.jsonl")!r}).read_text())
""",
    )
    assert probe_claude(fake, timeout=3).ok
    assert [entry.name for entry in projects.iterdir()] == ["real-project"]
    assert kept.exists()


def test_claude_usage_progress_without_saving_session(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setattr(probes, "_now", lambda: datetime(2026, 12, 11, 23, tzinfo=UTC))
    fake = fake_executable(
        tmp_path,
        "claude",
        f"""import os, sys, pathlib
assert sys.stdin.read() == ''
assert sys.argv[1:3] == ['--print', '/usage']
assert '--no-session-persistence' in sys.argv
assert '--strict-mcp-config' in sys.argv
assert os.environ['ENABLE_CLAUDEAI_MCP_SERVERS'] == 'false'
print(pathlib.Path({str(FIXTURES / "claude_usage_progress.json")!r}).read_text())
""",
    )
    reading = probe_claude(fake, timeout=3)
    assert reading.ok, reading.error
    assert reading.source == "claudePrint"
    assert [(w.label, w.used_percent) for w in reading.windows] == [
        ("Weekly", 100),
        ("Weekly (Fable)", 25),
    ]
    assert reading.windows[0].resets_at == "2026-12-15T01:00:00-05:00"


GROK_HELP = """import sys
if sys.argv[1:] == ['usage', '--help']:
    print("Usage: grok usage [OPTIONS] [SESSION_ID] [TURN]")
    print("  --json    Print the plan's usage limit as JSON")
    sys.exit()
"""


def test_grok_native_without_agent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(probes, "_now", lambda: datetime(2026, 12, 11, 23, tzinfo=UTC))
    fake = fake_executable(
        tmp_path,
        "grok",
        GROK_HELP
        + f"""import pathlib
assert sys.argv[1:] == ['usage', '--json']
assert sys.stdin.read() == ''
print(pathlib.Path({str(FIXTURES / "grok_usage.json")!r}).read_text())
""",
    )
    reading = probes.probe_grok(fake, timeout=3)
    assert reading.ok, reading.error
    assert reading.source == "grokUsage"
    assert len(reading.windows) == 1
    week = reading.windows[0]
    assert week.label == "Weekly"
    assert week.used_percent == pytest.approx(7.6923076923)
    assert datetime.fromisoformat(week.resets_at) == datetime(2026, 12, 15, 7, 8, tzinfo=UTC)


@pytest.mark.parametrize(
    "unsupported",
    [
        """import sys
if sys.argv[1:] == ['usage', '--help']:
    print('Usage: grok usage <SESSION_ID> [TURN]')
    sys.exit()
""",
        """import sys
if sys.argv[1:] == ['usage', '--help']:
    sys.exit("error: unrecognized subcommand 'usage'")
""",
        GROK_HELP
        + """if sys.argv[1:] == ['usage', '--json']:
    sys.exit("Error: `grok usage` can't show your plan's usage here yet. "
             "Run /usage inside grok instead.")
""",
    ],
)
def test_grok_legacy_or_unsupported_account_uses_isolated_acp(tmp_path: Path, unsupported: str):
    fake = fake_executable(
        tmp_path,
        "grok",
        unsupported
        + """import json
assert sys.argv[1:] == ['agent','--no-leader','stdio']
assert json.loads(sys.stdin.readline())['method'] == 'initialize'
request = json.loads(sys.stdin.readline())
assert request['method'] == '_x.ai/billing'
print(json.dumps({'id': request['id'], 'result': {'config': {'creditUsagePercent': 13}}}))
""",
    )
    reading = probes.probe_grok(fake, timeout=3)
    assert reading.ok, reading.error
    assert reading.source == "grokAgentStdio"
    assert reading.primary_window.used_percent == 13


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("sys.exit('Authentication required')", "grok login"),
        ("sys.exit('You are not signed in.')", "grok login"),
        ("print('Usage limits are managed by your team.')", "managed by your team"),
        ("sys.exit('Backend unavailable')", "Backend unavailable"),
        ("print('not json')", "format"),
        ("print('{}')", "format"),
        ("import time; time.sleep(60)", "timed out"),
    ],
)
def test_grok_does_not_retry_other_failures(tmp_path: Path, outcome: str, reason: str):
    marker = tmp_path / "tried-acp"
    fake = fake_executable(
        tmp_path,
        "grok",
        GROK_HELP
        + f"""import pathlib
if sys.argv[1:] != ['usage','--json']:
    pathlib.Path({str(marker)!r}).touch()
    sys.exit(2)
{outcome}
""",
    )
    reading = probes.probe_grok(fake, timeout=1)
    assert not reading.ok
    assert reason in reading.error
    assert not marker.exists()


@pytest.mark.parametrize(
    ("background", "rpc_error"), [(False, None), (True, None), (True, -32602), (True, -32000)]
)
def test_codex_background_skips_detail_fetch_and_only_retries_invalid_params(
    tmp_path: Path, monkeypatch, background, rpc_error
):
    requests = tmp_path / "requests"
    fake_executable(
        tmp_path,
        "codex",
        f"""import sys, json
assert sys.argv[1:] == ['app-server']
for line in sys.stdin:
    request=json.loads(line)
    if request.get('method') != 'account/rateLimits/read':
        continue
    params=request.get('params')
    with open({str(requests)!r}, "a") as log:
        print(json.dumps(params),file=log)
    if params and {rpc_error!r}:
        response={{'error':{{'code':{rpc_error!r},'message':'server error'}}}}
    else:
        response={{'result':{{
            'ordinaryUsageAllowed':False,
            'rateLimits':{{'primary':{{'usedPercent':82}},'rateLimitReachedType':'rate_limit_reached'}},
            'rateLimitResetCredits':{{'availableCount':2, 'credits':None}}
        }}}}
    print(json.dumps({{'id':request['id'],**response}}),flush=True)
""",
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    (reading,) = probe_all(["codex"], timeout=3, background=background)
    expected = [{"excludeResetCreditDetails": True}] if background else [None]
    if rpc_error == -32602:
        expected.append(None)
    assert [json.loads(line) for line in requests.read_text().splitlines()] == expected
    if rpc_error == -32000:
        assert reading.error == "server error"
        return
    assert reading.ok
    assert reading.ordinary_usage_allowed is False
    assert reading.primary_window.rate_limit_reached_type == "rate_limit_reached"
    assert reading.banked_resets.available_count == 2


def test_grok_help_failure_does_not_attempt_billing(tmp_path: Path) -> None:
    fake = fake_executable(
        tmp_path,
        "grok",
        """import sys
assert sys.argv[1:] == ['usage','--help']
sys.exit('Configuration corrupt')
""",
    )
    assert probes.probe_grok(fake, timeout=3).error == "Configuration corrupt"
