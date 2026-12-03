"""Extract production Panel QML for the offscreen fixtures."""
from pathlib import Path
import re
import shutil

ROOT = Path(__file__).resolve().parents[1]
PANEL = (ROOT / "Panel.qml").read_text()


def stage_policy_sources(work, *, fake_devices=False):
    for name in ("BluetoothAudioPolicyEngine.qml", "BluetoothAudioPolicyRuntime.qml",
                 "CompanionAudioBridge.qml", "ManualAudioSelection.qml",
                 "ManualProfileFallback.qml", "Model.js"):
        shutil.copy2(ROOT / name, work / name)
    shutil.copytree(ROOT / "runtime", work / "runtime")
    (work / "scripts").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "scripts/audio-control-bridge", work / "scripts")
    if fake_devices:
        runtime = work / "BluetoothAudioPolicyRuntime.qml"
        source = runtime.read_text()
        binding = "readonly property var devices: Bluetooth.devices ? Bluetooth.devices.values : []"
        assert binding in source
        runtime.write_text(source.replace(binding, "property var devices: []"))


def panel_block(pattern, label):
    match = re.search(pattern, PANEL, re.M | re.S)
    assert match, f"Missing Panel.qml block: {label}"
    return match.group(0)


def panel_method(name):
    return panel_block(r"^  function " + re.escape(name) + r"\(.*?^  \}", name)
