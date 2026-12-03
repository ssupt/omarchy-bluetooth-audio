import QtQuick
import Quickshell
import "runtime" as Runtime

ShellRoot {
  id: harness

  readonly property var runtime: Runtime.BluetoothAudioPolicyRuntime
  readonly property var engine: runtime.engine
  readonly property var headset: ({ id: 21, name: "bluez_output.headset" })
  readonly property var speakers: ({ id: 31, name: "alsa_output.speakers" })
  property var liveSink: speakers
  property var service: backend
  property var firstPanel
  property var nextPanel
  property var reply
  property int requests: 0

  function check(condition, message) {
    if (condition) return true
    console.error(message)
    Qt.exit(1)
    return false
  }

  QtObject {
    id: device
    property string address: "00:11:22:33:44:55"
    property bool connected: false
  }

  QtObject {
    id: backend
    property bool ready: false
    readonly property var policyEngine: harness.engine
  }

  Component {
    id: mirror
    Item {
      id: panel
      readonly property var bluetoothService: harness.service
      readonly property var devices: [device]
      readonly property var defaultAudioSink: harness.liveSink
      readonly property bool audioPreferencesReady: true
      readonly property var audioPreferences: ({
        bluetoothAudioPolicies: { "001122334455": "output" }
      })
      function refreshAudioProfiles() {}
      function bluetoothAudioSink(_device) { return harness.headset }
      function setDefaultAudioSink(_node, callback) {
        harness.requests++
        harness.reply = callback
        return true
      }

      Component.onCompleted: harness.runtime.registerPanel(panel)
      Component.onDestruction: harness.runtime.unregisterPanel(panel)
    }
  }

  Component.onCompleted: Qt.callLater(function() {
    engine.automaticRetries = false
    firstPanel = mirror.createObject(harness)
    nextPanel = mirror.createObject(harness)
    runtime.devices = [device]
    device.connected = true
    engine.applyPending()
    if (!check(requests === 1 && engine.hasPending, "Connection during outage did not start routing")) return

    liveSink = headset
    reply({ outcome: "applied" }, null)
    engine.applyPending()
    if (!check(!engine.hasPending, "Routing during outage did not settle")) return
    liveSink = speakers
    backend.ready = true
    engine.applyPending()
    if (!check(requests === 1 && liveSink === speakers, "Backend recovery replayed routing")) return

    service = null
    device.connected = false
    device.connected = true
    engine.applyPending()
    if (!check(requests === 2 && engine.hasPending, "Reconnect without service did not start routing")) return

    firstPanel.destroy()
    handoff.start()
  })

  Timer {
    id: handoff
    interval: 30
    onTriggered: {
      if (!harness.check(harness.runtime.controller === harness.nextPanel,
          "Policy controller did not hand off to the surviving monitor")) return
      if (!harness.check(harness.engine.hasPending && harness.requests === 2,
          "Handoff discarded or replayed the in-flight default request")) return
      harness.liveSink = harness.headset
      harness.liveSink = harness.speakers
      harness.reply({ outcome: "applied" }, null)
      harness.engine.applyPending()
      if (!harness.check(!harness.engine.hasPending && harness.requests === 2,
          "Late reply failed to settle the request or replayed an applied default")) return

      harness.reply(null, { outcome: "unknown", message: "Duplicate reply" })
      if (!harness.check(harness.engine.defaultError === "" && harness.liveSink === harness.speakers,
          "A retired reply disrupted the connection or the user's route")) return

      console.info("PASS: connect policy ownership survives backend recovery and monitor handoff")
      Qt.quit()
    }
  }

  Timer { interval: 3000; running: true; onTriggered: Qt.exit(1) }
}
