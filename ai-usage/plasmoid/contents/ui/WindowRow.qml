import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.plasma.components as PlasmaComponents
import "UsageState.js" as UsageState

/* One secondary limit on a single line: label, bar, quota left, and time to reset. */
ColumnLayout {
    id: row

    required property var limit
    readonly property real remaining: UsageState.remainingPercent(limit.usedPercent)
    readonly property string warning: root.windowWarning(limit)

    spacing: 0

    // Column widths never depend on a row's own text, so every card's bars and numbers line up.
    TextMetrics {
        id: leftMetrics
        font: Kirigami.Theme.defaultFont
        text: i18n("%1% left", 100)
    }

    TextMetrics {
        id: resetMetrics
        font: Kirigami.Theme.smallFont
        text: i18n("Resets in %1", root.durationText(23 * 60 + 59))
    }

    RowLayout {
        Layout.fillWidth: true
        spacing: Kirigami.Units.largeSpacing

        PlasmaComponents.Label {
            id: label

            Layout.fillWidth: true
            Layout.preferredWidth: Kirigami.Units.gridUnit * 12
            Layout.maximumWidth: Layout.preferredWidth
            elide: Text.ElideRight
            text: row.limit.label

            HoverTip {
                text: label.truncated ? row.limit.label : ""
            }
        }

        UsageBar {
            Layout.fillWidth: true
            Layout.preferredWidth: Kirigami.Units.gridUnit * 3
            Layout.minimumWidth: Kirigami.Units.gridUnit
            value: row.remaining
            barColor: root.usageColor(row.limit.usedPercent)

            Accessible.role: Accessible.ProgressBar
            Accessible.name: row.limit.label
            Accessible.description: root.windowSummary(row.limit)
        }

        PlasmaComponents.Label {
            Layout.preferredWidth: Math.ceil(leftMetrics.advanceWidth)
            horizontalAlignment: Text.AlignRight
            font.features: { "tnum": 1 }
            color: root.valueColor(row.limit.usedPercent)
            text: i18n("%1% left", Math.round(row.remaining))
        }

        PlasmaComponents.Label {
            Layout.preferredWidth: Math.ceil(resetMetrics.advanceWidth)
            horizontalAlignment: Text.AlignRight
            font: Kirigami.Theme.smallFont
            opacity: 0.7
            text: root.resetText(row.limit.resetsAt)

            HoverTip {
                text: root.formatReset(row.limit.resetsAt)
            }
        }
    }

    PlasmaComponents.Label {
        Layout.fillWidth: true
        visible: row.warning !== ""
        wrapMode: Text.WordWrap
        font: Kirigami.Theme.smallFont
        color: row.limit.rateLimitReachedType
            ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.neutralTextColor
        text: row.warning
    }
}
