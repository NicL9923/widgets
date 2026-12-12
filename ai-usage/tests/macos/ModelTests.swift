import Foundation

/// Reader calls run on a background queue; record them behind a lock.
final class Recorder<Value>: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [Value] = []

    /// Appends and returns the new count.
    func append(_ value: Value) -> Int {
        lock.lock(); defer { lock.unlock() }
        values.append(value)
        return values.count
    }

    var all: [Value] { lock.lock(); defer { lock.unlock() }; return values }
}

@main
struct ModelTests {
    static func testAlerts() throws {
        let now = parseTimestamp("2026-11-02T12:00:00Z")!
        let payload = """
        {"version":1,"providers":[{"id":"codex","displayName":"Codex","checkedAt":"2026-11-02T11:59:00Z",
        "ordinaryUsageAllowed":false,"stale":false,"primaryLabel":"Session","primaryUsedPercent":42,
        "windows":[{"label":"Session","usedPercent":42,"aheadOfPace":true,"resetsAt":"2026-11-02T13:00:00Z"},
        {"label":"Weekly","usedPercent":85,"rateLimitReachedType":"workspace_member_usage_limit_reached",
        "resetsAt":"2026-11-09T12:00:00Z"}]}]}
        """
        func batch(_ input: String, history: [String: Date] = [:]) throws -> UsageAlerts {
            UsageAlerts(report: try UsageReport.decode(Data(input.utf8)), now: now, sent: history)
        }
        let provider = try UsageReport.decode(Data(payload.utf8)).providers[0]
        precondition(provider.ordinaryUsageAllowed == false && provider.primary(at: now)?.warning == "Ahead of pace")
        precondition(provider.secondaryWindows(at: now).first?.warning == "Member usage limit reached")
        precondition(provider.includedUsageBlocked(at: now))
        precondition(!provider.includedUsageBlocked(at: parseTimestamp("2026-11-09T12:00:00Z")!),
                     "Do not carry a previous period's restriction past its reset")
        let first = try batch(payload)
        precondition(first.lines.count == 2 && first.lines[0].contains("Session · 58% left, ahead of pace")
                     && first.lines[1].contains("Weekly · 15% left"), "Group primary and secondary warnings")
        let repeatPoll = try batch(payload.replacingOccurrences(of: "13:00:00Z", with: "08:00:00-05:00"),
                                   history: first.history)
        precondition(repeatPoll.lines.isEmpty, "A time zone change is not a new period")
        let next = try batch(payload.replacingOccurrences(of: "13:00:00Z", with: "18:00:00Z"),
                             history: first.history)
        precondition(next.lines.count == 1 && next.lines[0].contains("Session"),
                     "Rearm only the window with a new reset")
        let oldGroup = payload.replacingOccurrences(of: "codex", with: "antigravity")
            .replacingOccurrences(of: "Session", with: "Session (Gemini)")
        let savedGroup = try batch(oldGroup)
        let newGroup = oldGroup.replacingOccurrences(of: "Session", with: "5h")
        let upgraded = try batch(newGroup, history: savedGroup.history)
        let otherGroup = try batch(newGroup.replacingOccurrences(of: "Gemini", with: "Claude and GPT"),
                                   history: savedGroup.history)
        precondition(upgraded.lines.isEmpty && otherGroup.lines.count == 1,
                     "Renaming a 5h session preserves alerts only for the same group")
        for suppressed in [
            payload.replacingOccurrences(of: "\"stale\":false", with: "\"stale\":true"),
            payload.replacingOccurrences(of: "\"stale\":false", with: "\"stale\":false,\"error\":\"offline\""),
            payload.replacingOccurrences(of: "2026-11-02T13:00:00Z", with: "2026-11-02T12:00:00Z")
                .replacingOccurrences(of: "2026-11-09T12:00:00Z", with: "invalid"),
            payload.replacingOccurrences(of: "\"resetsAt\"", with: "\"omitted\""),
            payload.replacingOccurrences(of: "\"aheadOfPace\":true", with: "\"aheadOfPace\":false")
                .replacingOccurrences(of: "85", with: "84.99")
        ] {
            let quiet = try batch(suppressed)
            precondition(quiet.lines.isEmpty && quiet.history.isEmpty,
                         "Ineligible readings should neither send nor suppress later alerts")
        }
    }

    @MainActor static func testWeeklyMenu(_ model: UsageModel) throws {
        let now = parseTimestamp("2026-11-02T12:00:00Z")!
        model.report = try UsageReport.decode(Data("""
        {"version":1,"providers":[
          {"id":"codex","displayName":"Codex","checkedAt":"","stale":false,
           "primaryLabel":"Weekly","primaryUsedPercent":100,"windows":[
            {"label":"Weekly","usedPercent":100,"isWeeklySummary":true}]},
          {"id":"claude","displayName":"Claude Code","checkedAt":"","stale":false,
           "primaryLabel":"Session","primaryUsedPercent":90,"windows":[
            {"label":"Session","usedPercent":90,"isPrimary":true},
            {"label":"Weekly","usedPercent":0,"isWeeklySummary":true},
            {"label":"Weekly (Fable)","usedPercent":98,"windowDurationMins":10080,"isWeeklySummary":false}]},
          {"id":"grok","displayName":"Grok","checkedAt":"","stale":false,
           "primaryLabel":"Weekly","primaryUsedPercent":30,"windows":[
            {"label":"Weekly","usedPercent":30,"windowDurationMins":10080}]},
          {"id":"antigravity","displayName":"Antigravity","checkedAt":"","stale":true,
           "primaryLabel":"5h","primaryUsedPercent":99,"windows":[
            {"label":"5h","usedPercent":99,"windowDurationMins":300},
            {"label":"Weekly (A)","usedPercent":100,"isWeeklySummary":true,"resetsAt":"2026-11-02T12:00:00Z"},
            {"label":"Weekly (B)","usedPercent":10,"isWeeklySummary":true,"resetsAt":"2026-11-02T14:00:00Z"},
            {"label":"Weekly (C)","usedPercent":77.5,"isWeeklySummary":true,"resetsAt":"2026-11-02T13:00:00Z"}]}
        ]}
        """.utf8))
        let entries = model.menuEntries(at: now)
        precondition(entries.map(\.percentText) == ["0%", "100%", "–", "23%"],
                     "Use the least remaining active weekly summary, never infer one from a label or duration")
        precondition(entries[1].spokenSummary.contains("100 percent left") && !entries[1].spokenSummary.contains("limit"),
                     "A secondary warning must not change the weekly VoiceOver summary")
        precondition(entries[3].spokenSummary.contains("23 percent left") && entries[3].spokenSummary.contains("last reading"))
        let claude = model.report!.providers[1]
        precondition(claude.primary(at: now)?.label == "Weekly"
                     && claude.secondaryWindows(at: now).map(\.label) == ["Session", "Weekly (Fable)"])
        let ag = model.report!.providers[3]
        precondition(ag.secondaryWindows(at: now).map(\.label) == ["5h", "Weekly (B)"])
        let reset = parseTimestamp("2026-11-02T14:00:00Z")!
        precondition(model.menuEntries(at: reset)[3].percentText == "–" && ag.primary(at: reset)?.label == "5h",
                     "When all weekly limits expire the panel keeps the 5h window and the menu shows a dash")
    }

    @MainActor static func main() throws {
        try testAlerts()
        let name = "ai-usage-model-test-" + UUID().uuidString
        let defaults = UserDefaults(suiteName: name)!
        defer { defaults.removePersistentDomain(forName: name) }
        let gate = DispatchSemaphore(value: 0)
        let calls = Recorder<([String], Bool)>()
        let report = try UsageReport.decode(Data("{\"version\":1,\"providers\":[]}".utf8))
        let model = UsageModel(startPolling: false, defaults: defaults) { _, ids, force in
            if calls.append((ids, force)) == 1 { _ = gate.wait(timeout: .now() + 3) }
            return report
        }
        try testWeeklyMenu(model)
        let supported = UsageProvider.allIDs
        precondition(!model.alertsEnabled, "Notifications require explicit opt-in")
        precondition(model.menuEntries(at: Date()).map(\.id) == supported,
                     "Show every supported provider by default")
        model.refresh()
        model.refresh(force: true)
        model.refresh(force: true)
        model.setMenuBarVisibility(false, for: "claude")
        gate.signal()
        let deadline = Date().addingTimeInterval(5)
        while model.busy && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(!model.busy, "Refreshes did not complete")
        let captured = calls.all
        precondition(captured.count == 2, "Coalesce repeated forced refreshes into one follow-up")
        precondition(!captured[0].1 && captured[1].1, "Retain the forced refresh while busy")
        precondition(captured.allSatisfy { $0.0 == supported },
                     "Keep polling hidden providers alongside visible ones")
        let entries = model.menuEntries(at: Date())
        precondition(entries.map(\.id) == ["codex", "grok", "antigravity"]
                     && entries.allSatisfy { $0.percentText == "–" },
                     "Keep unavailable providers in place without a number")
        precondition(model.accessibilitySummary(at: Date()).contains("Codex unavailable"))
        for provider in UsageProvider.all {
            precondition(ProviderMark.image(provider.id) != nil, "Bundle a mark for \(provider.id)")
        }
        model.setMenuBarVisibility(false, for: "codex")
        model.setMenuBarVisibility(false, for: "grok")
        model.setMenuBarVisibility(false, for: "antigravity")
        precondition(!model.busy && model.menuEntries(at: Date()).isEmpty,
                     "Hiding all providers neither starts a probe nor leaves a menu bar slot")
        model.setMenuBarVisibility(true, for: "antigravity")
        model.setMenuBarVisibility(true, for: "antigravity")
        let reopened = UsageModel(startPolling: false, defaults: defaults)
        let single = reopened.menuEntries(at: Date())
        precondition(single.map(\.id) == ["antigravity"] && single[0].percentText == "–",
                     "Restore the visibility choice and show Antigravity without an invented usage reading")
        precondition(reopened.accessibilitySummary(at: Date()).contains("Antigravity unavailable"))
        model.refresh()
        let end = Date().addingTimeInterval(5)
        while model.busy && Date() < end {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(!model.busy && calls.all.count == 3 && calls.all.last?.0 == supported,
                     "A single-provider menu bar still refreshes all providers")
        model.setMenuBarVisibility(false, for: "antigravity")
        precondition(UsageModel(startPolling: false, defaults: defaults).menuEntries(at: Date()).isEmpty,
                     "An empty saved selection retains the app's fallback menu bar button")
        let reading = try UsageReport.decode(Data("""
        {"version":1,"providers":[{"id":"codex","displayName":"Codex","checkedAt":"","stale":false,"primaryLabel":"Weekly","primaryUsedPercent":25,"windows":[{"label":"Weekly","usedPercent":25,"isWeeklySummary":true}]}]}
        """.utf8))
        let retryGate = DispatchSemaphore(value: 0)
        let attempts = Recorder<Void>()
        let retryModel = UsageModel(startPolling: false, defaults: defaults) { _, _, _ in
            if attempts.append(()) == 1 { throw ReportError.helper("Failed to refresh") }
            _ = retryGate.wait(timeout: .now() + 3)
            return reading
        }
        retryModel.setMenuBarVisibility(true, for: "codex")
        retryModel.report = reading
        retryModel.refresh()
        let failedDeadline = Date().addingTimeInterval(5)
        while retryModel.busy && Date() < failedDeadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(retryModel.helperError != nil && retryModel.menuEntries(at: Date())[0].stale)
        retryModel.refresh()
        precondition(retryModel.busy && retryModel.menuEntries(at: Date())[0].stale,
                     "Keep the stale marker while retrying a failed refresh")
        retryGate.signal()
        let retryDeadline = Date().addingTimeInterval(5)
        while retryModel.busy && Date() < retryDeadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        precondition(!retryModel.busy && retryModel.helperError == nil)
        let fresh = retryModel.menuEntries(at: Date())[0]
        precondition(!fresh.stale && fresh.percentText == "75%", "Clear stale only after success")
        print("macOS refresh scheduling tests passed")
    }
}
