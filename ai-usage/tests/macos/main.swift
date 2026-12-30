import Foundation

func require(_ condition: @autoclosure () -> Bool, _ message: String) {
    if !condition() { fatalError(message) }
}

let now = parseTimestamp("2026-11-02T12:00:00Z")!
let payload = """
{"version":1,"providers":[{"id":"codex","displayName":"Codex","checkedAt":"2026-11-02T11:59:00.123456+00:00","stale":false,"primaryLabel":"Session","primaryUsedPercent":25,"windows":[{"label":"Session","usedPercent":25,"resetsAt":"2026-11-02T13:00:00Z"},{"label":"Weekly","usedPercent":90,"resetsAt":"2026-11-09T12:00:00Z"}],"bankedResets":{"availableCount":1,"credits":[{"title":"Weekly reset","expiresAt":null}]}}]}
"""
require(parseTimestamp("not a timestamp") == nil, "Reject invalid timestamps")
let report = try UsageReport.decode(Data(payload.utf8))
let provider = report.providers[0]
require(provider.primary(at: now)?.usedPercent == 25 && provider.weekly(at: now) == nil,
        "Keep the legacy panel primary without guessing a weekly menu reading")
require(provider.bankedResets?.availableCount == 1, "Keep banked reset details")
require(parseTimestamp(provider.checkedAt) != nil, "Decode Python microsecond timestamps")
require(provider.currentWindows(at: parseTimestamp("2026-11-02T13:00:00Z")!).count == 1,
        "Drop expired windows at the exact reset time")
require(provider.primary(at: parseTimestamp("2026-11-02T13:00:00Z")!)?.usedPercent == 90,
        "Use a current window when the primary period ends")
require(provider.primary(at: parseTimestamp("2026-11-10T12:00:00Z")!) == nil,
        "Never display a previous period's usage")
let duplicate = try UsageReport.decode(Data("""
{"version":1,"providers":[{"id":"codex","displayName":"Codex","checkedAt":"","stale":false,"primaryLabel":"Session","primaryUsedPercent":25,"windows":[{"label":"Session","usedPercent":25},{"label":"Session","usedPercent":90}]}]}
""".utf8)).providers[0]
require(duplicate.primary(at: now)?.usedPercent == 25
        && duplicate.secondaryWindows(at: now).map(\.usedPercent) == [90],
        "Keep a secondary window that shares the primary's label")
let flaggedDuplicate = try UsageReport.decode(Data("""
{"version":1,"providers":[{"id":"codex","displayName":"Codex","checkedAt":"","stale":false,"primaryLabel":"Session","primaryUsedPercent":90,"windows":[{"label":"Session","usedPercent":25,"isPrimary":false},{"label":"Session","usedPercent":90,"isPrimary":true}]}]}
""".utf8)).providers[0]
require(flaggedDuplicate.primary(at: now)?.usedPercent == 90
        && flaggedDuplicate.secondaryWindows(at: now).map(\.usedPercent) == [25],
        "Prefer explicit isPrimary over position when labels repeat")
let expiredPrimary = try UsageReport.decode(Data("""
{"version":1,"providers":[{"id":"antigravity","displayName":"Antigravity","checkedAt":"","stale":false,"primaryLabel":"Session (Gemini)","primaryUsedPercent":5,"windows":[{"label":"Session (Gemini)","usedPercent":5,"windowDurationMins":300,"resetsAt":"2026-11-02T11:00:00Z","isPrimary":false},{"label":"Weekly (Gemini)","usedPercent":10,"windowDurationMins":10080,"resetsAt":"2026-11-09T12:00:00Z","isPrimary":false},{"label":"Session (Claude)","usedPercent":80,"windowDurationMins":300,"resetsAt":"2026-11-02T15:00:00Z","isPrimary":false}]}]}
""".utf8)).providers[0]
require(expiredPrimary.primary(at: now)?.label == "Session (Claude)",
        "Match Python primary_window fallback by shortest duration when primary expires")
require(provider.isStale(at: now, helperFailed: false) == false
        && provider.isStale(at: now, helperFailed: true) == true
        && provider.isStale(at: parseTimestamp("2026-11-10T12:00:00Z")!, helperFailed: true) == false,
        "Report stale only when a current window remains")
require(provider.secondaryWindows(at: now).map(\.label) == ["Weekly"], "Exclude only the primary")
require(UsageLevel(UsageLevel.elevatedThreshold - 0.1) == .normal
        && UsageLevel(UsageLevel.elevatedThreshold) == .elevated
        && UsageLevel(UsageLevel.criticalThreshold) == .critical,
        "Match the Plasma thresholds")
let emptyPayload = """
{"version":1,"providers":[{"id":"grok","displayName":"Grok","checkedAt":"","stale":false,"error":"No usage yet","windows":[]}]}
"""
let empty = try UsageReport.decode(Data(emptyPayload.utf8))
require(empty.providers[0].primary(at: now) == nil && empty.providers[0].weekly(at: now) == nil,
        "Absent never means zero")
let duplicateWithPrimary = try UsageReport.decode(Data("""
{"version":1,"providers":[{"id":"codex","displayName":"Codex","checkedAt":"","stale":false,"primaryLabel":"Session","primaryUsedPercent":90,"windows":[{"label":"Session","usedPercent":25},{"label":"Session","usedPercent":90}]}]}
""".utf8)).providers[0]
require(duplicateWithPrimary.primary(at: now)?.usedPercent == 90
        && duplicateWithPrimary.secondaryWindows(at: now).map(\.usedPercent) == [25],
        "Disambiguate duplicate primary labels using primaryUsedPercent")
for bad in [
    payload.replacingOccurrences(of: "\"version\":1", with: "\"version\":2"),
    payload.replacingOccurrences(of: "\"usedPercent\":25", with: "\"usedPercent\":101"),
    payload.replacingOccurrences(of: "\"usedPercent\":25", with: "\"usedPercent\":-1"),
    payload.replacingOccurrences(of: "\"usedPercent\":25", with: "\"usedPercent\":null"),
    payload.replacingOccurrences(of: "\"id\":\"codex\"", with: "\"id\":\"\""),
    payload.replacingOccurrences(of: "\"availableCount\":1", with: "\"availableCount\":-1"),
    payload.replacingOccurrences(of: "\"primaryUsedPercent\":25", with: "\"primaryUsedPercent\":42"),
    payload.replacingOccurrences(of: "\"primaryUsedPercent\":25,", with: ""),
    emptyPayload.replacingOccurrences(of: "\"windows\":[]", with: "\"primaryLabel\":\"Session\",\"windows\":[]"),
    emptyPayload.replacingOccurrences(of: "\"windows\":[]", with: "\"primaryUsedPercent\":10,\"windows\":[]")
] {
    do {
        _ = try UsageReport.decode(Data(bad.utf8))
        fatalError("Accepted an invalid contract: \(bad)")
    } catch {}
}
let casesURL = URL(fileURLWithPath: CommandLine.arguments[1])
let cases = try JSONSerialization.jsonObject(with: Data(contentsOf: casesURL)) as! [[String: Any]]
require(!cases.isEmpty, "Shared contract cases are missing")
for sample in cases {
    let input = try JSONSerialization.data(withJSONObject: sample["report"]!)
    let accepted = (try? UsageReport.decode(input)) != nil
    require(accepted == sample["valid"] as! Bool, "Shared contract case failed: \(sample["name"]!)")
}
print("macOS contract tests passed, including \(cases.count) shared cases")

// Exercise the actual Process bridge, including a valid unavailable report (exit 1)
// and isolation from caller shell/agent overrides (e.g. AGY_CLI_FORCE_FILE_TOKEN_STORAGE).
setenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "1", 1)
setenv("GEMINI_HOME", "/tmp/agent-harness-gemini", 1)
setenv("ANTHROPIC_API_KEY", "leaked-from-caller", 1)
setenv("LC_CTYPE", "UTF-8", 1)
let scratch = URL(fileURLWithPath: CommandLine.arguments[0]).deletingLastPathComponent()
    .appendingPathComponent("helper-test-" + UUID().uuidString)
try FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: scratch) }
let helper = scratch.appendingPathComponent("fake-python")
let script = "#!/bin/sh\n[ \"$PYTHONSAFEPATH\" = 1 ] || exit 12\n[ \"$PYTHONDONTWRITEBYTECODE\" = 1 ] || exit 9\n[ \"$CODEX_HOME\" = /custom/codex ] || exit 10\n[ -z \"$ANTHROPIC_API_KEY\" ] || exit 11\n[ -z \"$AGY_CLI_FORCE_FILE_TOKEN_STORAGE\" ] || exit 13\n[ -z \"$GEMINI_HOME\" ] || exit 14\n[ -n \"$HOME\" ] || exit 15\n[ \"$LC_CTYPE\" = UTF-8 ] || exit 16\n[ \"$PATH\" = /usr/bin:/bin ] || exit 7\n[ \"$1\" = -m ] || exit 8\nprintf '%s' '" + emptyPayload + "'\nexit 1\n"
try script.write(to: helper, atomically: true, encoding: .utf8)
try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: helper.path)
let config = HelperConfiguration(python: helper.path, path: "/usr/bin:/bin",
                                 environment: ["CODEX_HOME": "/custom/codex", "ANTHROPIC_API_KEY": "not-an-api-key"])
try JSONEncoder().encode(config).write(to: scratch.appendingPathComponent("helper.json"))
let unavailable = try readUsage(resources: scratch, providers: ["grok"], refresh: true)
require(unavailable.providers[0].windows.isEmpty, "Accept unavailable reports with exit 1")
try "#!/bin/sh\nexit 2\n".write(to: helper, atomically: true, encoding: .utf8)
do {
    _ = try readUsage(resources: scratch, providers: ["grok"], refresh: false)
    fatalError("Accepted a broken helper")
} catch {}
print("macOS helper integration tests passed")

try FileManager.default.removeItem(at: helper)
do {
    _ = try readUsage(resources: scratch, providers: ["grok"], refresh: false)
    fatalError("Accepted a missing Python executable")
} catch {
    require(error.localizedDescription.contains("Rerun scripts/install.sh"), "Explain missing Python recovery")
}
