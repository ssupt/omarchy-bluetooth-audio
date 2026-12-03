#!/usr/bin/env python3
"""Exercise preference document and size limits with isolated stores."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
LIMIT = 1024 * 1024


with tempfile.TemporaryDirectory() as directory:
    shared = Path(directory) / "shared.json"
    overrides = Path(directory) / "policies.json"
    env = dict(os.environ, OMARCHY_AUDIO_PREFERENCES_FILE=str(shared),
               OMARCHY_BLUETOOTH_AUDIO_POLICIES_FILE=str(overrides))

    def run(*args, success=True, **overrides):
        result = subprocess.run([ROOT / "scripts/audio-preferences", *args], env=dict(env, **overrides),
                                text=True, capture_output=True, timeout=30)
        assert (result.returncode == 0) == success, (args, result.stderr)
        return result.stdout

    for store, args in ((shared, ("set-default", "output", "sink")),
                        (overrides, ("set-policy", "001122334455", "manual"))):
        invalid_documents = (
            b'{"version":2}\n{"version":1}',
            b'{} {}',
            b' \n',
            b'{"extension":NaN}',
            b'{"extension":Infinity}',
            b'{"extension":01}',
            b'{"extension":+1}',
            b'{"extension":"\xff"}',
        )
        for invalid in invalid_documents:
            store.write_bytes(invalid)
            assert not run("show", success=False)
            run(*args, success=False)
            assert store.read_bytes() == invalid
        store.unlink()

    policies = {f"{i:012x}": "output" for i in range(6500)}
    shared.write_text(json.dumps({"extension": "x" * 150000, "bluetoothAudioPolicies": policies}))
    zero = "000000000000"
    run("set-policy", zero, "manual")
    run("migrate-policies")
    assert overrides.stat().st_size > 131072
    expected = dict(policies)
    expected.pop(zero)
    shown = json.loads(run("show"))
    assert shown["bluetoothAudioPolicies"] == expected
    assert shown["extension"] == "x" * 150000
    assert json.loads(overrides.read_text())["bluetoothAudioPolicies"] == {**expected, zero: "manual"}

    # A compact, already normalized store exactly at the limit is readable.
    # Growing it by one byte must leave the previous version intact.
    shared.unlink()
    overrides.unlink()
    run("set-default", "output", "a")
    state = json.loads(shared.read_text())
    state["extension"] = ""
    def compact(value):
        return json.dumps(value, separators=(",", ":")) + "\n"

    state["extension"] = "x" * (LIMIT - len(compact(state)))
    shared.write_text(compact(state))
    run("set-default", "output", "b")
    before = shared.read_bytes()
    assert len(before) == LIMIT
    run("set-default", "output", "bb", success=False)
    assert shared.read_bytes() == before and json.loads(run("show"))["defaults"]["output"] == "b"

    root = Path(directory)
    original, replacement, active = (root / name for name in ("original", "replacement", "active"))
    original.mkdir()
    replacement.mkdir()
    active.symlink_to(original, target_is_directory=True)
    active_store = active / "preferences.json"
    original_store = original / active_store.name
    replacement_store = replacement / active_store.name
    run("set-default", "output", "sink", success=False,
        OMARCHY_AUDIO_PREFERENCES_FILE=str(active_store),
        OMARCHY_BLUETOOTH_AUDIO_POLICIES_FILE=str(original_store))
    assert not original_store.exists()

    tools = root / "tools"
    tools.mkdir()
    flock = tools / "flock"
    flock.write_text("""#!/bin/bash
if [[ $(readlink -- "/proc/$$/fd/${!#}") == "$TEST_ORIGINAL_LOCK" ]]; then
    ln -sfn -- "$TEST_REPLACEMENT" "$TEST_ACTIVE"
fi
exec "$TEST_FLOCK" "$@"
""")
    flock.chmod(0o700)
    retarget_env = dict(
        PATH=str(tools) + os.pathsep + os.environ["PATH"],
        TEST_FLOCK=shutil.which("flock"),
        TEST_ORIGINAL_LOCK=str(original_store) + ".lock",
        TEST_REPLACEMENT=str(replacement),
        TEST_ACTIVE=str(active),
        OMARCHY_AUDIO_PREFERENCES_FILE=str(active_store),
    )
    original_store.write_text('{"bluetoothAudioPolicies":{"001122334455":"output"}}')
    replacement_content = '{"defaults":{"output":"replacement"},"bluetoothAudioPolicies":{"112233445566":"output-mic"}}'
    replacement_store.write_text(replacement_content)
    run("set-default", "output", "original", **retarget_env)
    assert active.resolve() == replacement
    assert json.loads(original_store.read_text())["defaults"]["output"] == "original"
    assert replacement_store.read_text() == replacement_content

    active.unlink()
    active.symlink_to(original, target_is_directory=True)
    run("migrate-policies", **retarget_env)
    assert active.resolve() == replacement
    assert json.loads(overrides.read_text())["bluetoothAudioPolicies"] == {"001122334455": "output"}

    fresh_store = root / "fresh" / "nested" / "preferences.json"
    fresh_env = dict(
        OMARCHY_AUDIO_PREFERENCES_FILE=str(fresh_store),
        OMARCHY_BLUETOOTH_AUDIO_POLICIES_FILE=str(fresh_store.with_name("overrides.json")),
    )
    run("migrate-policies", **fresh_env)
    assert not (root / "fresh").exists()
    run("set-default", "output", "fresh", **fresh_env)
    assert fresh_store.stat().st_mode & 0o777 == 0o600

    leaf = root / "leaf.json"
    leaf.symlink_to(fresh_store)
    leaf_env = dict(fresh_env, OMARCHY_AUDIO_PREFERENCES_FILE=str(leaf))
    assert json.loads(run("show", **leaf_env))["defaults"]["output"] == "fresh"
    run("set-default", "output", "leaf", **leaf_env)
    assert not leaf.is_symlink() and json.loads(leaf.read_text())["defaults"]["output"] == "leaf"
    assert json.loads(fresh_store.read_text())["defaults"]["output"] == "fresh"

print("PASS: preferences enforce atomic byte limits and keep edits on the locked store")
