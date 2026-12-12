import Foundation
import UserNotifications

/// Summarize a poll in one notification. A temporary outage must not forget an earlier alert,
/// and a missing reset cannot safely start a new alert cycle.
struct UsageAlerts {
    private(set) var lines: [String] = []
    private(set) var history: [String: Date]

    init(report: UsageReport, now: Date, sent: [String: Date]) {
        history = sent.filter { $0.value > now }
        for provider in report.providers where !provider.stale && provider.error == nil {
            for window in provider.windows {
                guard let reset = window.resetsAt.flatMap(parseTimestamp), reset > now,
                      UsageLevel(window.usedPercent) == .critical || window.aheadOfPace == true
                else { continue }
                // Keep the persisted session key across the Antigravity 5h rename.
                let label = provider.id == "antigravity" && (window.label == "5h" || window.label.hasPrefix("5h ("))
                    ? "Session" + window.label.dropFirst(2) : window.label
                let key = "\(provider.id)/\(label)/\(reset.timeIntervalSince1970)"
                guard history[key] == nil else { continue }
                history[key] = reset
                let pace = window.aheadOfPace == true ? ", ahead of pace" : ""
                lines.append("\(provider.displayName) · \(window.label) · \(window.leftText)\(pace)")
            }
        }
    }

    func deliver() async throws {
        let notification = UNMutableNotificationContent()
        notification.title = "AI usage warning"
        notification.body = lines.joined(separator: "\n")
        let request = UNNotificationRequest(identifier: UUID().uuidString, content: notification, trigger: nil)
        try await UNUserNotificationCenter.current().add(request)
    }
}
