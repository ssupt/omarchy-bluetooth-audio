import QtQuick

QtObject {
  id: selection
  required property var transport
  property var operation: null
  property int sequence: 0
  property string error: ""
  readonly property bool busy: operation !== null

  function select(output, input) {
    if (busy) return false
    var audio = transport
    if (!audio || audio.disabled) {
      error = "Audio service is unavailable"
      return false
    }
    if (!output || !output.name || !Number.isInteger(output.id)) {
      error = "Bluetooth output is unavailable"
      return false
    }
    if (input && (!input.name || !Number.isInteger(input.id))) {
      error = "Bluetooth microphone is unavailable"
      return false
    }
    operation = {
      id: ++sequence, stage: "output",
      output: output, input: input, unsaved: []
    }
    error = ""
    sendManualAudioDefault(operation, "output")
    return true
  }

  function sendManualAudioDefault(operation, direction) {
    var target = direction === "output" ? operation.output : operation.input
    transport.request("default.compat", {
      direction: direction, id: target.id, name: target.name,
      previous: target.previous
    }, function(result, failure) {
      selection.finishManualAudioDefault(operation.id, direction, result, failure)
    })
  }

  function finishManualAudioDefault(id, direction, result, failure) {
    var current = operation
    if (!current || current.id !== id || current.stage !== direction) return
    var outcome = String(result && result.outcome || "")
    if (failure || (outcome !== "applied" && outcome !== "persistence_failed")) {
      var detail = String(failure && failure.message || "Audio service did not confirm the change")
      var uncertain = failure && failure.outcome === "unknown"
      if (direction === "output") {
        error = (uncertain ? "Bluetooth output may have changed: "
          : "Could not select Bluetooth output: ") + detail
      } else {
        error = "Bluetooth output changed, but the microphone "
          + (uncertain ? "result is unknown: " : "could not be selected: ") + detail
        if (current.unsaved.length > 0)
          error += "; output preference could not be saved"
      }
      operation = null
      return
    }
    var unsaved = current.unsaved.slice()
    if (outcome === "persistence_failed") unsaved.push(direction)
    if (direction === "output" && current.input) {
      var next = Object.assign({}, current, { stage: "input", unsaved: unsaved })
      operation = next
      sendManualAudioDefault(next, "input")
      return
    }
    operation = null
    if (unsaved.length > 0)
      error = "Bluetooth audio is active, but the " + unsaved.join(" and ")
        + " preference could not be saved"
  }
}
