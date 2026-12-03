import QtQuick
import Quickshell.Io

Process {
  id: helper
  readonly property string scripts: decodeURIComponent(
    String(Qt.resolvedUrl("scripts/")).replace(/^file:\/\//, ""))
  property int operationId: 0
  property bool collecting: false
  property bool stderrComplete: false
  property bool exitComplete: false
  property int resultCode: 0
  signal completed(int operationId, var result, var failure)

  function start(operation) {
    stdinEnabled = true
    operationId = operation.id
    collecting = true
    stderrComplete = false
    exitComplete = false
    command = [scripts + "bluetooth-fallback-operation",
      scripts + "bluetooth-audio-profile-set", operation.address, operation.profile]
    running = true
  }

  function finishCollection() {
    if (!collecting || !stderrComplete || !exitComplete) return
    collecting = false
    var message = String(errors.text || "").trim()
    if (resultCode === 0)
      completed(operationId, { outcome: "applied" }, null)
    else if (resultCode === 2)
      completed(operationId, { outcome: "persistence_failed", message: message }, null)
    else {
      var interrupted = resultCode === 130 || resultCode === 131
      completed(operationId, null, {
        outcome: interrupted ? "unknown" : "rejected",
        code: interrupted ? "outcome_unknown" : "helper_failed",
        message: message || "Could not change the Bluetooth audio mode"
      })
    }
  }

  stderr: StdioCollector {
    id: errors
    onStreamFinished: {
      helper.stderrComplete = true
      helper.finishCollection()
    }
  }
  onExited: function(exitCode) {
    resultCode = exitCode
    exitComplete = true
    finishCollection()
  }
}
