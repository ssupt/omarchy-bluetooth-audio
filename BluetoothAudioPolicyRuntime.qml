pragma Singleton
import QtQuick
import Quickshell.Bluetooth

// The shell owns the policy queue. Panels supply a live view of the graph,
// while the Bluetooth backend only supplies one way to change profiles.
Item {
  id: root

  readonly property alias engine: policy
  property var panels: []
  readonly property var controller: panels.length > 0 ? panels[0] : null
  readonly property var devices: Bluetooth.devices ? Bluetooth.devices.values : []

  function registerPanel(panel) {
    if (panels.indexOf(panel) === -1) panels = panels.concat([panel])
  }

  function unregisterPanel(panel) {
    panels = panels.filter(function(item) { return item && item !== panel })
  }

  function finishProfileSwitch(key, operationId, result, failure) {
    var outcome = failure ? String(failure.outcome || "unknown")
      : String(result && result.outcome || "unknown")
    var exitCode = outcome === "applied" ? 0
      : outcome === "persistence_failed" ? 2 : 1
    if (operationId === policy.activeProfileSwitchId
        && exitCode === 2 && controller && controller.audioPreferencesError === "")
      controller.audioPreferenceWriteError =
        "Audio mode is active, but its preference could not be saved"
    policy.finishProfileSwitch(key, exitCode, operationId, outcome)
  }

  onDevicesChanged: policy.observeDevices(devices)
  Component.onCompleted: policy.initializeDevices(devices)

  Instantiator {
    model: root.devices
    delegate: Connections {
      required property var modelData
      target: modelData
      function onConnectedChanged() { policy.observeDevices(root.devices) }
    }
  }

  BluetoothAudioPolicyEngine {
    id: policy
    controller: root.controller
    preferencesReady: Boolean(root.controller && root.controller.audioPreferencesReady)
    automaticRetries: Boolean(root.controller)
    onRefreshRequested: if (controller) controller.refreshAudioProfiles()
    onProfileSwitchRequested: function(key, address, profile, operationId) {
      var service = controller ? controller.bluetoothService : null
      if (service && service.ready && !service.destroying) {
        service.request("profile.set", { address: address, profile: profile },
          function(result, failure) {
            root.finishProfileSwitch(key, operationId, result, failure)
          })
        return
      }

      fallbackProfile.key = key
      fallbackProfile.start({ id: operationId, address: address, profile: profile })
    }
  }

  ManualProfileFallback {
    id: fallbackProfile
    property string key: ""
    onCompleted: function(operationId, result, failure) {
      root.finishProfileSwitch(key, operationId, result, failure)
    }
  }
}
