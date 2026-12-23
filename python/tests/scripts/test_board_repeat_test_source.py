# SPDX-License-Identifier: Apache-2.0
"""Which `tan` source `python/scripts/board_repeat_test.py` says it tested (tan-cli#1693)."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.scripts.test_board_repeat_test import _args, _bench

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "board_repeat_test.py"
_spec = importlib.util.spec_from_file_location("board_repeat_test_source", _SCRIPT)
assert _spec and _spec.loader
brt = importlib.util.module_from_spec(_spec)
sys.modules["board_repeat_test_source"] = brt
_spec.loader.exec_module(brt)


@pytest.fixture
def source(tmp_path):
    """A Python with a `tan` program beside it, and a checkout that holds the package."""
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(tmp_path / "repo")]
    package = tmp_path / "repo" / "python" / "tan"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package.parent / "pyproject.toml").write_text("")
    (package.parent / ".gitignore").write_text("__pycache__/\n")
    for command in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *command], check=True, timeout=60)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, timeout=60, capture_output=True,
                          text=True).stdout.strip()
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
    if os.name == "nt":
        tan = venv / "Scripts" / "tan.exe"
        tan.write_bytes(b"")
    else:
        tan = venv / "bin" / "tan"
        tan.write_text(f"#!{venv}/bin/python\n")
    return tan, package, head


def test_the_summary_names_the_commit_of_a_source_install(source, monkeypatch):
    tan, package, head = source
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    text = brt.tan_source(str(tan))
    assert text == f"an install from source, not the released file; commit {head}"
    (package / "new.py").write_text("")
    assert brt.tan_source(str(tan)).endswith(f"commit {head} WITH LOCAL CHANGES")


def test_the_commit_of_an_installed_copy_is_named_only_when_the_files_are_the_same(source, monkeypatch):
    tan, package, head = source
    copied = package.parents[2] / "site-packages" / "tan"
    shutil.copytree(package, copied)
    monkeypatch.setenv("PYTHONPATH", str(copied.parent))
    monkeypatch.setattr(brt, "REPOSITORY", package.parents[1])
    assert brt.tan_source(str(tan)).endswith(f"commit {head}")
    (copied / "__init__.py").write_text("x = 1\n")
    assert brt.tan_source(str(tan)).endswith("; commit not known")


def test_macos_is_refused_in_one_sentence(tmp_path, monkeypatch, capsys):
    tan = _bench(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "darwin")
        assert brt.main(_args(tan)) == 2
    assert "untested on macOS" in capsys.readouterr().out and not (tan.parent / "calls.txt").exists()
