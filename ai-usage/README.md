<div align="center">

# AI Usage

Claude Code, Codex, Grok, and Antigravity subscription usage in your KDE Plasma panel or macOS menu bar.

[![CI](https://github.com/NicL9923/widgets/actions/workflows/ci.yml/badge.svg)](https://github.com/NicL9923/widgets/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](../LICENSE)
[![Plasma 6](https://img.shields.io/badge/Plasma-6-1d99f3.svg)](https://kde.org/plasma-desktop/)

![A card per provider with weekly quota left, reset time, and other limits in the Plasma popup](docs/ai-usage.png)

</div>

Each ring shows **weekly quota left**. A full ring means you have the whole week's
allowance available. The warning color appears at 30% left and the critical color at
15% left. A dash means the provider has no current weekly reading.

Claude, Codex, and Grok use the account-wide week. Antigravity shows the Gemini
weekly quota. Open the widget to see every window and reset time,
including Antigravity's 5-hour and weekly limits by group and Claude's Fable limit
when available. The popup also shows banked Codex resets. For Claude, use
[Check resets on claude.ai](https://claude.ai/settings/usage). Claude Code's usage
command doesn't report the banked count.

The widget uses the provider CLIs you already have signed in. It does not read or store
OAuth tokens, make model calls, or add anything to your bill.

| Provider | Usage source |
| --- | --- |
| Codex | `codex app-server` |
| Claude Code | `claude --print /usage --no-session-persistence --verbose --output-format stream-json` |
| Grok | `grok usage --json`, with isolated `grok agent` fallback for unsupported builds |
| Antigravity | `agy usage --json` |

## Requirements

- KDE Plasma 6, or macOS 14 Sonoma or newer
- On macOS, Xcode Command Line Tools to build the app: `xcode-select --install`
- Python 3.11 or newer
- At least one supported CLI, signed in to a subscription plan:
  [Codex](https://github.com/openai/codex),
  [Claude Code](https://claude.com/claude-code),
  [Grok](https://docs.x.ai/build/cli), or
  [Antigravity](https://antigravity.google)

API-key and usage-based accounts do not expose subscription windows and will appear
unavailable.

## Install on macOS

Install Python 3.11 or newer and sign in to at least one supported CLI first.
Run the installer from the terminal where those CLIs work:

```bash
git clone https://github.com/NicL9923/widgets.git
cd widgets/ai-usage
./scripts/install.sh
```

The installer builds a native app for your Mac, installs it to `~/Applications/AI Usage.app`,
and opens it. There is no Dock icon. The menu bar shows each provider's logo inside its weekly
ring, followed by the percentage left. A faded ring means the reading is stale.
Click the menu bar item to check other limits, reset times, and errors.
Expired windows disappear even when a refresh fails.

Use **Show weekly in menu bar** on each provider card. Hidden providers keep refreshing and
remain in the popup. Antigravity uses the [official icon](https://antigravity.google/press).
The refresh button bypasses the five-minute helper cache. **Launch at login** is in the
gear menu and uses macOS login items. The app checks once per minute and after wake.

The app contains its own copy of the helper. It retains the Python executable and
terminal PATH from installation so Finder and login launches can find your CLIs.
The installer uses the base Python installation, so deleting a build venv does not
break the app. Python and the CLI installations must stay available. It also saves
`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, and XDG configuration paths when set. It never saves
API keys or the rest of your shell environment. If you move Python, change CLI
locations, or update the code, rerun the installer. It quits the copy being replaced,
checks the bundled helper, and reopens the app. Build it
on each Mac; the locally signed app is not a standalone distribution with bundled Python.

For a build without installing or launching:

```bash
python3 scripts/build-macos.py
open "build/AI Usage.app"
```

The native UI uses Apple's [MenuBarExtra](https://developer.apple.com/documentation/swiftui/menubarextra)
and [SMAppService](https://developer.apple.com/documentation/servicemanagement/smappservice).

## Install on KDE Plasma

```bash
git clone https://github.com/NicL9923/widgets.git
cd widgets/ai-usage
./scripts/install.sh
```

Then right-click the panel, choose **Add widgets**, and add **AI Usage**. If it is missing
from the list, restart Plasma:

```bash
systemctl --user restart plasma-plasmashell.service
```

Update an existing installation with:

```bash
git pull
./scripts/install.sh --restart-plasma
```

## Configure

**Ahead of pace** means the percentage of quota left is at least 15 points below
the percentage of time left. For example, having 35% left halfway through a week
triggers the warning. It uses the actual reading and a known reset and duration.
It does not predict when you will run out.

To receive desktop notifications, enable **Notify about high or fast usage** in
Plasma settings or the Mac gear menu. Alerts are off by default. Each window can
trigger one alert per reset, at 15% left or less or when ahead of pace. Stale readings and
windows without a known upcoming reset never trigger alerts.

Codex can report that included usage is unavailable independently of the percentage.
Automatic checks request the banked reset count. Use **Refresh now** for reset details.

Right-click the widget and choose **Configure AI Usage** to select providers, change the
refresh interval, or show provider names. Middle-click the widget to refresh immediately.

Each card in the popup leads with the weekly limit the panel shows, then lists the provider's
other limits. Without a weekly limit, it leads with the provider's primary limit.

In the popup header, use the eye button to hide or restore each provider's panel entry.
Hidden entries remain in the popup and keep refreshing. Antigravity uses the
[official Antigravity icon](https://antigravity.google/press).

The helper caches readings under `$XDG_CACHE_HOME/ai-usage-widget/`. One provider failing
does not block the others, and a failed refresh keeps the last good value visible and marked stale, with its age and the
refresh error. Providers shown in the panel without readings keep their place and show
an unavailable marker.

The popup shows relative reset times, with exact local timestamps on hover. Once a
window's reset time passes, the next poll probes again. If that refresh fails, the old
percentage is dropped rather than shown for a period that has already ended.
Refreshes show a busy indicator and repeated requests share the active refresh. You can
also focus the panel widget with the keyboard and open it with Enter or Space.

## Use the helper by itself

The installer also adds `ai-usage` to `~/.local/bin`:

```bash
ai-usage                    # JSON for scripts and status bars
ai-usage --plain            # percentages left
ai-usage --refresh          # bypass the cache
ai-usage --provider codex   # query one provider
ai-usage --ttl 600          # accept cache entries up to 10 minutes old
```

The helper has no runtime dependencies outside the Python standard library. Run it from a
clone without installing it with `PYTHONPATH=src python3 -m ai_usage`.

## Troubleshooting

Run a provider probe directly to see its error:

```bash
ai-usage --provider claude --refresh --plain
```

- **Helper error.** Open the popup to see the error. Check that `~/.local/bin/ai-usage`
  exists and that the configured helper path is correct.
- **Unavailable provider.** Confirm that its CLI can show subscription usage and is signed
  in. If the widget says you are signed out, run `claude auth login` for Claude Code,
  `grok login` for Grok, or `agy login` for Antigravity. Older Antigravity builds use `agy`. Grok can also omit
  its percentage until the current period has some usage.
- **Frozen numbers.** Middle-click the widget or use `ai-usage --refresh`.
- **Blank widget after an update.** Check QML errors with
  `journalctl --user --since "-5 min" | grep -i qml`.

## Uninstall

On macOS, turn off **Launch at login**, quit AI Usage, and delete
`~/Applications/AI Usage.app` and `~/.local/bin/ai-usage`.

On KDE Plasma:

```bash
kpackagetool6 -t Plasma/Applet -r com.nicl9923.aiusage
rm -f ~/.local/bin/ai-usage
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/ai-usage-widget"
rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/ai-usage-widget"
```

## Development

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e './ai-usage[dev]'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
(cd ai-usage && ../.venv/bin/python -m pytest)
node --test ai-usage/tests/test_ui.cjs
```

The [report schema](docs/usage.schema.json) and [shared cases](tests/fixtures/contract_cases.json)
describe version 1. JSON keeps `usedPercent` and `primaryUsedPercent` for compatibility.
The helper sets `isWeeklySummary` on eligible windows. Both interfaces choose the
current eligible window with the least quota left. Python, Node.js and Swift check
the same valid and malformed reports.

After CLI upgrades, run the opt-in checks from `ai-usage/` on a signed-in machine.
They bypass the cache, check the actual helper report and print CLI versions and
window counts. A selected provider without a usable reading fails the check.

```bash
AI_USAGE_LIVE=1 ../.venv/bin/python -m pytest -s tests/test_contract.py
AI_USAGE_LIVE=claude,grok ../.venv/bin/python -m pytest -s tests/test_contract.py
```

Keep the regular suite offline. When adding fixtures, remove account identifiers,
session IDs, paths, credentials and unrelated activity before committing.

On macOS, build the app and run its contract and helper integration tests from `ai-usage/`:

```bash
python3 scripts/build-macos.py
./scripts/test-macos.sh
# Optional light/dark panel renders in a logged-in GUI session:
./scripts/test-macos.sh --render
```

On Nicolas's Mac mini, native builds and tests use the shared heavy-work lock.
Build output and Swift module caches stay under the checkout's ignored `build/`.

Issues and pull requests are welcome. Provider output is not a stable API, so parser fixes
are especially useful.

Provider marks come from [Simple Icons](https://simpleicons.org/) and
[SVG Logos](https://github.com/gilbarbara/logos), both CC0-1.0. Provider names and marks
belong to their respective owners. This project is not affiliated with them.

Released under the [MIT license](../LICENSE).
