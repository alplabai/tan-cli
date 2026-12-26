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

from tests.scripts.test_board_repeat_test import NOT_ON_MACOS, _args, _bench, _results

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "board_repeat_test.py"
_spec = importlib.util.spec_from_file_location("board_repeat_test_source", _SCRIPT)
assert _spec and _spec.loader
brt = importlib.util.module_from_spec(_spec)
sys.modules["board_repeat_test_source"] = brt
_spec.loader.exec_module(brt)


@pytest.fixture
def source(tmp_path, monkeypatch):
    """A Python with a `tan` program beside it, and a checkout that holds the package and the test."""
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(tmp_path / "repo")]
    package = tmp_path / "repo" / "python" / "tan"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package.parent / "pyproject.toml").write_text("")
    (package.parent / ".gitignore").write_text("__pycache__/\n")
    (package.parent / "scripts").mkdir()
    for name in brt.SCRIPT_FILES:
        (tmp_path / "repo" / name).write_text("one\n")
    monkeypatch.setattr(brt, "REPOSITORY", tmp_path / "repo")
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
    assert brt.tan_source(str(tan)).endswith(f"commit {head}")
    (copied / "__init__.py").write_text("x = 1\n")
    assert brt.tan_source(str(tan)).endswith("; commit not known")


@pytest.mark.parametrize("name", brt.SCRIPT_FILES)
def test_a_changed_test_script_is_a_local_change(source, monkeypatch, name):
    tan, package, head = source
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    (package.parents[1] / name).write_text("two\n")
    assert brt.tan_source(str(tan)).endswith(f"; commit {head} WITH LOCAL CHANGES")
    assert brt.script_differs(head) is True and brt.script_differs("a" * 40) is None


def test_a_test_script_of_another_commit_is_named(source, monkeypatch):
    tan, package, head = source
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    other = package.parents[2] / "other"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(other)]
    subprocess.run(["git", "clone", "-q", str(package.parents[1]), str(other)], check=True, timeout=60)
    monkeypatch.setattr(brt, "REPOSITORY", other)
    assert brt.script_differs(head) is False and brt.tan_source(str(tan)).endswith(f"; commit {head}")
    (other / brt.SCRIPT_FILES[1]).write_text("two\n")
    subprocess.run([*git, "commit", "-qam", "x"], check=True, timeout=60)
    assert brt.script_differs(head) is True
    assert brt.tan_source(str(tan)).endswith(
        f"; commit {head}; this test is not known to be from that commit")


ONE, TWO = (f"an install from source, not the released file; commit {c * 40}" for c in "ab")
CHANGED = ("the source of tan or of this test changed during the test, so it is not known what was tested. "
           "Start the test again, and leave the checkout as it is until the test ends")


@NOT_ON_MACOS
@pytest.mark.parametrize("now", [TWO, f"{ONE} WITH LOCAL CHANGES"])
@pytest.mark.parametrize("plan,first,after", [
    ({}, 0, 2), ({"connections3": {"errors": ["probe.jlink-crashed"]}}, 1, 1)])
def test_a_source_that_changes_during_the_test_proves_nothing(tmp_path, monkeypatch, now, plan, first, after):
    """`first`: the exit code without the change."""
    monkeypatch.setattr(brt, "RELEASE_RUNS", {"connections": 3, "ram": 3, "flash": 3})
    for folder, answers, code in (("same", [ONE, ONE], first), ("changed", [ONE, now], after)):
        (tmp_path / folder).mkdir()
        left = list(answers)
        monkeypatch.setattr(brt, "tan_source", lambda _tan, left=left: left.pop(0))
        tan = _bench(tmp_path / folder, **plan)
        assert brt.main(_args(tan, "--write-flash", "--confirm")) == code and left == []
        record, text = _results(tan)
        assert record["schemaVersion"] == 1 and record["exitCode"] == code
        changed = folder == "changed"
        assert (CHANGED in record["reasons"]) == (CHANGED in text) == changed
        assert record["tan_source"] == (
            "commit not known: the source changed during the test" if changed else ONE)
        assert record["complete"] is not changed


def test_macos_is_refused_in_one_sentence(tmp_path, monkeypatch, capsys):
    tan = _bench(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "darwin")
        assert brt.main(_args(tan)) == 2
    assert "untested on macOS" in capsys.readouterr().out and not (tan.parent / "calls.txt").exists()
