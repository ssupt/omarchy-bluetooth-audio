#!/usr/bin/env python3
"""Exercise the companion through Omarchy IPC and its Unix-socket protocol."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading

from panel_source import ROOT, panel_block, panel_method, stage_policy_sources


PLUGIN_ID = "ssupt.audio-control"
ADDRESS = "00:11:22:33:44:55"
INSTALLED_BUILD = "1" * 64
RUNNING_BUILD = "2" * 64
OUTPUT = {"direction": "output", "id": 61, "name": "bluez_output.test", "previous": "old"}


class AudioSocket:
    def __init__(self, path, build):
        self.path = path
        self.build = build
        self.capabilities = ["default.compat", "devices.forget"]
        self.requests = []
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(path))
        self.listener.listen(4)
        self.listener.settimeout(0.1)
        self.thread = threading.Thread(target=self.serve)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_error):
        self.listener.close()
        self.thread.join(3)
        self.path.unlink()
        assert not self.thread.is_alive()

    def serve(self):
        while self.listener.fileno() >= 0:
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            connection.settimeout(3)
            with connection, connection.makefile("rb") as reader:
                for line in reader:
                    request = json.loads(line)
                    method, params = request["method"], request["params"]
                    answer = {"version": 1, "id": request["id"]}
                    if method == "hello":
                        answer["result"] = {
                            "name": "omarchy-audio-service", "protocolVersion": 1,
                            "buildId": self.build, "capabilities": self.capabilities,
                        }
                    else:
                        self.requests.append((method, params))
                        if params.get("name") == "no-result":
                            break
                        if params.get("name") == "busy":
                            answer["error"] = {"code": "busy", "outcome": "rejected",
                                               "message": "Audio queue busy"}
                        else:
                            answer["result"] = {"outcome": "applied"}
                    connection.sendall(json.dumps(answer).encode() + b"\n")


BRIDGE_QML = r'''
import QtQuick
import Quickshell
import "runtime" as Plugin

ShellRoot {
  id: harness
  property int phase: 0
  QtObject {
    id: scopedShell
    // Installed Omarchy only exposes a plugin's own service.
    function serviceFor(id) { return id === "ssupt.bluetooth-audio" ? service : null }
  }
  Service {
    id: service
    shell: scopedShell
  }
  Component {
    id: panel
    Item {
      function select() {
        const admitted = Plugin.CompanionAudioBridge.selectDeviceAudio("00:11:22:33:44:55",
          {id: 61, name: "bluez_output.test", previous: "old"},
          {id: 62, name: "bluez_input.test", previous: "old-input"})
        destroy()
        return admitted
      }
    }
  }
  function fail(message) { console.error(message); Qt.exit(1) }
  Component.onCompleted: {
    if (scopedShell.serviceFor("ssupt.audio-control") !== null
        || Plugin.CompanionAudioBridge.disabled || Plugin.CompanionAudioBridge.ready) {
      fail("Startup probe incorrectly treated unknown enablement as disabled or ready")
      return
    }
    service.forgetAudioRoutes("00:11:22:33:44:55")
    if (service.pendingAudioForgets.length !== 1)
      fail("Forget before the companion probe was dropped")
  }
  Timer {
    interval: 30
    running: true
    repeat: true
    onTriggered: {
      if (harness.phase === 0 && Plugin.CompanionAudioBridge.ready
          && service.pendingAudioForgets.length === 0) {
        harness.phase = 1
        if (!panel.createObject(service).select())
          harness.fail("Scoped shell could not select a companion default")
        if (!service.manualAudioBusy || service.selectDeviceAudio("11:22:33:44:55:66",
            {id: 63, name: "concurrent-output", previous: "old"}, null))
          harness.fail("A concurrent audio selection bypassed the shared operation")
      } else if (harness.phase === 1 && !service.manualAudioBusy) {
        if (service.manualAudioError !== "") harness.fail(service.manualAudioError)
        else {
          console.info("PASS: scoped shell uses the live companion socket")
          Qt.quit()
        }
      }
    }
  }
  Timer { interval: 5000; running: true; onTriggered: harness.fail("Companion timeout") }
}
'''


PROFILE_QML = r'''
import QtQuick
import Quickshell
import "Model.js" as Model

ShellRoot {
  id: harness
  Item {
    id: root
    property var bluetoothService: null
    property bool deviceActionBusy: false
    property bool devicePropertyBusy: false
    property bool audioProfileChangeBusy: manualProfileFallback.collecting
    property string audioProfileSetError: ""
    property string fallbackManualProfileError: ""
    property int fallbackManualProfileSequence: 0
    property var pendingAudioProfile: null
    property var unconfirmedAudioProfile: null
    property var policyEngine: policy
    function pendingAction(address) { return "" }
    function audioProfileOptions(address) { return [{value: "headset-head-unit"}, {value: "other"}] }
    function deviceByAddress(address) { return {connected: true} }
    QtObject {
      id: policy
      property var manualSelection: null
      function connectionEpoch(address) { return 7 }
      function noteManualProfileSelection(address, epoch) { manualSelection = {address, epoch} }
    }
    Timer { id: audioProfilePendingTimeout; interval: 4000 }
    Timer { id: audioProfileRefreshTimer; interval: 100 }
    Timer { id: audioProfileSettleTimer; interval: 100 }
    __PROFILE_CODE__
  }
  Component.onCompleted: {
    root.setAudioProfile("00:11:22:33:44:55", "invalid")
    root.setAudioProfile("00:11:22:33:44:55", "headset-head-unit")
    root.setAudioProfile("00:11:22:33:44:55", "other")
    if (!root.audioProfileChangeBusy || !root.pendingAudioProfile) {
      console.error("Service-less profile change was not admitted")
      Qt.exit(1)
    }
  }
  Timer {
    interval: 30; repeat: true; running: true
    onTriggered: if (!root.audioProfileChangeBusy) {
      const selected = root.policyEngine.manualSelection
      if (root.fallbackManualProfileError.indexOf("preference could not be saved") === -1
          || !selected || selected.address !== "00:11:22:33:44:55" || selected.epoch !== 7) {
        console.error("Fallback lost a confirmed manual profile selection or its save error")
        Qt.exit(1)
      } else {
        console.info("PASS: manual audio mode uses supervised fallback without a service")
        Qt.quit()
      }
    }
  }
  Timer { interval: 5000; running: true; onTriggered: Qt.exit(1) }
}
'''


def run_qml(work, env, source, expected):
    qml = work / "Probe.qml"
    qml.write_text(source)
    result = subprocess.run(["quickshell", "-p", str(qml), "--no-color"],
                            env=env, capture_output=True, text=True, timeout=12)
    output = result.stdout + result.stderr
    assert result.returncode == 0 and expected in output, output
    assert not any(error in output for error in ("TypeError:", "ReferenceError:")), output
    print(expected)


def executable(path, content):
    path.write_text(content)
    path.chmod(0o755)


with tempfile.TemporaryDirectory(prefix="bt-bridge-") as temp:
    work = Path(temp)
    config = work / "shell.json"
    bin_dir = work / "bin"
    bin_dir.mkdir()
    runtime = work / "omarchy-audio-control"
    runtime.mkdir()
    plugin = work / ".config" / "omarchy" / "plugins" / PLUGIN_ID
    (plugin / "scripts").mkdir(parents=True)
    (plugin / "manifest.json").write_text(json.dumps({"id": PLUGIN_ID}))
    (plugin / "backend-release.json").write_text(json.dumps({"buildId": INSTALLED_BUILD}))
    executable(bin_dir / "omarchy-shell", """#!/bin/sh
[ "$#" = 2 ] && [ "$1" = shell ] && [ "$2" = listShellConfig ] || exit 1
cat "$BT_SHELL_CONFIG"
""")
    executable(plugin / "scripts" / "audio-app-rules", """#!/bin/sh
printf '%s\n' "$@" >> "$BT_ALIAS_LOG"
""")
    alias_log = work / "aliases"
    profile_log = work / "profile"
    env = dict(os.environ, HOME=temp, XDG_CONFIG_HOME=str(work / "config"), XDG_RUNTIME_DIR=temp,
               XDG_CACHE_HOME=str(work / "cache"), XDG_STATE_HOME=str(work / "state"),
               DBUS_SYSTEM_BUS_ADDRESS=f"unix:path={work / 'absent-bus'}",
               QT_QPA_PLATFORM="offscreen", BT_SHELL_CONFIG=str(config),
               BT_ALIAS_LOG=str(alias_log), BT_PROFILE_LOG=str(profile_log),
               PATH=f"{bin_dir}:{os.environ['PATH']}")
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORMTHEME"):
        env.pop(key, None)

    def configure(**settings):
        config.write_text(json.dumps(settings))

    def bridge(*args):
        result = subprocess.run([ROOT / "scripts/audio-control-bridge", *args],
                                env=env, capture_output=True, text=True, timeout=8, check=True)
        return json.loads(result.stdout)

    old_socket = runtime / f"backend-{RUNNING_BUILD[:24]}.sock"
    with AudioSocket(old_socket, RUNNING_BUILD) as audio:
        configure()
        assert bridge("status")["result"]["enabled"] is False
        configure(disabledPlugins=[PLUGIN_ID], bar={"layout": {"right": [PLUGIN_ID]}})
        assert bridge("devices.forget", json.dumps({"address": ADDRESS}))["error"]["code"] == "disabled"
        assert bridge("set-alias", "bluez_output.test", "Headset")["error"]["code"] == "disabled"
        assert audio.requests == [] and not alias_log.exists()

        configure(plugins=[PLUGIN_ID])
        assert bridge("status")["result"]["enabled"] is False
        configure(plugins=[{"id": PLUGIN_ID}])
        assert bridge("status")["result"]["capabilities"] == audio.capabilities
        assert bridge("set-alias", "bluez_output.test", "Headset")["result"]["outcome"] == "applied"
        assert alias_log.read_text().splitlines() == ["set-alias", "bluez_output.test", "Headset"]

        config.unlink()
        assert bridge("devices.forget", json.dumps({"address": ADDRESS}))["error"]["code"] == "enablement_unknown"
        assert audio.requests == []
        configure(bar={"layout": {"right": [{"id": PLUGIN_ID}]}})
        busy = bridge("default.compat", json.dumps(dict(OUTPUT, name="busy")))["error"]
        assert busy == {"code": "busy", "outcome": "rejected", "message": "Audio queue busy"}
        interrupted = bridge("default.compat", json.dumps(dict(OUTPUT, name="no-result")))["error"]
        assert interrupted["outcome"] == "unknown"

        installed_socket = runtime / f"backend-{INSTALLED_BUILD[:24]}.sock"
        with AudioSocket(installed_socket, INSTALLED_BUILD) as current:
            current.capabilities = ["devices.forget"]
            assert bridge("default.compat", json.dumps(OUTPUT))["error"]["code"] == "unsupported"
            assert current.requests == []
            assert bridge("devices.forget", json.dumps({"address": ADDRESS}))["result"]["outcome"] == "applied"
            assert current.requests == [("devices.forget", {"address": ADDRESS})]
        ambiguous_build = "3" * 64
        with AudioSocket(runtime / f"backend-{ambiguous_build[:24]}.sock", ambiguous_build):
            assert bridge("default.compat", json.dumps(OUTPUT))["error"]["code"] == "not_ready"

        stage_policy_sources(work)
        shutil.copy2(ROOT / "Service.qml", work / "Service.qml")
        shutil.copy2(ROOT / "bin/omarchy-bluetooth-service", bin_dir)
        run_qml(work, env, BRIDGE_QML, "PASS: scoped shell uses the live companion socket")
        assert audio.requests[-3:] == [
            ("devices.forget", {"address": ADDRESS}),
            ("default.compat", OUTPUT),
            ("default.compat", {"direction": "input", "id": 62,
                                "name": "bluez_input.test", "previous": "old-input"}),
        ], audio.requests

    shutil.copy2(ROOT / "scripts/bluetooth-fallback-operation", work / "scripts")
    executable(work / "scripts/bluetooth-audio-profile-set", """#!/bin/sh
printf '%s\n' "$@" >> "$BT_PROFILE_LOG"
sleep .1
exit 2
""")
    profile_code = "\n".join(panel_method(name) for name in (
        "setAudioProfile", "adoptManualProfileOperation", "finishAudioProfileOperation"))
    profile_code += panel_block(r"^  ManualProfileFallback \{.*?^  \}", "manual profile fallback")
    run_qml(work, env, PROFILE_QML.replace("__PROFILE_CODE__", profile_code),
            "PASS: manual audio mode uses supervised fallback without a service")
    assert profile_log.read_text().splitlines() == [ADDRESS, "headset-head-unit"]
