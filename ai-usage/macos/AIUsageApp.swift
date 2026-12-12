import AppKit
import ServiceManagement
import SwiftUI
import UserNotifications

struct UsageProvider: Identifiable {
    let id: String
    let name: String
    let resetsURL: URL?
    let resetsLabel: String?
    let resetsHelp: String?

    init(id: String, name: String, resetsURL: URL? = nil,
         resetsLabel: String? = nil, resetsHelp: String? = nil) {
        self.id = id
        self.name = name
        self.resetsURL = resetsURL
        self.resetsLabel = resetsLabel
        self.resetsHelp = resetsHelp
    }

    static let all = [
        UsageProvider(id: "codex", name: "Codex"),
        UsageProvider(
            id: "claude",
            name: "Claude Code",
            // Claude Code does not report banked resets; reading Claude's private endpoint
            // would mean handling its login token (see AGENTS.md).
            resetsURL: URL(string: "https://claude.ai/settings/usage"),
            resetsLabel: "Check resets on claude.ai",
            resetsHelp: "Claude Code does not report banked resets; claude.ai lists them in Settings > Usage."
        ),
        UsageProvider(id: "grok", name: "Grok"),
        UsageProvider(id: "antigravity", name: "Antigravity"),
    ]
    static let allIDs = all.map(\.id)
}

@MainActor
final class UsageModel: ObservableObject {
    @Published var displayDate = Date()
    @Published var report: UsageReport?
    @Published var busy = false
    @Published var helperError: String?
    @Published var loginError: String?
    @Published private(set) var alertsEnabled: Bool
    @Published private(set) var alertError: String?
    @Published private(set) var requestingAlerts = false
    private var sendingAlerts = false
    // Preserve choices from the previous "Show in menu bar" settings menu.
    @Published private(set) var menuBarProviders: [String] {
        didSet { defaults.set(menuBarProviders, forKey: "providers") }
    }
    @Published var launchAtLogin = SMAppService.mainApp.status == .enabled
    private var timer: Timer?
    private var queuedForcedRefresh = false
    private let defaults: UserDefaults
    private let reader: @Sendable (URL, [String], Bool) throws -> UsageReport

    init(startPolling: Bool = true, defaults: UserDefaults = .standard,
         reader: @escaping @Sendable (URL, [String], Bool) throws -> UsageReport = {
             try readUsage(resources: $0, providers: $1, refresh: $2)
         }) {
        self.defaults = defaults
        alertsEnabled = defaults.bool(forKey: "usageAlerts")
        self.reader = reader
        let saved = defaults.stringArray(forKey: "providers") ?? UsageProvider.allIDs
        menuBarProviders = UsageProvider.all.map(\.id).filter { saved.contains($0) }
        syncLogin()
        guard startPolling else { return }
        refresh()
        // Poll at a minute so expired windows disappear promptly; helper TTL is five minutes.
        let timer = Timer(timeInterval: 60, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.displayDate = Date()
                self?.refresh()
            }
        }
        timer.tolerance = 5
        RunLoop.main.add(timer, forMode: .common)
        self.timer = timer
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
        ) { [weak self] _ in Task { @MainActor in self?.refresh() } }
    }

    func setMenuBarVisibility(_ shown: Bool, for id: String) {
        guard UsageProvider.all.contains(where: { $0.id == id }),
              menuBarProviders.contains(id) != shown else { return }
        if shown { menuBarProviders.append(id) }
        else { menuBarProviders.removeAll { $0 == id } }
    }

    func refresh(force: Bool = false) {
        guard !busy else {
            if force { queuedForcedRefresh = true }
            return
        }
        displayDate = Date()
        busy = true
        guard let resources = Bundle.main.resourceURL else {
            busy = false
            helperError = "App resources are missing. Reinstall AI Usage."
            return
        }
        let reader = self.reader
        DispatchQueue.global(qos: .utility).async {
            let result = Result { try reader(resources, UsageProvider.allIDs, force) }
            DispatchQueue.main.async {
                self.busy = false
                switch result {
                case .success(let report):
                    self.report = report
                    self.helperError = nil
                    self.notifyIfNeeded(report)
                case .failure(let error): self.helperError = error.localizedDescription
                }
                if self.queuedForcedRefresh {
                    self.queuedForcedRefresh = false
                    self.refresh(force: true)
                }
            }
        }
    }

    func setAlerts(_ enabled: Bool) {
        guard !requestingAlerts else { return }
        alertError = nil
        if !enabled {
            alertsEnabled = false
            defaults.set(false, forKey: "usageAlerts")
            return
        }
        requestingAlerts = true
        Task {
            defer { requestingAlerts = false }
            do {
                let center = UNUserNotificationCenter.current()
                alertsEnabled = try await center.requestAuthorization(options: [.alert])
                defaults.set(alertsEnabled, forKey: "usageAlerts")
                if !alertsEnabled {
                    alertError = "Allow AI Usage in System Settings > Notifications."
                } else {
                    refresh()
                }
            } catch { alertError = error.localizedDescription }
        }
    }

    private func notifyIfNeeded(_ report: UsageReport) {
        guard alertsEnabled, !sendingAlerts else { return }
        let sent = defaults.dictionary(forKey: "usageAlertHistory") as? [String: Date] ?? [:]
        let batch = UsageAlerts(report: report, now: Date(), sent: sent)
        guard !batch.lines.isEmpty else { return }
        sendingAlerts = true
        Task {
            defer { sendingAlerts = false }
            guard alertsEnabled else { return }
            do {
                try await batch.deliver()
                defaults.set(batch.history, forKey: "usageAlertHistory")
                alertError = nil
            } catch { alertError = error.localizedDescription }
        }
    }

    func syncLogin() {
        let status = SMAppService.mainApp.status
        launchAtLogin = status == .enabled
        if status == .requiresApproval {
            loginError = "Approve AI Usage in System Settings > General > Login Items."
        } else if defaults.bool(forKey: "launchAtLogin") && !launchAtLogin {
            loginError = "Launch at login is off in macOS. Enable it again here or in System Settings."
        } else { loginError = nil }
    }

    func setLogin(_ value: Bool) {
        do {
            if value { try SMAppService.mainApp.register() }
            else { try SMAppService.mainApp.unregister() }
            defaults.set(value, forKey: "launchAtLogin")
            loginError = SMAppService.mainApp.status == .requiresApproval
                ? "Approve AI Usage in System Settings > General > Login Items." : nil
        } catch { loginError = error.localizedDescription }
        launchAtLogin = SMAppService.mainApp.status == .enabled
    }

    /// Keep selected providers in a fixed order so failures never shift the other slots.
    func menuEntries(at date: Date) -> [MenuEntry] {
        UsageProvider.all.filter { menuBarProviders.contains($0.id) }.map { option in
            let provider = report?.providers.first { $0.id == option.id }
            let primary = provider?.primary(at: date)
            return MenuEntry(
                id: option.id, name: option.name, usedPercent: primary?.usedPercent,
                nearLimit: provider?.nearLimit(at: date) == true,
                // A failed refresh leaves the previous reading on screen; say so.
                stale: provider?.isStale(at: date, helperFailed: helperError != nil) == true,
                pending: provider == nil && busy
            )
        }
    }

    func accessibilitySummary(at date: Date) -> String {
        let entries = menuEntries(at: date)
        guard !entries.isEmpty else { return "AI Usage. No providers shown in the menu bar." }
        return "AI Usage. " + entries.map(\.spokenSummary).joined(separator: ". ") + "."
    }
}

struct MenuEntry: Equatable {
    let id: String
    let name: String
    let usedPercent: Double?
    let nearLimit: Bool
    let stale: Bool
    let pending: Bool

    var percentText: String {
        if let usedPercent { return "\(Int(usedPercent.rounded()))%" }
        return pending ? "…" : "–"
    }

    var spokenSummary: String {
        guard let usedPercent else { return "\(name) " + (pending ? "loading" : "unavailable") }
        return "\(name) \(Int(usedPercent.rounded())) percent used"
            + (nearLimit ? ", a limit is at or above \(Int(UsageLevel.criticalThreshold)) percent" : "")
            + (stale ? ", last reading" : "")
    }
}

#if !TESTING
@main
struct AIUsageApp: App {
    @StateObject private var model = UsageModel()

    var body: some Scene {
        MenuBarExtra {
            UsagePanel(model: model)
        } label: {
            Image(nsImage: menuBarImage(for: model.menuEntries(at: model.displayDate)))
                .accessibilityLabel(model.accessibilitySummary(at: model.displayDate))
        }.menuBarExtraStyle(.window)
    }
}

#endif
