// Optional GUI smoke check. Run scripts/test-macos.sh --render in a logged-in session.
import AppKit
import SwiftUI

@main
struct RenderCheck {
    @MainActor static func main() throws {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let date = Date()
        let formatter = ISO8601DateFormatter()
        let checked = formatter.string(from: date.addingTimeInterval(-120))
        let reset = formatter.string(from: date.addingTimeInterval(7200))
        let weeklyReset = formatter.string(from: date.addingTimeInterval(3 * 86400))
        let payload = """
        {"version":1,"providers":[
        {"id":"codex","displayName":"Codex","checkedAt":"\(checked)","stale":false,
         "primaryLabel":"Session","primaryUsedPercent":25,"windows":[
          {"label":"Session","usedPercent":25,"windowDurationMins":300,"resetsAt":"\(reset)"},
          {"label":"Weekly","usedPercent":90,"isWeeklySummary":true,"windowDurationMins":10080,
           "aheadOfPace":true,"resetsAt":"\(weeklyReset)"}],
         "bankedResets":{"availableCount":1,"credits":[{"title":"Weekly reset","expiresAt":"\(weeklyReset)"}]}},
        {"id":"claude","displayName":"Claude Code","checkedAt":"\(checked)","stale":false,
         "primaryLabel":"Session","primaryUsedPercent":72,"windows":[
          {"label":"Session","usedPercent":72,"windowDurationMins":300,"resetsAt":"\(reset)"},
          {"label":"Weekly","usedPercent":32,"isWeeklySummary":true,"windowDurationMins":10080,"resetsAt":"\(weeklyReset)"},
          {"label":"Weekly (Fable)","usedPercent":80,"isWeeklySummary":false,"windowDurationMins":10080,"resetsAt":"\(weeklyReset)"}]},
        {"id":"grok","displayName":"Grok","checkedAt":"\(checked)","stale":false,
         "error":"Signed out. Run grok login in a terminal.","windows":[]},
        {"id":"antigravity","displayName":"Antigravity","checkedAt":"\(checked)","stale":false,
         "primaryLabel":"5h (Gemini Models)","primaryUsedPercent":3,"windows":[
          {"label":"5h (Gemini Models)","usedPercent":3,"windowDurationMins":300,"resetsAt":"\(reset)"},
          {"label":"Weekly (Gemini Models)","usedPercent":75,"isWeeklySummary":true,
           "windowDurationMins":10080,"resetsAt":"\(weeklyReset)"}]}
        ]}
        """
        let defaultsName = "ai-usage-render-test-" + UUID().uuidString
        let defaults = UserDefaults(suiteName: defaultsName)!
        defer { defaults.removePersistentDomain(forName: defaultsName) }
        let model = UsageModel(startPolling: false, defaults: defaults)
        model.report = try UsageReport.decode(Data(payload.utf8))
        let destination = URL(fileURLWithPath: CommandLine.arguments[1])
        for (name, appearance, anchor) in [
            ("light", NSAppearance.Name.aqua, UnitPoint.top),
            ("dark", .darkAqua, .top),
            ("lower-light", .aqua, .bottom),
            ("lower-dark", .darkAqua, .bottom),
        ] {
            app.appearance = NSAppearance(named: appearance)
            let view = NSHostingView(rootView: UsagePanel(model: model)
                .defaultScrollAnchor(anchor)
                .background(Color(nsColor: .windowBackgroundColor)))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 340, height: 640),
                                  styleMask: [.borderless], backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: appearance)
            window.contentView = view
            RunLoop.main.run(until: Date().addingTimeInterval(0.5))
            view.layoutSubtreeIfNeeded()
            guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
                throw ReportError.helper("Could not allocate the panel capture.")
            }
            view.cacheDisplay(in: view.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]) else {
                throw ReportError.helper("Could not encode the panel capture.")
            }
            try png.write(to: destination.appendingPathComponent("macos-\(name).png"))
        }
        model.setMenuBarVisibility(true, for: "antigravity")
        try renderMenuBar(model.menuEntries(at: date), to: destination)
        print("Rendered macOS light and dark panels and menu bars")
    }
}

/// Draws the status item image on menu bar colored strips at 2x, resolving colors per appearance.
@MainActor func renderMenuBar(_ entries: [MenuEntry], to destination: URL) throws {
    let image = menuBarImage(for: entries)
    for (name, appearance, background) in [
        ("light", NSAppearance.Name.aqua, NSColor(white: 0.93, alpha: 1)),
        ("dark", .darkAqua, NSColor(white: 0.16, alpha: 1)),
    ] {
        let size = NSSize(width: image.size.width + 24, height: 24)
        let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width * 2),
                                      pixelsHigh: Int(size.height * 2), bitsPerSample: 8,
                                      samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                      colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        bitmap.size = size
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
        NSAppearance(named: appearance)!.performAsCurrentDrawingAppearance {
            background.setFill()
            NSRect(origin: .zero, size: size).fill()
            image.draw(in: NSRect(x: 12, y: (size.height - image.size.height) / 2,
                                  width: image.size.width, height: image.size.height))
        }
        NSGraphicsContext.restoreGraphicsState()
        try bitmap.representation(using: .png, properties: [:])!
            .write(to: destination.appendingPathComponent("macos-menubar-\(name).png"))
    }
}
