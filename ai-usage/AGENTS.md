# AI Usage

A KDE Plasma 6 panel widget and macOS menu bar app that show live Claude Code, Codex, Grok,
and Antigravity subscription usage. Shared rules live in the root `AGENTS.md`.

## Layout

- `src/ai_usage/` — the helper. `probes.py` shells out to the CLIs, `parsers.py` normalizes
  their output, `cache.py` applies the TTL, `cli.py` prints the JSON contract.
- `tests/` — pytest suites for the parsers and the cache, with fixtures captured from real
  CLI output in `tests/fixtures/`.
- `plasmoid/` — the Plasma applet package. `contents/ui/main.qml` owns polling and state;
  the representations and the config page live alongside it. `contents/icons/` holds the
  provider marks drawn inside the rings. Codex, Claude, and Grok use marks from Simple
  Icons and SVG Logos. Antigravity uses Google's official one-color mark. Keep their
  `aiusage-mark-` prefix: Kirigami.Icon prefers a theme icon with the same base name.
- `scripts/install.sh` copies the helper into `~/.local/share/ai-usage-widget` with a
  `~/.local/bin/ai-usage` launcher, and installs the applet via
  `kpackagetool6`.

## How Usage Is Read

Every probe is free — no tokens, no model calls:

- **Codex**: `codex app-server`, then the JSON-RPC method `account/rateLimits/read`.
  Background refreshes request just the banked reset count. Manual refreshes fetch details.
  Keep `ordinaryUsageAllowed` independent of percentages and timestamps.
- **Claude**: `claude --print /usage --no-session-persistence --verbose --output-format stream-json`,
  with MCP disabled and stdin closed. Read `usage_report.rate_limits.limits[]`, which the Agent
  SDK types as `SDKUsageReport` and marks experimental. Classify rows on `kind`, never on a
  label. Only when the CLI sends no rows, read the `/usage` text, the documented fallback. When
  neither has windows, `claude auth status` distinguishes a signed-out CLI from a
  changed output format.
- **Grok**: Check `grok usage --help` before running `grok usage --json` without a
  session ID. Some builds only support session totals or lack the plan service. For those
  builds use `grok agent --no-leader stdio` with the ACP extension `_x.ai/billing`, whose
  JSON-RPC `data` holds the cause of an "Internal error".
  Keep auth, transport, and parse errors visible. Never pass a prompt to Grok.
- **Antigravity**: `agy --log-file /dev/null usage --json`, with stdin closed. `agy usage`
  (added in Antigravity CLI 1.5.22) queries quota without starting a conversation and emits
  structured `command.data.groups[].buckets[]` data. Placing `--log-file /dev/null` before
  `usage` suppresses per-poll log files under `~/.gemini/antigravity-cli/log/`. Unused
  buckets carry the Unix epoch zero timestamp (`1970-01-01T00:00:00Z`), which is normalized
  to no reset time. Since 1.5.28 a missing or count-based quota omits `remaining_fraction`,
  which fails the reading with that reason. Groups that only describe the plan carry no
  buckets and are skipped. A signed-out `agy usage` exits immediately with a sign-in error, and the
  probe still watches stderr and kills its process group on an interactive auth prompt or
  timeout.

Going through the vendor CLIs is a deliberate choice. The alternative — calling
`chatgpt.com/backend-api/wham/usage`, `api.anthropic.com/api/oauth/usage`, and
`cli-chat-proxy.grok.com/v1/billing` directly — means storing, reading, and refreshing
OAuth tokens ourselves against undocumented endpoints. Shelling out keeps auth entirely
inside the vendors' own tools. Do not "simplify" this by reading credential files.

## Implementation Standards

- **Parsers fail closed.** `parse_claude_usage` scrapes prose for CLIs without a structured
  report. Unrecognized or changed output must yield no windows, never a guessed
  number. A missing bar is recoverable; a wrong bar is not. The same applies to Codex and
  Grok. A window the provider reported but we cannot parse fails the whole reading; never
  return the remaining windows, because a dropped window reads as "no limit".
- **Absent is not zero.** Grok omits `creditUsagePercent` until a period has usage on it,
  and Grok's own TUI renders that omission as a confident "0%". We report no window and
  let the provider read as unavailable instead. Never substitute a default for a reading
  that did not arrive, and never derive a percentage from elapsed time in the window:
  Grok's pool is compute-weighted, so wall-clock tells you nothing about consumption.
- **Every probe path cleans up after itself.** Disable Claude session persistence.
  Keep the throwaway cwd and guarded cleanup for CLIs that still write transcripts.
- **One provider failing never blocks the other.** Probes run concurrently and each failure
  is captured into a `ProviderUsage` with an `error`, not raised.
- **Distinguish "cached" from "stale".** A cache hit inside the TTL is current data. Only a
  reading that failed to refresh gets the stale marker. Keep that provider due until
  a successful refresh, even when the original reading is still within its TTL.
- Keep `docs/usage.schema.json` and the Swift, Plasma and Python consumers aligned using
  `tests/fixtures/contract_cases.json`. Only add sanitized CLI output to provider fixtures.
- Display quota left. Keep JSON percentages and alert thresholds in units consumed.
  Only current windows with `isWeeklySummary: true` qualify for a compact ring.
  For Antigravity, only the Gemini weekly bucket qualifies. Never substitute a
  third-party group week, a model-specific week, a short window, or a spending cap
  for the weekly summary.
- Read every bucket in the Codex `rateLimitsByLimitId` map, not just the default one.
  Model-specific limits (e.g. GPT-5.3-Codex-Spark) only appear there, and hiding them
  understates how close an account is to being cut off.
- Add a happy-path and an edge-case test for new pure functions. The year-boundary cases in
  `tests/test_parsers.py` are the template for anything that infers missing data.

## Build and verify

- Helper smoke test, from `ai-usage/`: `PYTHONPATH=src python3 -m ai_usage --refresh --plain`.
- Install locally: `./scripts/install.sh`, then `systemctl --user restart plasma-plasmashell.service`.
- `.agents/tools/plasma-visual-harness.sh` renders the applet from a JSON fixture.

## Out of scope

- Credit balances and spend controls. The contract carries percentages only, so Grok's
  `prepaidBalance` and the absolute value of its on-demand cap are dropped; only the
  used/cap ratio survives. Representing balances needs a currency-denominated shape.
- Interactive PTY/TUI scraping. Driving a vendor's TUI through a pty is a legitimate way
  to *verify* a reading by hand — that is how `creditUsagePercent` was confirmed to be a
  0-100 scale — but it must never become how the widget reads one.
