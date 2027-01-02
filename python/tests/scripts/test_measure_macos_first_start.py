# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1506: the first-start measurement counts and times the right thing.

A shell script stands in for `tan`: it needs one of its three "libraries".
"""

from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "measure_macos_first_start.py"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the script is for macOS")

NEEDS_A = '#!/bin/sh\n[ -f "$(dirname "$0")/_internal/a.so" ] || exit 3\necho "tan 1.2.3"\n'


def _measure(tmp_path: Path, program: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    tree = tmp_path / "tan"
    (tree / "_internal").mkdir(parents=True)
    (tree / "tan").write_text(program, encoding="utf-8")
    (tree / "tan").chmod(0o755)
    for name in ("a.so", "b.so", "c.so"):
        (tree / "_internal" / name).write_bytes(b"\x7fELF" + b"\0" * 12)
    (tree / "_internal" / "data.txt").write_text("no library", encoding="utf-8")
    archive = tmp_path / "tan.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tree, arcname="tan")
    out = tmp_path / "out.json"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--archive", str(archive), "--json", str(out),
         "--copies", "2", "--later", "1", "--timeout", "20"],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    return proc, json.loads(out.read_text(encoding="utf-8"))


def test_only_libraries_that_the_start_does_not_need_are_removed(tmp_path):
    proc, document = _measure(tmp_path, NEEDS_A)

    assert proc.returncode == 0, proc.stderr
    assert document["removable"] == ["_internal/b.so", "_internal/c.so"]
    plain = [row for row in document["results"] if not row["quarantine"]]
    assert [(r["phase"], r["libraries"], r["samples"][0]["natives"]) for r in plain] == [
        (1, "all", 3),
        (2, "all", 3),
        (2, "half removed", 2),
        (2, "only needed ones", 1),
    ]
    for row in plain:
        assert [s["first"]["end"] for s in row["samples"]] == ["ok", "ok"]
        assert [len(s["later"]) for s in row["samples"]] == [1, 1]


def test_a_program_that_never_starts_is_no_measurement(tmp_path):
    proc, document = _measure(tmp_path, "#!/bin/sh\nexit 9\n")

    assert proc.returncode == 1
    assert "nothing was measured" in proc.stderr
    assert document["results"][0]["samples"][0]["first"]["end"] == "exit 9"
