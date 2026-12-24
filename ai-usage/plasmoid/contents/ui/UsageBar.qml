import QtQuick
import org.kde.kirigami as Kirigami

/* A slim quota-left bar. The track stays visible at 0%, which theme progress bars can hide. */
Item {
    id: bar

    property real value: 0
    property color barColor: Kirigami.Theme.highlightColor

    implicitWidth: Kirigami.Units.gridUnit * 4
    implicitHeight: Math.round(Kirigami.Units.gridUnit / 3)

    Rectangle {
        anchors.fill: parent
        radius: height / 2
        color: Kirigami.Theme.textColor
        opacity: 0.15
    }

    Rectangle {
        anchors.left: parent.left
        height: parent.height
        // Keep a sliver of quota visible as a dot, but draw nothing at exactly 0%.
        width: Math.max(height, parent.width * bar.value / 100)
        visible: bar.value > 0
        radius: height / 2
        color: bar.barColor
    }
}
