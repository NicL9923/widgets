#!/usr/bin/env python3
"""Build a local, ad-hoc-signed menu bar app with a copy of the shared helper."""

from __future__ import annotations

import argparse
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

if sys.version_info < (3, 11):  # noqa: UP036 - this installer also runs before project setup
    sys.exit("Python 3.11 or newer is required.")

# The installer can run before project setup (no venv), so import directly from stdlib-only src/.
_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from ai_usage import __version__  # noqa: E402
from ai_usage.providers import (  # noqa: E402
    CONTRACT_VERSION,
    FORWARDED_ENV_VARS,
    MACOS_BASE_ENV_VARS,
    MACOS_BUNDLE_ID,
    PROVIDER_CLIS,
)

STRICT_SWIFT_FLAGS: tuple[str, ...] = ("-strict-concurrency=complete", "-warnings-as-errors")
PYTHON_ISOLATION_ENV: dict[str, str] = {
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONNOUSERSITE": "1",
    "PYTHONSAFEPATH": "1",
}


def base_python_path(executable: str) -> str:
    """Use Homebrew's stable formula path instead of a patch-specific Cellar binary."""
    path = Path(executable).absolute()
    parts = path.parts
    if "Cellar" in parts:
        index = parts.index("Cellar")
        formula = parts[index + 1] if len(parts) > index + 1 else ""
        match = re.fullmatch(r"python@(\d+\.\d+)", formula)
        if match:
            return str(Path(*parts[:index]) / "opt" / formula / "bin" / f"python{match[1]}")
    return str(path)


def clean_launch_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Keep only Finder-like macOS session variables, dropping caller overrides."""
    env = os.environ if source is None else source
    cleaned = {
        key: value
        for key, value in env.items()
        if key in MACOS_BASE_ENV_VARS or key.startswith("LC_")
    }
    # On Linux CI, shared-library Python builds can rely on LD_LIBRARY_PATH to start.
    if sys.platform != "darwin" and "LD_LIBRARY_PATH" in env:
        cleaned["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH"]
    return cleaned


def launch_app(destination: Path, *, source_env: Mapping[str, str] | None = None) -> None:
    """Open the installed app with a clean environment so caller vars do not leak in."""
    environment = clean_launch_environment(source_env)
    environment["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    subprocess.run(["/usr/bin/open", str(destination)], env=environment, check=True)


def verify_install(destination: Path, config: dict) -> None:
    """Validate the packaged helper without requiring every provider to be signed in."""
    forwarded = {
        key: config["environment"][key]
        for key in FORWARDED_ENV_VARS
        if key in config["environment"]
    }
    environment = {
        **clean_launch_environment(),
        **forwarded,
        **PYTHON_ISOLATION_ENV,
        "PATH": config["path"],
        "PYTHONPATH": str(destination / "Contents/Resources/helper"),
    }
    for provider in PROVIDER_CLIS:
        found = shutil.which(provider, path=config["path"]) is not None
        print(f"{provider} CLI: {'found' if found else 'not found'}")
    result = subprocess.run(
        [config["python"], "-m", "ai_usage", "--timeout", "20"],
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=65,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError("The installed helper failed. Check Python and rerun the installer.")
    try:
        report = json.loads(result.stdout)
        if report["version"] != CONTRACT_VERSION or not isinstance(report["providers"], list):
            raise ValueError("Unsupported helper report")
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeError("The installed helper did not return a usage report.") from error
    for provider in report["providers"]:
        state = "available" if provider.get("hasReading") else "unavailable"
        print(f"{provider['displayName']}: {state}")
    if result.returncode == 1:
        print("No usage available yet. Check the CLI sign-ins.")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(destination)], check=True)


def write_launcher(launcher: Path, destination: Path, config: dict) -> None:
    launcher.parent.mkdir(parents=True, exist_ok=True)
    helper_path = destination / "Contents/Resources/helper"
    env_assignments = [
        *(shlex.quote(f"{key}={value}") for key, value in PYTHON_ISOLATION_ENV.items()),
        *(shlex.quote(f"{key}={value}") for key, value in config["environment"].items()),
        shlex.quote(f"PYTHONPATH={helper_path}"),
        shlex.quote(f"PATH={config['path']}"),
    ]
    launcher.write_text(
        "#!/bin/sh\nexec env "
        + " ".join(env_assignments)
        + " "
        + shlex.quote(config["python"])
        + ' -m ai_usage "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--install", action="store_true", help="Install to ~/Applications and open."
    )
    parser.add_argument("--no-open", action="store_true", help="Do not launch after installation.")
    parser.add_argument("--output", type=Path, help="App destination. Default: build/AI Usage.app.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Enable strict concurrency checking and treat Swift warnings as errors.",
    )
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The menu bar app must be built on macOS.")
    if sys.version_info < (3, 11):  # noqa: UP036 - this installer also runs before project setup
        parser.error("Python 3.11 or newer is required.")
    # Local Mac mini policy: native compilation shares one machine-wide lock.
    lock = Path.home() / ".agents/tools/mac-heavy-lock.sh"
    if platform.node().split(".")[0] == "Nicolass-Mini" and not os.environ.get(
        "AI_USAGE_BUILD_LOCKED"
    ):
        subprocess.run(
            [str(lock), "env", "AI_USAGE_BUILD_LOCKED=1", sys.executable, __file__, *sys.argv[1:]],
            check=True,
        )
        return
    repo = Path(__file__).resolve().parent.parent
    destination = (
        (
            args.output
            or (
                Path.home() / "Applications/AI Usage.app"
                if args.install
                else repo / "build/AI Usage.app"
            )
        )
        .expanduser()
        .resolve()
    )
    if destination.suffix != ".app":
        parser.error("--output must end in .app")
    destination.parent.mkdir(parents=True, exist_ok=True)
    build = repo / "build"
    build.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ai-usage-", dir=destination.parent) as temporary:
        app = Path(temporary) / "AI Usage.app"
        contents = app / "Contents"
        binaries = contents / "MacOS"
        resources = contents / "Resources"
        binaries.mkdir(parents=True)
        resources.mkdir()
        strict_flags = STRICT_SWIFT_FLAGS if args.strict else ()
        subprocess.run(
            [
                "/usr/bin/xcrun",
                "swiftc",
                "-parse-as-library",
                "-O",
                *strict_flags,
                "-target",
                f"{platform.machine()}-apple-macosx14.0",
                "-module-cache-path",
                str(build / "swift-module-cache"),
                # Every top-level file is app source; install/ holds standalone tools.
                *map(str, sorted((repo / "macos").glob("*.swift"))),
                "-o",
                str(binaries / "AIUsage"),
            ],
            check=True,
        )
        # One copy of the provider marks serves both the Plasma applet and this app.
        shutil.copytree(repo / "plasmoid/contents/icons", resources / "icons")
        shutil.copytree(
            repo / "src/ai_usage",
            resources / "helper/ai_usage",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        # The helper is stdlib-only. An installed app must outlive the build venv.
        python = base_python_path(getattr(sys, "_base_executable", sys.executable))
        config = {
            "python": python,
            "path": os.environ.get("PATH", "/usr/bin:/bin"),
            "environment": {
                key: os.environ[key] for key in FORWARDED_ENV_VARS if key in os.environ
            },
        }
        (resources / "helper.json").write_text(json.dumps(config), encoding="utf-8")
        with (contents / "Info.plist").open("wb") as handle:
            plistlib.dump(
                {
                    "CFBundleExecutable": "AIUsage",
                    "CFBundleIdentifier": MACOS_BUNDLE_ID,
                    "CFBundleName": "AI Usage",
                    "CFBundleDisplayName": "AI Usage",
                    "CFBundlePackageType": "APPL",
                    "CFBundleShortVersionString": __version__,
                    "CFBundleVersion": "1",
                    "LSMinimumSystemVersion": "14.0",
                    "LSUIElement": True,
                    "NSHighResolutionCapable": True,
                },
                handle,
            )
        subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True)
        # Preserve an existing install if compilation or signing fails.
        backup = Path(temporary) / "previous.app"
        if destination.exists():
            # Ask only the running copy at this path to quit before moving its resources.
            support = build / "install-support"
            subprocess.run(
                [
                    "/usr/bin/xcrun",
                    "swiftc",
                    *strict_flags,
                    "-module-cache-path",
                    str(build / "swift-module-cache"),
                    str(repo / "macos/install/InstallSupport.swift"),
                    "-o",
                    str(support),
                ],
                check=True,
            )
            subprocess.run([str(support), str(destination), MACOS_BUNDLE_ID], check=True)
            destination.rename(backup)
        try:
            app.rename(destination)
        except OSError:
            if backup.exists():
                backup.rename(destination)
            raise
    if args.install:
        write_launcher(Path.home() / ".local/bin/ai-usage", destination, config)
        verify_install(destination, config)
        if not args.no_open:
            launch_app(destination)
    print(f"Built {destination}")


if __name__ == "__main__":
    main()
