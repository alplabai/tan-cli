# SPDX-License-Identifier: Apache-2.0
"""The copied bootstrap facts match the alp-sdk tan is pinned to, and reach pip
as argv elements for an SDK that ships no manifest (tan-cli#1616)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tan.commands.bootstrap_cmd import Log, Runner, VenvBin, Workspace, load_facts, pip_phase

VENDORED = Path(__file__).resolve().parents[3] / "contract" / "fixtures" / "bootstrap" / "manifest.json"
#: Read at import: an autouse fixture scrubs it before the test body runs.
SDK_ROOT = os.environ.get("ALP_SDK_ROOT")


@pytest.mark.skipif(not SDK_ROOT, reason="ALP_SDK_ROOT is not set")
def test_the_vendored_manifest_is_the_pinned_alp_sdks():
    live = json.loads((Path(SDK_ROOT) / "metadata" / "bootstrap.json").read_text(encoding="utf-8"))
    assert json.loads(VENDORED.read_text(encoding="utf-8")) == live


def test_an_sdk_without_a_manifest_installs_the_base_file_and_the_extras(tmp_path, monkeypatch):
    """alp-sdk v0.6.0-v0.13.0 ship no `metadata/bootstrap.json` and pin Zephyr
    v4.4.0, whose `scripts/` has both files. The aggregate one must not be used:
    from Zephyr v4.5.0 it needs a C compiler (alp-sdk#3188)."""
    sdk = tmp_path / "alp-sdk"
    sdk.mkdir()
    scripts = tmp_path / "zephyr" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("requirements.txt", "requirements-base.txt"):
        (scripts / name).write_text("pyyaml\n", encoding="utf-8")
    facts = load_facts(str(sdk))
    assert not facts.from_manifest
    ws = Workspace(is_windows=False, facts=facts, repo_root=sdk, workspace_dir=tmp_path,
                   venv_dir=tmp_path / ".venv")
    seen: list[list[str]] = []
    monkeypatch.setattr(Runner, "run", lambda self, argv, **_: seen.append(list(argv)))
    pip_phase(ws, VenvBin(tmp_path / "python", tmp_path / "west", "bin"),
              Log(json_mode=True), Runner(json=True), "linux")
    requirements, extras, _editable = seen
    assert requirements[-2:] == ["-r", str(scripts / "requirements-base.txt")]
    # One argv element each and unquoted: no shell is involved.
    assert extras[-6:] == [
        "jsonschema", "imgtool", "ply>=3.10", "natsort", "junitparser>=3.0.0", "pytest>=9.0.3",
    ]
