# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1645, end to end: the issue's own command -- a `--no-west --no-pip`
bootstrap that relocates the checkout -- over an existing `~/.alp/sdk-default`."""

from __future__ import annotations

import json

from tests.commands.test_bootstrap_command import (
    PRESENT_TOOL,
    codes,
    envelope,
    make_sdk,
    run_tan,
)


def _relocating_run(tmp_path, previous: bytes | None):
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    (sdk.parent / "unrelated.txt").write_text("x", encoding="utf-8")
    home_alp = tmp_path / "fake-home" / ".alp"
    home_alp.mkdir(parents=True, exist_ok=True)
    if previous is not None:
        (home_alp / "sdk-default").write_bytes(previous)
    proc = run_tan(
        "bootstrap", "--no-west", "--no-pip", "--format", "json",
        "--sdk-root", str(sdk), cwd=sdk.parent,
    )
    return sdk, home_alp, envelope(proc), proc


def test_no_west_relocation_keeps_a_different_default_and_reports_it(tmp_path):
    other = tmp_path / "elsewhere" / "alp-sdk"
    previous = (json.dumps({"sdkPath": str(other), "updatedAt": "2026-01-01T00:00:00Z"}) + "\n").encode()
    sdk, home_alp, env, proc = _relocating_run(tmp_path, previous)

    assert proc.returncode == 0
    assert "bootstrap.workspace-relocated" in codes(env)
    assert (home_alp / "sdk-default").read_bytes() == previous
    kept = [i for i in env["issues"] if i["code"] == "bootstrap.global-default-kept"]
    assert len(kept) == 1 and kept[0]["severity"] == "warning"
    new_sdk = sdk.parent / "alp-workspace" / sdk.name
    assert str(other) in kept[0]["message"]
    assert new_sdk.name in kept[0]["message"] and "alp-workspace" in kept[0]["message"]
    relocated = next(i["message"] for i in env["issues"] if i["code"] == "bootstrap.workspace-relocated")
    assert "set it as your default SDK" not in relocated
    assert "--no-west" in relocated
    # The project itself still resolves the moved checkout through its registry entry.
    registry = json.loads((home_alp / "sdk-defaults.json").read_text(encoding="utf-8"))
    assert any(
        entry["sdkPath"] == str(new_sdk).replace("\\", "/") for entry in registry.values()
    )


def test_no_west_relocation_still_writes_a_first_default(tmp_path):
    sdk, home_alp, env, proc = _relocating_run(tmp_path, None)

    assert proc.returncode == 0
    pointer = json.loads((home_alp / "sdk-default").read_text(encoding="utf-8"))
    assert pointer["sdkPath"].replace("\\", "/").endswith("alp-workspace/" + sdk.name)
    assert "bootstrap.global-default-kept" not in codes(env)
    assert "bootstrap.global-default-replaced" not in codes(env)
