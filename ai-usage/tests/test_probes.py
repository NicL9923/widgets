"""Subprocess-level tests for the JSON-RPC probe lifecycle."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from ai_usage import probes
from ai_usage.probes import (
    _antigravity_error_message,
    _grok_error_message,
    _stdio_jsonrpc_request,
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
        "Session (Gemini Models)",
        "Weekly (Gemini Models)",
        "Session (Claude and GPT models)",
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
        == 'Signed out of the Antigravity CLI. Run "agy" in a terminal to sign back in.'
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
