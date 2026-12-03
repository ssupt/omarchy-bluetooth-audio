#!/usr/bin/env python3
"""Verify audio restoration and mutation ordering across shell/backend restarts."""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from panel_source import panel_block, panel_method

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
BACKEND = [ROOT / "bin/omarchy-bluetooth-service", "--stdio"]
ADDRESS = "00:11:22:33:44:55"
DEVICE = "/org/bluez/hci0/dev_00_11_22_33_44_55"
PROFILE = "headset-head-unit-msbc"


def frame(method, **params):
    return json.dumps(dict(id="1", version=1, method=method, params=params)) + "\n"


def wait_for_profile(state, expected):
    deadline = time.monotonic() + 10
    while state.read_text().strip() != expected:
        assert time.monotonic() < deadline, f"Card did not switch to {expected}"
        time.sleep(.01)


def wait_for_interruption_point(work, during_rollback):
    if not during_rollback:
        wait_for_profile(work / "profile", "new")
        return

    rollback_write = "set-card-profile bluez_card.00_11_22_33_44_55 a2dp-sink-aac"
    mutations = work / "mutations"
    deadline = time.monotonic() + 10
    while not mutations.exists() or rollback_write not in mutations.read_text().splitlines():
        assert time.monotonic() < deadline, "Card did not start rolling back the failed switch"
        time.sleep(.01)
    wait_for_profile(work / "profile", "old")
    assert "set-sink-input-mute 300 false" not in mutations.read_text().splitlines()


def run_panel_property(work, env):
    probe = work / "Property.qml"
    probe.write_text('''import QtQuick
import Quickshell
import Quickshell.Io
ShellRoot {
  id: root
  property string devicePropertyStderr: ""
  function pluginScript(name) { return Quickshell.env("TEST_SCRIPTS") + "/" + name }
  function finishDeviceProperty(id, code, message) {
    if (code !== 0) console.error(message)
    Qt.exit(code)
  }
  __COMMAND__
  __PROCESS__
  Component.onCompleted: {
    devicePropertyProc.command = devicePropertyCommand("blocked", "__DEVICE__", true)
    devicePropertyProc.prepare()
    devicePropertyProc.running = true
  }
}
'''.replace("__DEVICE__", DEVICE)
    .replace("__COMMAND__", panel_method("devicePropertyCommand"))
    .replace("__PROCESS__", panel_block(r"^  Process \{\n    id: devicePropertyProc\n.*?^  \}",
                                        "devicePropertyProc")))
    subprocess.run(["quickshell", "-p", probe, "--no-color"], env=env, check=True, timeout=15)


def test_environment(work, during_rollback):
    env = dict(os.environ, XDG_RUNTIME_DIR=str(work), XDG_CONFIG_HOME=str(work / "config"),
               XDG_CACHE_HOME=str(work / "cache"), XDG_STATE_HOME=str(work / "state"),
               QT_QPA_PLATFORM="offscreen", DBUS_SYSTEM_BUS_ADDRESS=f"unix:path={work}/absent",
               PATH=str(ROOT / "test/mocks") + ":" + os.environ["PATH"], TEST_SCRIPTS=str(SCRIPTS),
               AUDIO_CONTROL_CARD_FIXTURE=str(ROOT / "test/fixtures/cards.json"),
               AUDIO_CONTROL_PROFILE_STATE=str(work / "profile"), AUDIO_CONTROL_PROFILE_LOG=str(work / "mutations"),
               OMARCHY_AUDIO_PREFERENCES_FILE=str(work / "preferences.json"),
               AUDIO_CONTROL_PROFILE_CARD_INDEX="20", AUDIO_CONTROL_PROFILE_READ_DELAY=".25",
               AUDIO_CONTROL_PROFILE_ROLLBACK_SOURCE_READ_FAIL="1")
    if during_rollback:
        env.update(AUDIO_CONTROL_PROFILE_FAIL_ONCE_COMMAND="set-source-volume",
                   AUDIO_CONTROL_PROFILE_FAIL_ONCE_STATE=str(work / "profile-failure"))
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORMTHEME"):
        env.pop(key, None)

    return env


def assert_restored_before(work, expected_write):
    writes = (work / "mutations").read_text().splitlines()
    assert "set-sink-input-mute 300 true" in writes and "set-sink-mute 100 false" in writes, writes
    assert writes[-2:] == ["set-sink-input-mute 300 false", expected_write], writes


def backend_to_panel(work, env, during_rollback):
    env["BLUETOOTH_PROPERTY_LOG"] = str(work / "mutations")
    with subprocess.Popen(BACKEND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, env=env) as backend:
        backend.stdin.write(frame("profile.set", address=ADDRESS, profile=PROFILE))
        backend.stdin.flush()
        wait_for_interruption_point(work, during_rollback)
        backend.kill()  # Closes the helper's stderr reader while the card is muted.
        backend.wait(timeout=5)
    try:
        wait_for_profile(work / "profile", "old")
        run_panel_property(work, env)
    finally:
        # The orphaned helper owns this lock through its last restore command.
        audio_lock = work / f"omarchy-audio-mutation-{os.getuid()}.lock"
        subprocess.run(["flock", "-w", "10", audio_lock, "true"], check=True)
    assert_restored_before(work, f"set-property org.bluez {DEVICE} org.bluez.Device1 Blocked b true")
    stage = "rollback" if during_rollback else "profile switch"
    print(f"PASS: backend killed during {stage} before fallback property write")


def fallback_to_backend(work, env, during_rollback):
    env["BLUETOOTH_ACTION_LOG"] = str(work / "mutations")
    command = [SCRIPTS / "bluetooth-fallback-operation", SCRIPTS / "bluetooth-audio-profile-set",
               ADDRESS, PROFILE]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as fallback:
        wait_for_interruption_point(work, during_rollback)
        fallback.stdin.close()  # Quickshell fallback teardown.
        wait_for_profile(work / "profile", "old")
        disconnect = frame("device.action", action="disconnect", address=ADDRESS, path=DEVICE)
        reply = subprocess.run(BACKEND, input=disconnect, text=True, capture_output=True,
                               env=env, check=True, timeout=15)
        assert json.loads(reply.stdout)["result"]["outcome"] == "applied", reply
        assert fallback.wait(timeout=10) == 130
    assert_restored_before(work, f"call org.bluez {DEVICE} org.bluez.Device1 Disconnect")
    stage = "rollback" if during_rollback else "profile switch"
    print(f"PASS: fallback cancelled during {stage} before backend disconnect")


def backend_shutdown_with_slow_rollback(work, env):
    env.update(AUDIO_CONTROL_PROFILE_ROLLBACK_DELAY=".8",
               BLUETOOTH_ACTION_LOG=str(work / "mutations"))
    audio_lock = work / f"omarchy-audio-mutation-{os.getuid()}.lock"
    with subprocess.Popen(BACKEND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, env=env) as backend:
        backend.stdin.write(frame("profile.set", address=ADDRESS, profile=PROFILE))
        backend.stdin.flush()
        wait_for_profile(work / "profile", "new")
        backend.terminate()
        assert backend.wait(timeout=9) == 0
    try:
        service_lock = work / f"omarchy-bluetooth-service-{os.geteuid()}.lock"
        with service_lock.open("a+") as contender:
            try:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("slow rollback lost the service mutation lock")
        disconnect = frame("device.action", action="disconnect", address=ADDRESS, path=DEVICE)
        reply = subprocess.run(BACKEND, input=disconnect, text=True, capture_output=True,
                               env=env, check=True, timeout=16)
        assert json.loads(reply.stdout)["result"]["outcome"] == "applied", reply
    finally:
        subprocess.run(["flock", "-w", "16", audio_lock, "true"], check=True)
    assert_restored_before(work, f"call org.bluez {DEVICE} org.bluez.Device1 Disconnect")
    print("PASS: graceful shutdown hands off slow audio rollback before backend disconnect")


def fail_profile_switch(work, env):
    transition = subprocess.run([SCRIPTS / "bluetooth-audio-profile-set", ADDRESS, PROFILE],
                                env=env, text=True, capture_output=True, timeout=15)
    assert transition.returncode != 0, transition
    assert (work / "profile").read_text().strip() == "old"
    assert not (work / "preferences.json").exists(), transition
    return (work / "mutations").read_text().splitlines(), transition.stderr


def replaced_microphone(work, env, after_write):
    env.update(AUDIO_CONTROL_PROFILE_REUSE_SOURCE_AFTER=after_write,
               AUDIO_CONTROL_PROFILE_OLD_SOURCE_UNMUTED="1",
               AUDIO_CONTROL_PROFILE_NEW_SOURCE_UNMUTED="1",
               AUDIO_CONTROL_PROFILE_ROLLBACK_SOURCE_READ_FAIL="0")
    writes, error = fail_profile_switch(work, env)
    rollback = writes.index("set-card-profile bluez_card.00_11_22_33_44_55 a2dp-sink-aac")
    assert "Could not restore the new audio input state" in error, error
    assert not any(write.startswith("set-source-mute ") and write.endswith(" false")
                   for write in writes[:rollback]), writes
    expected_volumes = ["set-source-volume bluez_input.example 36%"] \
        if after_write == "set-source-volume" else []
    assert [write for write in writes[:rollback] if write.startswith("set-source-volume ")] \
        == expected_volumes, writes
    assert "set-source-mute bluez_input.example false" in writes[rollback:], writes
    print(f"PASS: replacing the microphone after {after_write} prevents stale writes")


def failed_stream_inventory_during_cleanup(work, env):
    env.update(AUDIO_CONTROL_PROFILE_OLD_SOURCE_UNMUTED="1",
               AUDIO_CONTROL_PROFILE_LOSE_STREAM_INVENTORY="1",
               AUDIO_CONTROL_PROFILE_FAIL_ONCE_COMMAND="set-sink-input-mute",
               AUDIO_CONTROL_PROFILE_FAIL_ONCE_STATE=str(work / "profile-failure"))
    writes, error = fail_profile_switch(work, env)
    assert "Could not mute the current audio streams" in error, error
    assert "The previous audio stream state could not be fully restored" in error, error
    assert writes == ["set-sink-mute 100 true", "set-source-mute 200 true",
                      "set-sink-input-mute 300 true", "set-sink-mute 100 false",
                      "set-source-mute bluez_input.example false"], writes
    print("PASS: pre-switch cleanup restores endpoints when stream inventory fails")


for during_rollback in (False, True):
    for scenario in (backend_to_panel, fallback_to_backend):
        with tempfile.TemporaryDirectory(prefix="bluetooth-rollback-") as directory:
            work = Path(directory)
            (work / "profile").write_text("old\n")
            scenario(work, test_environment(work, during_rollback), during_rollback)

for after_write in ("set-sink-volume", "set-source-volume"):
    with tempfile.TemporaryDirectory(prefix="bluetooth-hotplug-") as directory:
        work = Path(directory)
        (work / "profile").write_text("old\n")
        replaced_microphone(work, test_environment(work, False), after_write)

for scenario in (failed_stream_inventory_during_cleanup, backend_shutdown_with_slow_rollback):
    with tempfile.TemporaryDirectory(prefix="bluetooth-rollback-") as directory:
        work = Path(directory)
        (work / "profile").write_text("old\n")
        scenario(work, test_environment(work, False))
