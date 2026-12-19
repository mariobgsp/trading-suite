import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Material
import QtQuick.Layouts
import QtWebEngine

ApplicationWindow {
    id: win
    width: 1360
    height: 850
    minimumWidth: 900
    minimumHeight: 600
    visible: true
    title: "Trading Suite"
    color: theme.background

    Material.theme: theme.light ? Material.Light : Material.Dark
    Material.accent: theme.accent
    Material.background: theme.background
    Material.foreground: theme.foreground

    readonly property bool rightToLeft: Qt.application.layoutDirection === Qt.RightToLeft
    property WebEngineView web: null

    // The page inside holds the text fields, so shortcuts are chords and F1,
    // never bare keys the page might want for typing.
    Shortcut { sequence: "F1"; onActivated: help.opened ? help.close() : help.open() }
    Shortcut { sequence: "Ctrl+Q"; onActivated: Qt.quit() }
    Shortcut { sequence: "Ctrl+R"; onActivated: web?.reload() }
    Shortcut { sequence: "F5"; onActivated: web?.reload() }

    Item {
        anchors.fill: parent
        LayoutMirroring.enabled: win.rightToLeft
        LayoutMirroring.childrenInherit: true

        // The desk itself, created only once the servers answer: starting
        // WebEngine eagerly would stall the first window on Chromium's boot.
        Loader {
            id: webLoader
            anchors.fill: parent
            active: backend.ready
            sourceComponent: webViewComponent
            onLoaded: win.web = item
            onActiveChanged: if (!active) win.web = null
        }

        // "Loading…" pill while the page itself loads over the slow first paint.
        Rectangle {
            anchors.top: parent.top
            anchors.topMargin: 12
            anchors.horizontalCenter: parent.horizontalCenter
            visible: backend.ready && win.web !== null && win.web.loading
            radius: Math.min(4, theme.radius)
            color: theme.background
            border.color: theme.colors.selection
            implicitWidth: loadingLabel.implicitWidth + 24
            implicitHeight: loadingLabel.implicitHeight + 10

            Label {
                id: loadingLabel
                anchors.centerIn: parent
                text: qsTr("Loading…")
            }
        }

        // Checking, starting, or failed: one centered column, written for
        // whoever is looking at the window instead of a console.
        ColumnLayout {
            anchors.centerIn: parent
            width: Math.min(parent.width - 48, 520)
            spacing: 16
            visible: !backend.ready

            BusyIndicator {
                Layout.alignment: Qt.AlignHCenter
                running: backend.state === "checking" || backend.state === "starting"
                visible: running
            }

            Label {
                objectName: "statusLabel"
                Layout.alignment: Qt.AlignHCenter
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                text: backend.state === "checking" ? qsTr("Checking Trading Suite…")
                    : backend.state === "failed" ? qsTr("Trading Suite did not start")
                    : qsTr("Starting Trading Suite…")
                font.pixelSize: 22
            }

            Label {
                objectName: "detailLabel"
                Layout.alignment: Qt.AlignHCenter
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WrapAnywhere
                visible: backend.detail.length > 0
                text: backend.detail
                // theme.colors.selection goes pale on light themes; foreground keeps it readable
                color: theme.foreground
                opacity: 0.75
            }

            Button {
                id: retryButton
                objectName: "retryButton"
                Layout.alignment: Qt.AlignHCenter
                visible: backend.state === "failed"
                text: qsTr("Try again")
                highlighted: true
                focusPolicy: Qt.NoFocus
                onClicked: backend.start()
                // Material.roundedScale arrived in Qt 6.5 (Ubuntu 24.04 ships
                // 6.4, where assigning it fails the whole file load). Set it
                // dynamically, and again when the theme's rounding changes.
                function applyRounding() {
                    try { retryButton.Material.roundedScale = theme.radius } catch (e) {}
                }
                Component.onCompleted: applyRounding()
                Connections {
                    target: theme
                    function onChanged() { retryButton.applyRounding() }
                }
                contentItem: Label {
                    text: retryButton.text
                    font: retryButton.font
                    color: theme.accentForeground
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                }
            }
        }
    }

    Component {
        id: webViewComponent

        WebEngineView {
            objectName: "webView"
            url: backend.url
        }
    }

    Popup {
        id: help
        objectName: "help"
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 24
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection
            radius: theme.radius
        }

        ColumnLayout {
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true

            Repeater {
                model: [
                    { keys: "Ctrl+R", action: qsTr("Reload the page") },
                    { keys: "F5", action: qsTr("Reload the page") },
                    { keys: "F1", action: qsTr("Show or hide the shortcuts") },
                    { keys: "Ctrl+Q", action: qsTr("Quit") }
                ]
                delegate: RowLayout {
                    required property var modelData
                    spacing: 24

                    Label {
                        Layout.preferredWidth: 96
                        text: modelData.keys
                        color: theme.accent
                        font.bold: true
                    }
                    Label { text: modelData.action }
                }
            }
        }
    }
}
