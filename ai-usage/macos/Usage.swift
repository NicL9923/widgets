import Foundation

struct UsageWindow: Decodable, Equatable {
    let label: String
    let usedPercent: Double
    let windowDurationMins: Int?
    let resetsAt: String?
    let isPrimary: Bool?
    let isWeeklySummary: Bool?
    let rateLimitReachedType: String?
    let aheadOfPace: Bool?

    var remainingPercent: Double { 100 - usedPercent }
    var percentText: String { "\(Int(remainingPercent.rounded()))%" }
    var leftText: String { "\(percentText) left" }

    var warning: String? {
        switch rateLimitReachedType {
        case "workspace_owner_credits_depleted": return "Workspace credits depleted"
        case "workspace_member_credits_depleted": return "Member credits depleted"
        case "workspace_owner_usage_limit_reached": return "Workspace usage limit reached"
        case "workspace_member_usage_limit_reached": return "Member usage limit reached"
        case "rate_limit_reached": return "Usage limit reached"
        default: return aheadOfPace == true ? "Ahead of pace" : nil
        }
    }

    func isCurrent(at date: Date) -> Bool {
        guard let resetsAt, let reset = parseTimestamp(resetsAt) else { return true }
        return reset > date
    }
}

/// Matches the Plasma widget: elevated from 70%, critical from 85%.
enum UsageLevel: Equatable {
    static let elevatedThreshold = 70.0
    static let criticalThreshold = 85.0

    case normal, elevated, critical

    init(_ usedPercent: Double) {
        self = usedPercent >= Self.criticalThreshold ? .critical
            : usedPercent >= Self.elevatedThreshold ? .elevated : .normal
    }
}

struct BankedResets: Decodable {
    struct Credit: Decodable {
        let title: String
        let expiresAt: String?
    }
    let availableCount: Int
    let credits: [Credit]
}

struct ProviderUsage: Decodable, Identifiable {
    let id: String
    let displayName: String
    let checkedAt: String
    let stale: Bool
    let error: String?
    let primaryLabel: String?
    let primaryUsedPercent: Double?
    let windows: [UsageWindow]
    let bankedResets: BankedResets?
    let ordinaryUsageAllowed: Bool?

    func currentWindows(at date: Date) -> [UsageWindow] {
        windows.filter { $0.isCurrent(at: date) }
    }

    /// Only the helper knows which weekly windows represent the provider as a whole.
    private func weeklyIndex(in current: [UsageWindow]) -> Int? {
        current.indices.filter { current[$0].isWeeklySummary == true }
            .max { current[$0].usedPercent < current[$1].usedPercent }
    }

    func weekly(at date: Date) -> UsageWindow? {
        let current = currentWindows(at: date)
        return weeklyIndex(in: current).map { current[$0] }
    }

    func primary(at date: Date) -> UsageWindow? {
        let current = currentWindows(at: date)
        return primaryIndex(in: current).map { current[$0] }
    }

    /// Current windows other than the primary. Labels are not unique (Codex can report two
    /// "Session" windows), so exclude the primary by position, never by label.
    func secondaryWindows(at date: Date) -> [UsageWindow] {
        var current = currentWindows(at: date)
        if let index = primaryIndex(in: current) { current.remove(at: index) }
        return current
    }

    /// The panel leads with the same week as the menu bar when available.
    /// Fall back to the helper's primary flag, label and percentage, then the
    /// shortest positive duration with ties broken by consumption.
    private func primaryIndex(in current: [UsageWindow]) -> Int? {
        guard !current.isEmpty else { return nil }
        if let weekly = weeklyIndex(in: current) { return weekly }
        if let flagged = current.firstIndex(where: { $0.isPrimary == true }) {
            return flagged
        }
        if let primaryLabel {
            if let primaryUsedPercent,
               let exact = current.firstIndex(where: {
                   $0.label == primaryLabel && $0.usedPercent == primaryUsedPercent
               }) {
                return exact
            }
            if let byLabel = current.firstIndex(where: { $0.label == primaryLabel }) {
                return byLabel
            }
        }
        let timed = current.enumerated().compactMap { index, window -> (Int, Int, Double)? in
            guard let mins = window.windowDurationMins, mins > 0 else { return nil }
            return (index, mins, window.usedPercent)
        }
        if let shortest = timed.min(by: { lhs, rhs in
            lhs.1 != rhs.1 ? lhs.1 < rhs.1 : lhs.2 > rhs.2
        }) {
            return shortest.0
        }
        return current.enumerated().max(by: { $0.element.usedPercent < $1.element.usedPercent })?.offset
    }

    /// Whether a visible reading is stale due to a provider error or a failed helper refresh.
    func isStale(at date: Date, helperFailed: Bool) -> Bool {
        primary(at: date) != nil && (stale || error != nil || helperFailed)
    }

    func includedUsageBlocked(at date: Date) -> Bool {
        ordinaryUsageAllowed == false && !stale && error == nil && primary(at: date) != nil
    }
}

struct UsageReport: Decodable {
    static let contractVersion = 1

    let version: Int
    let providers: [ProviderUsage]

    static func decode(_ data: Data) throws -> UsageReport {
        let report = try JSONDecoder().decode(UsageReport.self, from: data)
        guard report.version == Self.contractVersion,
              Set(report.providers.map(\.id)).count == report.providers.count,
              report.providers.allSatisfy({ provider in
                  guard !provider.id.isEmpty,
                        provider.bankedResets.map({ $0.availableCount >= 0 }) ?? true,
                        provider.windows.allSatisfy({
                            $0.usedPercent.isFinite && (0...100).contains($0.usedPercent)
                                && ($0.windowDurationMins ?? 0) >= 0
                                && ($0.isWeeklySummary != true || $0.windowDurationMins == nil
                                    || $0.windowDurationMins == 10080)
                        }) else { return false }
                  if provider.windows.isEmpty {
                      return provider.primaryLabel == nil && provider.primaryUsedPercent == nil
                  }
                  return provider.windows.contains {
                      $0.label == provider.primaryLabel && $0.usedPercent == provider.primaryUsedPercent
                  }
              }) else { throw ReportError.invalidContract }
        return report
    }
}

enum ReportError: LocalizedError {
    case invalidContract
    case helper(String)

    var errorDescription: String? {
        switch self {
        case .invalidContract: return "The helper returned an unsupported usage report."
        case .helper(let message): return message
        }
    }
}

func parseTimestamp(_ value: String) -> Date? {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let date = formatter.date(from: value) { return date }
    formatter.formatOptions = [.withInternetDateTime]
    return formatter.date(from: value)
}

struct HelperConfiguration: Codable {
    static let baseEnvironmentKeys = [
        "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TZ",
        "SSH_AUTH_SOCK", "__CF_USER_TEXT_ENCODING",
    ]
    static let forwardedEnvironmentKeys = [
        "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    ]

    let python: String
    let path: String
    var environment: [String: String]? = nil
}

/// Runs off the UI thread. Exit 1 is a valid report with no available providers.
func readUsage(resources: URL, providers: [String], refresh: Bool) throws -> UsageReport {
    let config = try JSONDecoder().decode(
        HelperConfiguration.self,
        from: Data(contentsOf: resources.appendingPathComponent("helper.json"))
    )
    guard FileManager.default.isExecutableFile(atPath: config.python) else {
        throw ReportError.helper("Python at \(config.python) is missing. Rerun scripts/install.sh.")
    }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: config.python)
    process.arguments = ["-m", "ai_usage", "--timeout", "20"]
        + providers.flatMap { ["--provider", $0] }
        + (refresh ? ["--refresh"] : [])
    var environment: [String: String] = [:]
    for (key, value) in ProcessInfo.processInfo.environment
    where HelperConfiguration.baseEnvironmentKeys.contains(key) || key.hasPrefix("LC_") {
        environment[key] = value
    }
    // Only saved configuration paths, never a captured shell environment or API keys.
    for key in HelperConfiguration.forwardedEnvironmentKeys {
        if let value = config.environment?[key] { environment[key] = value }
    }
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PATH"] = config.path
    environment["PYTHONPATH"] = resources.appendingPathComponent("helper").path
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONSAFEPATH"] = "1"
    process.environment = environment
    // Finder/login launches have a different cwd and a minimal PATH.
    process.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
    process.standardInput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice
    let output = Pipe()
    process.standardOutput = output
    try process.run()
    let watchdog = DispatchWorkItem { if process.isRunning { process.terminate() } }
    DispatchQueue.global().asyncAfter(deadline: .now() + 60, execute: watchdog)
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    watchdog.cancel()
    guard process.terminationReason == .exit, (0...1).contains(process.terminationStatus) else {
        throw ReportError.helper("The usage helper stopped. Check the CLI sign-ins and reinstall if Python moved.")
    }
    return try UsageReport.decode(data)
}
