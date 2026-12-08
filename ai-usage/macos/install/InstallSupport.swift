// Stop only the installation being replaced. Other copies may be running for development.
import AppKit

guard CommandLine.arguments.count >= 3 else {
    fputs("Usage: install-support <app-path> <bundle-identifier>\n", stderr)
    exit(2)
}
let destination = URL(fileURLWithPath: CommandLine.arguments[1]).standardizedFileURL
let bundleIdentifier = CommandLine.arguments[2]
let applications = NSRunningApplication.runningApplications(
    withBundleIdentifier: bundleIdentifier
).filter { $0.bundleURL?.standardizedFileURL == destination }
for application in applications { application.terminate() }
let deadline = Date().addingTimeInterval(10)
while applications.contains(where: { !$0.isTerminated }) && Date() < deadline {
    RunLoop.current.run(until: Date().addingTimeInterval(0.1))
}
if applications.contains(where: { !$0.isTerminated }) {
    fputs("AI Usage did not quit. Quit it and rerun the installer.\n", stderr)
    exit(1)
}
