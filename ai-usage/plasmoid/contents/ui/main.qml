import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.notification as KNotifications
import org.kde.plasma.components as PlasmaComponents
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.plasma.plasmoid
import "UsageState.js" as UsageState

PlasmoidItem {
    id: root

    readonly property bool vertical: Plasmoid.formFactor === PlasmaCore.Types.Vertical

    property var readings: []
    property var requests: UsageState.createRequests()
    property int generation: 0
    property bool ready: false
    property bool busy: false
    property double clockNow: Date.now()

    readonly property var enabledProviders: UsageState.PROVIDERS.filter(
        provider => Plasmoid.configuration[provider.enabledKey]
    )

    readonly property var providers: enabledProviders
    readonly property var panelProviders: providers
        .filter(provider => Plasmoid.configuration[provider.panelKey])
        .map(provider => root.providerUsage(provider, root.clockNow))

    property string helperError: ""
    property bool loaded: false

    readonly property string helper: Plasmoid.configuration.helperCommand.trim()
    readonly property int pollMinutes: Math.max(1, Plasmoid.configuration.pollIntervalMinutes)

    readonly property bool anyProviderEnabled: enabledProviders.length > 0
    readonly property string providerFlags: enabledProviders.map(provider => " --provider " + provider.id).join("")

    // Keep the TTL just below the poll interval so each scheduled check refreshes
    // expired readings while sharing recent results with other helper invocations.
    readonly property string pollCommand: helper.length > 0
        ? helper + providerFlags + " --ttl " + Math.max(30, pollMinutes * 60 - 10) : ""
    readonly property string refreshCommand: helper.length > 0
        ? helper + providerFlags + " --refresh" : ""

    function providerUsage(provider, now) {
        const reading = root.readings.find(reading => reading.id === provider.id);
        if (reading)
            return UsageState.currentProvider(
                reading, now === undefined ? root.clockNow : now,
                i18n("Reset time passed; awaiting refresh")
            );
        return Object.assign({}, provider, {hasReading: false, ok: false, stale: false,
            windows: [], bankedResets: null, primaryUsedPercent: null, maxUsedPercent: null,
            error: root.loaded ? i18n("No usage reading available") : ""});
    }

    function usageColor(percent) {
        const level = UsageState.usageLevel(percent);
        if (level === "critical")
            return Kirigami.Theme.negativeTextColor;
        if (level === "elevated")
            return Kirigami.Theme.neutralTextColor;
        return Kirigami.Theme.highlightColor;
    }

    // Numbers stay in the text color until they need attention.
    function valueColor(percent) {
        return UsageState.usageLevel(percent) === "normal" ? Kirigami.Theme.textColor : usageColor(percent);
    }

    // Provider marks are bundled per id; anything unrecognized simply gets no mark.
    function providerMark(providerId) {
        const path = UsageState.providerMarkPath(providerId);
        return path !== "" ? Qt.resolvedUrl(path) : "";
    }

    function resetsInfo(providerId) {
        return UsageState.resetsInfo(providerId);
    }

    function formatReset(iso) {
        if (!iso)
            return "";
        const when = new Date(iso);
        if (isNaN(when.getTime()))
            return "";
        return Qt.formatDateTime(when, Qt.locale().dateTimeFormat(Locale.ShortFormat));
    }

    function durationText(minutes) {
        if (minutes < 60)
            return i18n("%1m", minutes);
        if (minutes < 1440)
            return i18n("%1h %2m", Math.floor(minutes / 60), minutes % 60);
        return i18n("%1d %2h", Math.floor(minutes / 1440), Math.floor(minutes % 1440 / 60));
    }

    function updatedText(provider) {
        const minutes = UsageState.elapsedMinutes(provider.checkedAt, root.clockNow);
        if (minutes === null)
            return "";
        return provider.stale ? i18n("Last updated %1 ago", durationText(minutes))
                              : i18n("Updated %1 ago", durationText(minutes));
    }

    function resetText(iso) {
        const minutes = UsageState.resetMinutes(iso, root.clockNow);
        if (minutes === null)
            return "";
        if (minutes <= 0)
            return i18n("Reset time passed; awaiting refresh");
        return i18n("Resets in %1", durationText(minutes));
    }

    function windowWarning(window) {
        switch (window.rateLimitReachedType) {
        case "workspace_owner_credits_depleted": return i18n("Workspace credits depleted");
        case "workspace_member_credits_depleted": return i18n("Member credits depleted");
        case "workspace_owner_usage_limit_reached": return i18n("Workspace usage limit reached");
        case "workspace_member_usage_limit_reached": return i18n("Member usage limit reached");
        default:
            if (window.rateLimitReachedType)
                return i18n("Usage limit reached");
            return window.aheadOfPace ? i18n("Ahead of pace") : "";
        }
    }

    function windowSummary(window) {
        const warning = windowWarning(window);
        return i18n("%1: %2% left", window.label, Math.round(UsageState.remainingPercent(window.usedPercent)))
            + (warning ? " · " + warning : "");
    }

    function providerSummary(provider, weeklyOnly = false) {
        const access = provider.ordinaryUsageAllowed === false ? "\n" + i18n("Included usage unavailable") : "";
        if (!provider.hasReading)
            return !root.loaded ? i18n("%1: loading", provider.displayName)
                : i18n("%1: unavailable. %2", provider.displayName, provider.error || "") + access;
        const weekly = UsageState.weeklySummary(provider.windows);
        const summary = weeklyOnly
            ? (weekly ? root.windowSummary(weekly) : i18n("Weekly limit unavailable"))
            : provider.windows.map(window => root.windowSummary(window)).join("\n");
        return provider.displayName + access + "\n" + summary + "\n" + updatedText(provider)
            + (provider.error ? "\n" + provider.error : "");
    }

    KNotifications.Notification {
        id: usageNotification
        componentName: "plasma_workspace"
        eventId: "notification"
        autoDelete: false
        iconName: "speedometer"
        title: i18n("AI Usage")
    }

    function notifyUsage() {
        if (!Plasmoid.configuration.notifyOnUsage)
            return;
        const saved = Plasmoid.configuration.usageAlertHistory;
        const result = UsageState.usageAlerts(root.readings, root.clockNow, saved);
        if (result.alerts.length > 0) {
            // Notification bodies accept markup. Treat every provider's labels as text.
            usageNotification.text = result.alerts.map(function(alert) {
                const line = alert.provider.displayName + " · " + root.windowSummary(alert.window);
                return line.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
            }).join("\n");
            usageNotification.sendEvent();
        }
        if (saved !== result.history)
            Plasmoid.configuration.usageAlertHistory = result.history;
    }

    function fail(message) {
        root.helperError = message;
        root.clockNow = Date.now();
        root.readings = root.readings.map(function(provider) {
            return Object.assign({}, provider, {stale: provider.hasReading, error: message});
        });
        root.loaded = true;
    }

    function apply(stdout) {
        try {
            root.readings = UsageState.parsePayload(stdout);
            root.clockNow = Date.now();
            root.helperError = "";
            root.loaded = true;
        } catch (error) {
            fail(i18n("Could not read helper output"));
            return;
        }
        notifyUsage();
    }

    function start(request) {
        root.busy = !!root.requests.active;
        if (request)
            executable.connectSource(request.command);
    }

    function requestRefresh(force) {
        if (!root.ready)
            return;
        if (root.anyProviderEnabled && root.helper.length === 0) {
            start(root.requests.request(null, root.generation));
            root.fail(i18n("Helper command is not configured"));
            return;
        }
        start(root.requests.request(root.anyProviderEnabled
            ? (force ? root.refreshCommand : root.pollCommand) : null, root.generation));
    }

    Plasma5Support.DataSource {
        id: executable
        engine: "executable"
        connectedSources: []

        onNewData: function(source, data) {
            disconnectSource(source);
            const active = root.requests.active;
            if (!active || active.command !== source)
                return;
            if (active.generation === root.generation && root.anyProviderEnabled) {
                const stdout = (data["stdout"] || "").trim();
                if (stdout.length > 0)
                    root.apply(stdout);
                else {
                    const stderr = (data["stderr"] || "").trim();
                    root.fail(stderr || i18n("Helper produced no output"));
                }
            }
            // Let the executable engine finish disconnecting before reconnecting a
            // queued request that may use the same command string.
            const next = root.requests.complete();
            root.busy = !!root.requests.active;
            if (next)
                Qt.callLater(function() { root.start(next); });
        }
    }

    Timer {
        interval: root.pollMinutes * 60000
        running: root.ready && root.anyProviderEnabled
        repeat: true
        onTriggered: root.requestRefresh(false)
    }

    Timer {
        interval: 30000
        running: root.visible
        repeat: true
        onTriggered: root.clockNow = Date.now()
    }

    onExpandedChanged: root.clockNow = Date.now()
    onPollCommandChanged: {
        root.generation += 1;
        root.helperError = "";
        root.requestRefresh(false);
    }
    onHelperChanged: {
        root.readings = [];
        root.loaded = false;
    }
    Component.onCompleted: {
        root.ready = true;
        root.requestRefresh(false);
    }

    function refresh() {
        requestRefresh(true);
    }

    // Left unset on purpose: Plasma picks compact in a panel and full on the desktop.
    compactRepresentation: CompactRepresentation {}
    fullRepresentation: FullRepresentation {}

    toolTipMainText: i18n("AI Usage")
    toolTipSubText: {
        if (root.helperError !== "")
            return root.helperError;
        if (root.panelProviders.length === 0)
            return i18n("No providers shown in the panel");
        return root.panelProviders.map(provider => root.providerSummary(provider, true)).join("\n\n");
    }

    Plasmoid.status: UsageState.needsAttention(root.panelProviders)
        ? PlasmaCore.Types.NeedsAttentionStatus
        : PlasmaCore.Types.ActiveStatus

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: i18n("Refresh now")
            icon.name: "view-refresh"
            enabled: !root.busy && root.anyProviderEnabled
            onTriggered: root.refresh()
        }
    ]
}
