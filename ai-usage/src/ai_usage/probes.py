"""Subprocess probes that read live usage from the Claude, Codex, Grok, and Antigravity CLIs.

Every probe is free: they consume no tokens and make no model calls. We shell out to
the vendor CLIs on purpose rather than calling the undocumented HTTP usage endpoints
directly, so that OAuth storage, token refresh, and endpoint churn stay the vendors'
problem instead of ours.
"""

from __future__ import annotations

import json
import os
import queue
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .models import ProviderUsage, failed
from .parsers import (
    antigravity_missing_reason,
    build_provider,
    claude_messages,
    parse_antigravity_usage,
    parse_claude_usage,
    parse_claude_usage_report,
    parse_codex_banked_resets,
    parse_codex_rate_limits,
    parse_grok_billing,
    parse_grok_usage,
)
from .providers import PROVIDER_NAMES, PROVIDERS_BY_ID

CODEX_ID = "codex"
CODEX_NAME = PROVIDERS_BY_ID[CODEX_ID].display_name
CLAUDE_ID = "claude"
CLAUDE_NAME = PROVIDERS_BY_ID[CLAUDE_ID].display_name
GROK_ID = "grok"
GROK_NAME = PROVIDERS_BY_ID[GROK_ID].display_name
ANTIGRAVITY_ID = "antigravity"
ANTIGRAVITY_NAME = PROVIDERS_BY_ID[ANTIGRAVITY_ID].display_name

# Grok namespaces its ACP extensions under a leading underscore, per the protocol's
# convention for unstable methods. Without it the agent answers "Method not found".
GROK_BILLING_METHOD = "_x.ai/billing"

JSONRPC_INTERNAL_ERROR = -32603

# How the Grok CLI and its billing service word a missing or lapsed sign-in.
GROK_SIGNED_OUT_PHRASES = (
    "authentication required",
    "not signed in",
    "invalid or expired credentials",
)

DEFAULT_TIMEOUT = 25.0
JOIN_GRACE_SECONDS = 5.0

# Claude session ids are UUIDs. Anything else is not a name we will act on.
SESSION_ID_RE = re.compile(r"[0-9a-fA-F-]{8,64}")


@dataclass(frozen=True, slots=True)
class _IsolatedResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    aborted: bool = False


def _run_isolated_command(
    command: list[str],
    *,
    cwd: Path,
    timeout: float,
    env: dict[str, str] | None = None,
    abort_on_stderr: bytes | None = None,
) -> _IsolatedResult:
    """Run a CLI command in an isolated process group and kill the group on timeout/abort."""
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stdout, stderr = process.stdout, process.stderr
    if stdout is None or stderr is None:  # pragma: no cover - configured pipes always exist
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=5)
        raise OSError(f"{command[0]} pipes unavailable")

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    aborted = False
    timed_out = False
    deadline = time.monotonic() + timeout
    selector = selectors.DefaultSelector()
    selector.register(stdout, selectors.EVENT_READ, "stdout")
    selector.register(stderr, selectors.EVENT_READ, "stderr")

    reaped = False
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            ready = selector.select(timeout=remaining)
            if not ready:
                timed_out = True
                break
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if key.data == "stdout":
                    stdout_chunks.append(chunk)
                else:
                    stderr_chunks.append(chunk)
                    if (
                        abort_on_stderr is not None
                        and abort_on_stderr in b"".join(stderr_chunks).lower()
                    ):
                        aborted = True
                        break
            if aborted:
                break

        if not aborted and not timed_out:
            try:
                process.wait(timeout=max(0.0, deadline - time.monotonic()))
                reaped = True
            except subprocess.TimeoutExpired:
                timed_out = True
    finally:
        selector.close()
        if not reaped:
            # Kill the whole process group before wait() reaps the leader, so process.pid
            # cannot be reused and any descendant holding pipes open is terminated too.
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=5)
        with suppress(OSError, ValueError):
            stdout.close()
        with suppress(OSError, ValueError):
            stderr.close()

    return _IsolatedResult(
        returncode=process.returncode if reaped else None,
        stdout=b"".join(stdout_chunks).decode("utf-8", errors="replace"),
        stderr=b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        timed_out=timed_out,
        aborted=aborted,
    )


def _now() -> datetime:
    return datetime.now(UTC).astimezone()


def _claude_config_dir() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".claude"


def _claude_projects_dir() -> Path:
    return _claude_config_dir() / "projects"


def _project_dirs() -> set[Path]:
    projects = _claude_projects_dir()
    if not projects.is_dir():
        return set()
    try:
        return {entry for entry in projects.iterdir() if not entry.is_symlink() and entry.is_dir()}
    except OSError:
        return set()


def _slug(value: str) -> str:
    """Normalize to the alphabet Claude's project-dir slug survives.

    Claude maps both `/` and `_` (and possibly more) to `-`, so rather than trying to
    reimplement its slug we collapse every non-alphanumeric run on both sides and
    compare that.
    """
    return re.sub(r"[^A-Za-z0-9]+", "-", value).strip("-").lower()


def _purge_claude_session(session_id: str | None, probe_cwd: Path, preexisting: set[Path]) -> None:
    """Delete the transcript Claude writes for the probe.

    Older CLIs could persist a session JSONL despite our no-persistence flag under
    `<config>/projects/<slugified-cwd>/`. At widget polling cadence that would leave
    hundreds of junk transcripts per day and inflate the local activity stats, so we
    clean up after ourselves.

    Only directories that did not exist before this probe are ever removed, so a bug in
    the matching cannot touch a real project's history.
    """
    projects = _claude_projects_dir()
    if not projects.is_dir():
        return

    # Validate CLI-supplied session_id before touching the filesystem so path separators
    # or traversal segments can never reach outside `candidate` into real project history.
    valid_session_id = (
        session_id if isinstance(session_id, str) and SESSION_ID_RE.fullmatch(session_id) else None
    )

    wanted = _slug(str(probe_cwd))
    for candidate in _project_dirs() - preexisting:
        matches_cwd = _slug(candidate.name) == wanted
        holds_session = (
            valid_session_id is not None and (candidate / f"{valid_session_id}.jsonl").exists()
        )
        if matches_cwd or holds_session:
            shutil.rmtree(candidate, ignore_errors=True)

    # If the probe's directory already existed (a rerun inside the same tick), the
    # transcript is still in it. Match the directory by the probe's own temp-dir slug and
    # delete the exact file.
    if valid_session_id is not None:
        for candidate in _project_dirs():
            if _slug(candidate.name) == wanted:
                (candidate / f"{valid_session_id}.jsonl").unlink(missing_ok=True)


@contextmanager
def _probe_workspace() -> Generator[Path]:
    with tempfile.TemporaryDirectory(prefix="ai-usage-probe-") as raw:
        yield Path(raw).resolve()


def _claude_signed_out(
    executable: str, workspace: Path, environment: dict[str, str], timeout: float
) -> bool:
    """Ask `claude auth status` whether the CLI is signed out.

    When signed out, `claude --print /usage` still exits 0 and prints a local session
    cost table instead of subscription limits, which otherwise looks like a format change.
    """
    try:
        completed = _run_isolated_command(
            [executable, "auth", "status"],
            cwd=workspace,
            env=environment,
            timeout=min(timeout, 5.0),
        )
    except OSError:
        return False
    if completed.timed_out:
        return False
    try:
        status = json.loads(completed.stdout)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(status, dict) and status.get("loggedIn") is False


def probe_claude(
    executable: str = PROVIDERS_BY_ID[CLAUDE_ID].cli, timeout: float = DEFAULT_TIMEOUT
) -> ProviderUsage:
    checked_at = _now()
    if shutil.which(executable) is None:
        return failed(
            CLAUDE_ID,
            CLAUDE_NAME,
            checked_at.isoformat(),
            f"{PROVIDERS_BY_ID[CLAUDE_ID].cli} CLI not found",
        )

    environment = {
        **os.environ,
        # Keep the probe hermetic: no MCP servers, no project config, no model call.
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    }
    command = [
        executable,
        "--print",
        "/usage",
        "--no-session-persistence",
        # Only the stream carries the structured usage report, and --print requires
        # --verbose with it.
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "plan",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
    ]

    session_id: str | None = None
    signed_out = False
    with _probe_workspace() as workspace:
        preexisting = _project_dirs()
        try:
            completed = _run_isolated_command(
                command,
                cwd=workspace,
                env=environment,
                timeout=timeout,
            )
        except OSError as error:
            return failed(CLAUDE_ID, CLAUDE_NAME, checked_at.isoformat(), str(error))

        if completed.timed_out:
            _purge_claude_session(None, workspace, preexisting)
            return failed(
                CLAUDE_ID, CLAUDE_NAME, checked_at.isoformat(), f"timed out after {timeout:g}s"
            )

        for message in claude_messages(completed.stdout):
            if isinstance(message.get("session_id"), str):
                session_id = message["session_id"]
        _purge_claude_session(session_id, workspace, preexisting)

        if completed.returncode != 0:
            detail = (completed.stderr or "").strip().splitlines()
            message = detail[-1] if detail else f"exited with code {completed.returncode}"
            return failed(CLAUDE_ID, CLAUDE_NAME, checked_at.isoformat(), message)

        source = "claudeUsageReport"
        windows = parse_claude_usage_report(completed.stdout)
        if windows is None:
            source = "claudePrint"
            windows = parse_claude_usage(completed.stdout, checked_at)
        if not windows:
            signed_out = _claude_signed_out(executable, workspace, environment, timeout)

    if not windows:
        message = (
            'Signed out of Claude Code. Run "claude auth login" in a terminal to sign back in.'
            if signed_out
            else "no usage windows in output (subscription required, or output format changed)"
        )
        return failed(CLAUDE_ID, CLAUDE_NAME, checked_at.isoformat(), message)
    return build_provider(CLAUDE_ID, CLAUDE_NAME, source, checked_at, windows)


def _stdio_jsonrpc_request(
    command: list[str],
    messages: tuple[dict[str, Any], ...],
    timeout: float,
    response_id: int = 1,
    *,
    retry_without_params: bool = False,
) -> tuple[Any | None, str | None]:
    """Run one JSON-RPC exchange against a CLI that speaks JSON-RPC over stdio.

    Both `codex app-server` and `grok agent stdio` exit as soon as stdin closes, so the
    request has to be issued over a live pipe and the response read incrementally rather
    than via `communicate()`. `messages` is written in order; the first response
    carrying `response_id` is returned and everything else (notifications, handshake
    replies) is ignored. A caller can opt into one retry of the last request with
    null parameters if the server explicitly rejects the parameters (-32602).
    """
    program = command[0]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            # The probe owns its session, so cleanup can also stop any helper process
            # that inherited its stdout pipe without touching interactive CLI sessions.
            start_new_session=True,
        )
    except OSError as error:
        return None, str(error)

    stdout, stdin = process.stdout, process.stdin
    if stdout is None or stdin is None:  # pragma: no cover - configured pipes always exist
        _stop_jsonrpc_process(process, stdin, stdout, None)
        return None, f"{program} pipes unavailable"

    responses: queue.Queue[tuple[str, Any]] = queue.Queue()

    def pump() -> None:
        expected_id = response_id
        try:
            for line in stdout:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict):
                    msg_id = message.get("id")
                    if not isinstance(msg_id, bool) and msg_id == expected_id:
                        detail = message.get("error")
                        if (
                            retry_without_params
                            and expected_id == response_id
                            and isinstance(detail, dict)
                            and detail.get("code") == -32602
                        ):
                            expected_id += 1
                            responses.put(("retry", None))
                            continue
                        responses.put(("response", message))
                        return
        finally:
            # EOF is a result: without this signal a CLI that exits before replying
            # makes the panel wait for the full timeout on every refresh.
            responses.put(("eof", None))

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    response: Any | None = None
    error: str | None = None
    deadline = time.monotonic() + timeout
    try:
        for message in messages:
            stdin.write(json.dumps(message) + "\n")
            stdin.flush()
        kind, response = responses.get(timeout=timeout)
        if kind == "retry":
            retry = {**messages[-1], "id": response_id + 1, "params": None}
            stdin.write(json.dumps(retry) + "\n")
            stdin.flush()
            kind, response = responses.get(timeout=max(0.0, deadline - time.monotonic()))
        if kind == "eof":
            error = f"{program} exited before responding"
    except (OSError, ValueError) as write_error:
        error = f"{program} closed early ({write_error})"
    except queue.Empty:
        error = f"timed out after {timeout:g}s"
    finally:
        _stop_jsonrpc_process(process, stdin, stdout, reader)

    if error is not None:
        return None, error

    if not isinstance(response, dict):  # pragma: no cover - reader only queues dictionaries
        return None, f"{program} returned an invalid response"
    if response.get("error") is not None:
        detail = response["error"]
        text = detail.get("message") if isinstance(detail, dict) else str(detail)
        if isinstance(detail, dict) and detail.get("code") == JSONRPC_INTERNAL_ERROR:
            # The message is only ever "Internal error"; `data` holds the actual cause.
            data = detail.get("data")
            if isinstance(data, str) and data.strip():
                text = data.strip()
        return None, str(text or f"{program} returned an error")
    return response.get("result"), None


def _stop_jsonrpc_process(
    process: subprocess.Popen[str],
    stdin: Any,
    stdout: Any,
    reader: threading.Thread | None,
) -> None:
    """Stop the probe's process group and release its pipes without blocking on I/O."""
    if stdin is not None:
        with suppress(OSError, ValueError):
            stdin.close()

    # A CLI can spawn descendants that inherit stdout. Killing only `process` leaves
    # that pipe open and can make `stdout.close()` wait forever on the reader's I/O
    # lock. `start_new_session=True` gives this short-lived probe an isolated group.
    with suppress(OSError):
        os.killpg(process.pid, signal.SIGKILL)
    with suppress(OSError, subprocess.TimeoutExpired):  # pragma: no cover - kill normally reaps it
        process.wait(timeout=5)
    if reader is not None:
        reader.join(timeout=5)
        if reader.is_alive():  # pragma: no cover - SIGKILL closes every owned pipe
            return
    if stdout is not None:
        with suppress(OSError, ValueError):
            stdout.close()


def probe_codex(
    executable: str = PROVIDERS_BY_ID[CODEX_ID].cli,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    background: bool = False,
) -> ProviderUsage:
    checked_at = _now()
    if shutil.which(executable) is None:
        return failed(
            CODEX_ID,
            CODEX_NAME,
            checked_at.isoformat(),
            f"{PROVIDERS_BY_ID[CODEX_ID].cli} CLI not found",
        )

    result, error = _stdio_jsonrpc_request(
        [executable, "app-server"],
        (
            {
                "id": 0,
                "method": "initialize",
                "params": {
                    "clientInfo": {
                        "name": "ai-usage-widget",
                        "title": "AI Usage Widget",
                        "version": __version__,
                    }
                },
            },
            {"method": "initialized", "params": {}},
            {
                "id": 1,
                "method": "account/rateLimits/read",
                "params": {"excludeResetCreditDetails": True} if background else None,
            },
        ),
        timeout,
        retry_without_params=background,
    )
    if error is not None:
        return failed(CODEX_ID, CODEX_NAME, checked_at.isoformat(), error)

    windows = parse_codex_rate_limits(result)
    if not windows:
        return failed(
            CODEX_ID,
            CODEX_NAME,
            checked_at.isoformat(),
            "no rate limit windows (API key or usage-based account?)",
        )
    return build_provider(
        CODEX_ID,
        CODEX_NAME,
        "codexAppServer",
        checked_at,
        windows,
        banked_resets=parse_codex_banked_resets(result),
        ordinary_usage_allowed=(
            result.get("ordinaryUsageAllowed") if isinstance(result, dict) else None
        ),
    )


def _grok_missing_reason(result: Any) -> str:
    """Explain an empty Grok reading.

    Grok omits `creditUsagePercent` until the period has some usage on it, so this is
    the expected state at the start of a week rather than a fault. Say so, and do not
    imply the plan is at zero when what we actually have is nothing.
    """
    if not isinstance(result, dict):
        return "unrecognized billing response from the Grok CLI"
    tier = result.get("subscription_tier")
    plan = f" ({tier})" if isinstance(tier, str) and tier.strip() else ""
    return (
        f"the Grok CLI reported no usage yet for the current plan period{plan}. "
        "A bar appears once Grok starts reporting one."
    )


def _grok_error_message(error: str) -> str:
    """Turn Grok's bare sign-in errors into the step that fixes them.

    Grok's browser sign-in can lapse, and from then on every poll fails the same way
    until someone signs in again, so say how.
    """
    lowered = error.lower()
    if any(phrase in lowered for phrase in GROK_SIGNED_OUT_PHRASES):
        return 'Signed out of the Grok CLI. Run "grok login" in a terminal to sign back in.'
    return error


def _run_grok_usage(executable: str, deadline: float) -> _IsolatedResult | None:
    """Return None only when the CLI lacks the native plan command."""
    with _probe_workspace() as workspace:
        # Older builds have only a session-token command or interpret words as prompts.
        # Confirm the plan flag with --help before issuing any non-help command.
        help_result = _run_isolated_command(
            [executable, "usage", "--help"],
            cwd=workspace,
            timeout=max(0, deadline - time.monotonic()),
        )
        if help_result.timed_out:
            return help_result
        if help_result.returncode != 0:
            if "unrecognized subcommand 'usage'" in help_result.stderr:
                return None
            return help_result
        help_text = help_result.stdout
        if "Usage: grok usage " not in help_text or "--json" not in help_text:
            return None
        result = _run_isolated_command(
            [executable, "usage", "--json"],
            cwd=workspace,
            timeout=max(0, deadline - time.monotonic()),
        )
        # Stable Linux 1.0.106 advertises the option but may lack the plan service.
        # Authentication, network and payload errors must never trigger a second read.
        if result.returncode and "can't show your plan's usage here yet" in result.stderr:
            return None
        return result


def probe_grok(
    executable: str = PROVIDERS_BY_ID[GROK_ID].cli, timeout: float = DEFAULT_TIMEOUT
) -> ProviderUsage:
    checked_at = _now()
    if shutil.which(executable) is None:
        return failed(
            GROK_ID,
            GROK_NAME,
            checked_at.isoformat(),
            f"{PROVIDERS_BY_ID[GROK_ID].cli} CLI not found",
        )

    deadline = time.monotonic() + timeout
    try:
        native = _run_grok_usage(executable, deadline)
    except OSError as error:
        return failed(GROK_ID, GROK_NAME, checked_at.isoformat(), str(error))

    remaining = deadline - time.monotonic()
    if remaining <= 0 or (native is not None and native.timed_out):
        return failed(GROK_ID, GROK_NAME, checked_at.isoformat(), f"timed out after {timeout:g}s")
    if native is not None:
        if native.returncode != 0:
            lines = native.stderr.strip().splitlines()
            detail = lines[-1] if lines else f"grok usage exited with code {native.returncode}"
            return failed(GROK_ID, GROK_NAME, checked_at.isoformat(), _grok_error_message(detail))
        windows = parse_grok_usage(native.stdout)
        if not windows:
            # Team deployments print a sentence instead of a report, and still exit 0.
            team_managed = "managed by your team" in f"{native.stdout}{native.stderr}".lower()
            return failed(
                GROK_ID,
                GROK_NAME,
                checked_at.isoformat(),
                "Grok usage limits are managed by your team"
                if team_managed
                else "Incomplete Grok plan usage or unrecognized output format",
            )
        return build_provider(GROK_ID, GROK_NAME, "grokUsage", checked_at, windows)

    # `--no-leader` keeps the probe out of the shared leader process the interactive CLI
    # attaches to, so polling can never disturb a running Grok session. The exchange
    # opens no session and makes no model call, so there is no transcript to clean up.
    result, error = _stdio_jsonrpc_request(
        [executable, "agent", "--no-leader", "stdio"],
        (
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            },
            {"jsonrpc": "2.0", "id": 1, "method": GROK_BILLING_METHOD, "params": {}},
        ),
        remaining,
    )
    if error is not None:
        return failed(GROK_ID, GROK_NAME, checked_at.isoformat(), _grok_error_message(error))

    windows = parse_grok_billing(result)
    if not windows:
        return failed(GROK_ID, GROK_NAME, checked_at.isoformat(), _grok_missing_reason(result))
    return build_provider(GROK_ID, GROK_NAME, "grokAgentStdio", checked_at, windows)


def _antigravity_error_message(error: str) -> str:
    """Turn Antigravity's auth prompt or error into the step that fixes it."""
    lowered = error.lower()
    if "authentication required" in lowered or "please sign in" in lowered:
        return 'Signed out of the Antigravity CLI. Run "agy login" or, on older versions, "agy".'
    return error


def _antigravity_envelope_error(output: str) -> str | None:
    try:
        decoded = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(decoded, dict):
        raw_error = decoded.get("error")
        if isinstance(raw_error, str) and raw_error.strip():
            return raw_error.strip()
    return None


def _run_antigravity_usage(
    command: list[str], cwd: Path, timeout: float
) -> tuple[str | None, str | None]:
    """Run `agy --log-file /dev/null usage --json` in an isolated process group.

    Signed-out `agy usage` exits immediately with a sign-in error, while older or
    interactive auth flows can print "Authentication required" to stderr and wait for an
    OAuth callback even with stdin closed. Multiplex stdout and stderr on the main thread
    and kill the isolated process group before reaping `process` if that prompt appears or
    the deadline expires.
    """
    try:
        completed = _run_isolated_command(
            command,
            cwd=cwd,
            timeout=timeout,
            abort_on_stderr=b"authentication required",
        )
    except OSError as error:
        return None, str(error)

    if completed.aborted:
        return None, _antigravity_error_message("Authentication required")
    if completed.timed_out:
        return None, f"timed out after {timeout:g}s"

    raw_stdout = completed.stdout
    if completed.returncode != 0:
        envelope_error = _antigravity_envelope_error(raw_stdout)
        if envelope_error is not None:
            return None, _antigravity_error_message(envelope_error)
        raw_stderr = completed.stderr
        if "usage of agy:" in raw_stderr.lower() or "usage of agy:" in raw_stdout.lower():
            return (
                None,
                'Antigravity CLI does not support "agy usage" yet. Run "agy update" in a terminal.',
            )
        detail = [line.strip() for line in raw_stderr.splitlines() if line.strip()]
        message = detail[-1] if detail else f"exited with code {completed.returncode}"
        return None, _antigravity_error_message(message)

    return raw_stdout, None


def probe_antigravity(
    executable: str = PROVIDERS_BY_ID[ANTIGRAVITY_ID].cli, timeout: float = DEFAULT_TIMEOUT
) -> ProviderUsage:
    checked_at = _now()
    if shutil.which(executable) is None:
        return failed(
            ANTIGRAVITY_ID,
            ANTIGRAVITY_NAME,
            checked_at.isoformat(),
            f"{PROVIDERS_BY_ID[ANTIGRAVITY_ID].cli} CLI not found",
        )

    command = [
        executable,
        "--log-file",
        os.devnull,
        "usage",
        "--json",
    ]
    with _probe_workspace() as workspace:
        output, error = _run_antigravity_usage(command, workspace, timeout)
    if error is not None or output is None:
        return failed(
            ANTIGRAVITY_ID,
            ANTIGRAVITY_NAME,
            checked_at.isoformat(),
            error or "agy produced no output",
        )

    windows = parse_antigravity_usage(output)
    if not windows:
        envelope_error = _antigravity_envelope_error(output)
        message = (
            _antigravity_error_message(envelope_error)
            if envelope_error is not None
            else antigravity_missing_reason(output)
            or "no usage windows in output (sign in with agy, or output format changed)"
        )
        return failed(ANTIGRAVITY_ID, ANTIGRAVITY_NAME, checked_at.isoformat(), message)
    return build_provider(ANTIGRAVITY_ID, ANTIGRAVITY_NAME, "agyUsage", checked_at, windows)


PROBES = {
    CODEX_ID: probe_codex,
    CLAUDE_ID: probe_claude,
    GROK_ID: probe_grok,
    ANTIGRAVITY_ID: probe_antigravity,
}


def probe_all(
    provider_ids: list[str], timeout: float = DEFAULT_TIMEOUT, *, background: bool = False
) -> list[ProviderUsage]:
    """Probe the requested providers concurrently; one failure never blocks the others."""
    unique_ids = [pid for pid in dict.fromkeys(provider_ids) if pid in PROBES]
    results: dict[str, ProviderUsage] = {}
    threads: list[threading.Thread] = []

    def run(provider_id: str) -> None:
        try:
            if background and provider_id == CODEX_ID:
                results[provider_id] = probe_codex(timeout=timeout, background=True)
            else:
                results[provider_id] = PROBES[provider_id](timeout=timeout)
        except Exception as error:  # noqa: BLE001 - a probe must never crash the widget
            results[provider_id] = failed(
                provider_id,
                PROVIDER_NAMES.get(provider_id, provider_id),
                _now().isoformat(),
                f"{type(error).__name__}: {error}",
            )

    for provider_id in unique_ids:
        thread = threading.Thread(target=run, args=(provider_id,), daemon=True)
        thread.start()
        threads.append(thread)

    deadline = time.monotonic() + timeout + JOIN_GRACE_SECONDS
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))

    output: list[ProviderUsage] = []
    for pid in unique_ids:
        reading = results.get(pid)
        if reading is None:
            reading = failed(
                pid,
                PROVIDER_NAMES.get(pid, pid),
                _now().isoformat(),
                f"timed out after {timeout:g}s",
            )
        output.append(reading)
    return output
