import QtQuick
import QtQuick.Layouts
import org.kde.kirigami as Kirigami
import org.kde.plasma.components as PlasmaComponents
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.extras as PlasmaExtras
import org.kde.plasma.plasmoid
import "UsageState.js" as UsageState

PlasmaExtras.Representation {
    id: full

    readonly property string lastChecked: UsageState.oldestCheck(
        root.providers.map(provider => root.providerUsage(provider, root.clockNow)))

    readonly property bool onDesktop: Plasmoid.formFactor === PlasmaCore.Types.Planar
    readonly property real fittedHeight: content.implicitHeight + full.header.height
        + scroll.topPadding + scroll.bottomPadding + Kirigami.Units.largeSpacing

    Layout.minimumWidth: Kirigami.Units.gridUnit * 24
    // Plasma remembers a popup's size, so a remembered height could hide a provider below the
    // fold. Keep a panel popup tall enough for typical content; desktop widgets resize freely.
    Layout.minimumHeight: onDesktop
        ? Kirigami.Units.gridUnit * 12 : Math.min(Kirigami.Units.gridUnit * 25, fittedHeight)
    Layout.preferredWidth: Kirigami.Units.gridUnit * 28
    // Size the popup to its content, then start scrolling instead of growing further.
    Layout.preferredHeight: Math.min(Kirigami.Units.gridUnit * 36, fittedHeight)

    // Hiding the popup sends the menu no outside press, so it would still be open next time.
    Connections {
        target: root
        function onExpandedChanged() {
            if (!root.expanded)
                panelMenu.close();
        }
    }

    header: PlasmaExtras.PlasmoidHeading {
        RowLayout {
            anchors.fill: parent
            spacing: Kirigami.Units.smallSpacing

            Kirigami.Heading {
                Layout.leftMargin: Kirigami.Units.smallSpacing
                level: 2
                text: i18n("AI Usage")
            }

            PlasmaComponents.Label {
                Layout.fillWidth: true
                Layout.leftMargin: Kirigami.Units.smallSpacing
                elide: Text.ElideRight
                font: Kirigami.Theme.smallFont
                opacity: 0.7
                text: full.lastChecked === "" ? "" : root.updatedText({checkedAt: full.lastChecked, stale: false})

                HoverTip {
                    text: root.formatReset(full.lastChecked)
                }
            }

            PlasmaComponents.ToolButton {
                id: panelButton

                // A widget placed on the desktop has no panel entry to choose.
                visible: root.anyProviderEnabled && !full.onDesktop
                icon.name: "view-visible"
                display: PlasmaComponents.AbstractButton.IconOnly
                text: i18n("Choose what the panel shows")
                down: pressed || panelMenu.visible
                onVisibleChanged: if (!visible) panelMenu.close()
                onClicked: panelMenu.visible ? panelMenu.close() : panelMenu.popup(panelButton, 0, height)

                PlasmaComponents.ToolTip.text: text
                PlasmaComponents.ToolTip.visible: hovered && !panelMenu.visible
                PlasmaComponents.ToolTip.delay: Kirigami.Units.toolTipDelay

                PlasmaComponents.Menu {
                    id: panelMenu

                    closePolicy: PlasmaComponents.Popup.CloseOnEscape | PlasmaComponents.Popup.CloseOnPressOutsideParent

                    Repeater {
                        model: root.providers

                        PlasmaComponents.MenuItem {
                            required property var modelData

                            text: i18n("Show %1 in panel", modelData.displayName)
                            checkable: true
                            checked: Plasmoid.configuration[modelData.panelKey]
                            onToggled: Plasmoid.configuration[modelData.panelKey] = checked
                        }
                    }
                }
            }

            PlasmaComponents.ToolButton {
                id: refreshButton

                icon.name: "view-refresh"
                display: PlasmaComponents.AbstractButton.IconOnly
                text: i18n("Refresh now")
                enabled: !root.busy && root.anyProviderEnabled
                onClicked: root.refresh()

                PlasmaComponents.ToolTip.text: text
                PlasmaComponents.ToolTip.visible: hovered
                PlasmaComponents.ToolTip.delay: Kirigami.Units.toolTipDelay

                // Swap the glyph for the spinner in place, so nothing in the header moves.
                Binding {
                    target: refreshButton.contentItem
                    property: "opacity"
                    value: root.busy ? 0 : 1
                }

                PlasmaComponents.BusyIndicator {
                    anchors.centerIn: parent
                    width: Kirigami.Units.iconSizes.small
                    height: width
                    visible: root.busy
                    running: visible
                    Accessible.name: i18n("Refreshing usage")
                }
            }
        }
    }

    contentItem: PlasmaComponents.ScrollView {
        id: scroll

        // The scroll bar overlays the content, so keep the cards clear of it on whichever side
        // the layout direction puts it.
        readonly property Item scrollBar: PlasmaComponents.ScrollBar.vertical
        readonly property real scrollBarSpace: scrollBar && scrollBar.visible ? scrollBar.width : 0

        contentWidth: availableWidth
        // Size hints come from the Layout properties above; deriving them from the content
        // here as well would loop, since the content is sized to the available space.
        implicitWidth: 0
        implicitHeight: 0

        leftPadding: Kirigami.Units.smallSpacing + (mirrored ? scrollBarSpace : 0)
        rightPadding: Kirigami.Units.smallSpacing + (mirrored ? 0 : scrollBarSpace)
        topPadding: Kirigami.Units.smallSpacing
        bottomPadding: Kirigami.Units.smallSpacing

        ColumnLayout {
            id: content

            width: scroll.contentWidth
            spacing: Kirigami.Units.smallSpacing

            PlasmaComponents.Label {
                Layout.fillWidth: true
                Layout.margins: Kirigami.Units.smallSpacing
                visible: root.helperError !== ""
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
                color: Kirigami.Theme.negativeTextColor
                text: root.helperError
            }

            Repeater {
                model: root.providers

                ProviderCard {
                    required property var modelData

                    Layout.fillWidth: true
                    provider: modelData
                }
            }

            PlasmaExtras.PlaceholderMessage {
                Layout.fillWidth: true
                Layout.topMargin: Kirigami.Units.gridUnit * 2
                visible: !root.anyProviderEnabled
                iconName: "speedometer"
                text: i18n("No usage providers enabled")
                explanation: i18n("Choose at least one provider in the widget settings.")
            }
        }
    }
}
