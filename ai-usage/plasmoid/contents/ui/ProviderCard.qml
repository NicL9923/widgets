import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.plasma.components as PlasmaComponents
import "UsageState.js" as UsageState

/*
 * One provider. The headline is the same weekly limit the panel shows, so the popup answers
 * "how much is left, and until when" before listing any other limit.
 */
Rectangle {
    id: card

    required property var provider
    readonly property var usage: root.providerUsage(provider, root.clockNow)
    readonly property bool hasReading: usage.hasReading === true
    readonly property var split: UsageState.splitWindows(usage)
    readonly property var headline: split.headline
    readonly property var banked: hasReading && usage.bankedResets ? usage.bankedResets : null
    readonly property var resetsInfo: root.resetsInfo(provider.id)
    readonly property real readingOpacity: usage.stale ? 0.6 : 1

    readonly property string warning: [
        headline ? root.windowWarning(headline) : "",
        usage.ordinaryUsageAllowed === false ? i18n("Included usage unavailable") : ""
    ].filter(text => text !== "").join(" · ")
    readonly property bool blocked: usage.ordinaryUsageAllowed === false
        || !!(headline && headline.rateLimitReachedType)

    // The helper's own failure is reported once above the cards, not repeated in each.
    readonly property string cardError: root.helperError === "" && usage.error ? usage.error : ""
    readonly property string notice: {
        if (!root.loaded)
            return "";
        const age = usage.stale ? root.updatedText(usage) : "";
        return [age, cardError].filter(text => text !== "").join(" · ");
    }

    implicitHeight: body.implicitHeight + Kirigami.Units.largeSpacing * 2
    radius: Kirigami.Units.cornerRadius * 1.5
    color: Qt.alpha(Kirigami.Theme.textColor, 0.06)

    Accessible.role: Accessible.Grouping
    Accessible.name: provider.displayName
    Accessible.description: root.providerSummary(usage)

    ColumnLayout {
        id: body

        anchors {
            left: parent.left
            right: parent.right
            top: parent.top
            margins: Kirigami.Units.largeSpacing
        }
        spacing: Kirigami.Units.smallSpacing

        RowLayout {
            Layout.fillWidth: true
            spacing: Kirigami.Units.largeSpacing

            Item {
                Layout.preferredWidth: Kirigami.Units.gridUnit * 2
                Layout.preferredHeight: Layout.preferredWidth

                UsageRing {
                    anchors.fill: parent
                    visible: card.headline !== null
                    opacity: card.readingOpacity
                    thickness: width * 0.11
                    value: card.headline ? UsageState.remainingPercent(card.headline.usedPercent) : 0
                    ringColor: card.headline
                        ? root.usageColor(card.headline.usedPercent) : Kirigami.Theme.disabledTextColor
                    trackColor: Kirigami.Theme.textColor
                    trackOpacity: 0.15
                    markSource: root.providerMark(card.provider.id)
                    markColor: Kirigami.Theme.textColor

                    Accessible.role: Accessible.ProgressBar
                    Accessible.name: card.headline ? card.headline.label : ""
                    Accessible.description: card.headline ? root.windowSummary(card.headline) : ""
                }

                // Without a reading there is no ring: an empty track would read as 0% left.
                Kirigami.Icon {
                    anchors.centerIn: parent
                    width: Kirigami.Units.iconSizes.smallMedium
                    height: width
                    visible: card.headline === null
                    source: root.providerMark(card.provider.id)
                    color: Kirigami.Theme.disabledTextColor
                    isMask: true
                }
            }

            ColumnLayout {
                Layout.fillWidth: true
                spacing: 0

                Kirigami.Heading {
                    Layout.fillWidth: true
                    level: 4
                    font.weight: Font.DemiBold
                    text: card.provider.displayName
                    elide: Text.ElideRight
                }

                PlasmaComponents.Label {
                    id: subtitle

                    Layout.fillWidth: true
                    // An error already says why there is no reading.
                    visible: card.headline !== null || card.notice === ""
                    elide: Text.ElideRight
                    font: Kirigami.Theme.smallFont
                    opacity: 0.7
                    text: {
                        if (!root.loaded)
                            return i18n("Checking usage…");
                        if (!card.headline)
                            return i18n("Usage unavailable");
                        const reset = root.resetText(card.headline.resetsAt);
                        return reset === "" ? card.headline.label
                                            : i18n("%1 · %2", card.headline.label, reset);
                    }

                    HoverTip {
                        text: card.headline
                            ? [subtitle.truncated ? subtitle.text : "", root.formatReset(card.headline.resetsAt)]
                                .filter(line => line !== "").join("\n")
                            : ""
                    }
                }

                PlasmaComponents.Label {
                    Layout.fillWidth: true
                    visible: card.warning !== ""
                    wrapMode: Text.WordWrap
                    font: Kirigami.Theme.smallFont
                    color: card.blocked ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.neutralTextColor
                    text: card.warning
                }

                PlasmaComponents.Label {
                    Layout.fillWidth: true
                    visible: card.notice !== ""
                    wrapMode: Text.WordWrap
                    textFormat: Text.PlainText
                    font: Kirigami.Theme.smallFont
                    color: card.cardError !== "" ? Kirigami.Theme.negativeTextColor : Kirigami.Theme.textColor
                    text: card.notice
                }
            }

            RowLayout {
                visible: card.headline !== null
                opacity: card.readingOpacity
                spacing: Kirigami.Units.smallSpacing

                PlasmaComponents.Label {
                    Layout.alignment: Qt.AlignBaseline
                    font.pointSize: Kirigami.Theme.defaultFont.pointSize * 1.7
                    font.weight: Font.DemiBold
                    font.features: { "tnum": 1 }
                    color: card.headline
                        ? root.valueColor(card.headline.usedPercent) : Kirigami.Theme.textColor
                    text: card.headline
                        ? i18n("%1%", Math.round(UsageState.remainingPercent(card.headline.usedPercent))) : ""
                }

                PlasmaComponents.Label {
                    Layout.alignment: Qt.AlignBaseline
                    opacity: 0.7
                    text: i18nc("follows a percentage, as in 27% left", "left")
                }
            }

            PlasmaComponents.Label {
                visible: root.loaded && card.headline === null
                font.pointSize: Kirigami.Theme.defaultFont.pointSize * 1.7
                color: Kirigami.Theme.disabledTextColor
                text: "—"
                Accessible.name: i18n("Unavailable")
            }
        }

        Repeater {
            model: card.split.others

            WindowRow {
                required property var modelData

                Layout.fillWidth: true
                opacity: card.readingOpacity
                limit: modelData
            }
        }

        RowLayout {
            Layout.fillWidth: true
            visible: card.banked !== null
            opacity: card.readingOpacity

            PlasmaComponents.Label {
                Layout.fillWidth: true
                elide: Text.ElideRight
                text: i18n("Banked resets")
            }

            PlasmaComponents.Label {
                font.features: { "tnum": 1 }
                text: card.banked ? i18n("%1 available", card.banked.availableCount) : ""
            }
        }

        Repeater {
            model: card.banked ? card.banked.credits : []

            PlasmaComponents.Label {
                required property var modelData

                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
                font: Kirigami.Theme.smallFont
                opacity: 0.7 * card.readingOpacity
                text: {
                    const expiry = root.formatReset(modelData.expiresAt);
                    return expiry === ""
                        ? modelData.title : i18n("%1 · expires %2", modelData.title, expiry);
                }
            }
        }

        Kirigami.UrlButton {
            visible: card.resetsInfo !== null
            url: card.resetsInfo ? card.resetsInfo.url : ""
            text: card.resetsInfo ? i18n(card.resetsInfo.label) : ""
            font: Kirigami.Theme.smallFont
        }
    }
}
