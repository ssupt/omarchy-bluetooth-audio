pragma Singleton
import QtQuick
import Quickshell.Io

Item {
  id: bridge
  property var status: ({})
  property bool checking: false
  readonly property bool enabled: status.enabled === true
  readonly property bool disabled: status.enabled === false
  readonly property bool ready: status.ready === true
  readonly property var capabilities: status.capabilities || []
  readonly property bool manualAudioBusy: selection.busy
  readonly property string manualAudioError: selection.error
  readonly property string script: decodeURIComponent(
    String(Qt.resolvedUrl("scripts/audio-control-bridge")).replace(/^file:\/\//, ""))

  function request(method, params, callback) {
    return run([method, JSON.stringify(params)], callback)
  }

  function selectDeviceAudio(address, output, input) {
    return selection.select(output, input)
  }

  function run(args, callback) {
    var child = command.createObject(bridge, {
      command: [script].concat(args), callback: callback
    })
    child.running = true
    return child
  }

  function refresh() {
    if (checking) return
    checking = true
    run(["status"], function(result, failure) {
      bridge.status = failure ? ({}) : result
      bridge.checking = false
    })
  }

  Timer {
    interval: 5000
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: bridge.refresh()
  }

  ManualAudioSelection {
    id: selection
    transport: bridge
  }

  Component {
    id: command
    Process {
      id: process
      property var callback
      property bool collected: false
      property bool exited: false
      property int exitCode: 0

      function finish() {
        if (!collected || !exited) return
        var reply = null
        try {
          if (exitCode === 0) reply = JSON.parse(output.text)
        } catch (_error) {}
        destroy()
        if (!callback) return
        if (reply && (reply.error || reply.result)) {
          callback(reply.result || null, reply.error || null)
          return
        }
        callback(null, {
          code: "bridge_failed", outcome: "unknown",
          message: "Audio service did not confirm the change"
        })
      }

      stdout: StdioCollector {
        id: output
        onStreamFinished: {
          process.collected = true
          process.finish()
        }
      }
      onExited: function(code) {
        exitCode = code
        exited = true
        finish()
      }
    }
  }
}
