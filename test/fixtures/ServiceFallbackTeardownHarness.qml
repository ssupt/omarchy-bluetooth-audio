import QtQuick
import Quickshell
import Quickshell.Io

ShellRoot {
  id: harness
  readonly property string address: "00:11:22:33:44:55"
  readonly property string operation: Quickshell.env("BT_TEST_OPERATION")
  property var service: null
  property bool started: false

  Component { id: serviceComponent; Service {} }
  Component.onCompleted: {
    service = serviceComponent.createObject(harness)
    var admitted = operation === "connect"
      ? service.chooseDeviceConnection("connect", address, "")
      : service.setManualAudioProfile(address, "headset")
    if (!admitted || service.ready) Qt.exit(1)
  }

  FileView {
    id: log
    path: Quickshell.env("BT_TEST_LOG")
    blockAllReads: true
    printErrors: false
  }
  Timer {
    interval: 25
    repeat: true
    running: true
    onTriggered: {
      log.reload()
      var events = log.text().trim().split("\n")
      if (!harness.started && events[0] === "start") {
        harness.started = true
        harness.service.destroy()
        return
      }
      if (harness.started && harness.service === null && events.includes("cleanup-end")) {
        running = false
        completionDelay.start()
      }
    }
  }
  Timer {
    id: completionDelay
    interval: 600
    onTriggered: {
      console.info("PASS: fallback " + harness.operation + " cleanup survives service destruction")
      Qt.quit()
    }
  }
  Timer {
    interval: 4000
    running: true
    onTriggered: {
      console.error("Fallback " + harness.operation + " did not finish teardown: " + log.text())
      Qt.exit(1)
    }
  }
}
