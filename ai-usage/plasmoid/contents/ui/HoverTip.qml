import QtQuick
import org.kde.kirigami as Kirigami
import org.kde.plasma.components as PlasmaComponents

/* Fills its parent and shows `text` on hover. An empty text shows nothing. */
MouseArea {
    id: tip

    property string text: ""

    anchors.fill: parent
    acceptedButtons: Qt.NoButton
    hoverEnabled: true

    PlasmaComponents.ToolTip {
        text: tip.text
        visible: tip.containsMouse && tip.text !== ""
        delay: Kirigami.Units.toolTipDelay
    }
}
