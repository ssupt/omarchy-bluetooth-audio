"""Extract production Panel QML for the offscreen fixtures."""
from pathlib import Path
import re

PANEL = (Path(__file__).resolve().parents[1] / "Panel.qml").read_text()


def panel_block(pattern, label):
    match = re.search(pattern, PANEL, re.M | re.S)
    assert match, f"Missing Panel.qml block: {label}"
    return match.group(0)


def panel_method(name):
    return panel_block(r"^  function " + re.escape(name) + r"\(.*?^  \}", name)
