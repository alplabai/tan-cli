# SPDX-License-Identifier: Apache-2.0
"""Which `tan` source `python/scripts/board_repeat_test.py` says it tested (tan-cli#1693)."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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
        (tmp_path / "repo" / name).write_bytes(b"one\n")  # LF also on Windows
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
A = "a" * 40
LOCAL, MARKED = f"{ONE} WITH LOCAL CHANGES", f"{ONE}; this test is not known to be from that commit"
UNKNOWN = "an install from source, not the released file; commit not known"
CHANGED = ("the source of tan or of this test changed during the test, so it is not known what was tested. "
           "Start the test again, and leave the checkout as it is until the test ends")
UNREAD = ("the source could not be read again at the end of the test, so it is not known whether it stayed "
          "the same. Leave the checkout as it is, close programs that use it, and start the test again")

WAIT = "The runs are done. Reading the source again, please wait and do not press Ctrl-C.\n"


def _test(tmp_path, source=None):
    """The test object alone: no `tan` and no J-Link."""
    args = SimpleNamespace(stage=["connections"], connections=1, ram_project=[], flash_project=["p"])
    test = brt.Test(args, "tan", tmp_path, SimpleNamespace(count=0))
    test.source = test.report.tan_source = source
    test.report.finished = True
    return test


def _reads(monkeypatch, answers):
    """`tan_source` gives these answers in turn. Returns what is left and the pauses."""
    left, pauses = list(answers), []

    def read(_tan):
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(brt, "tan_source", read)
    monkeypatch.setattr(brt.time, "sleep", pauses.append)
    return left, pauses


@pytest.mark.parametrize("bad", [[], [UNKNOWN], [OSError("busy")], [MARKED, UNKNOWN, TWO]])
def test_one_good_read_at_the_end_is_enough(tmp_path, monkeypatch, capsys, bad):
    test = _test(tmp_path, ONE)
    left, pauses = _reads(monkeypatch, [*bad, ONE, "not read any more"])
    test._source_again()
    assert left == ["not read any more"] and pauses == [brt.SOURCE_PAUSE_S] * len(bad)
    report = test.report
    assert report.finished and report.tan_source == ONE and report.problems == report.details == []
    assert capsys.readouterr().out == (WAIT if bad else "")


def test_the_wait_is_said_before_the_first_pause(tmp_path, monkeypatch, capsys):
    said = []
    _reads(monkeypatch, [UNKNOWN] * 4)
    monkeypatch.setattr(brt.time, "sleep", lambda _s: said.append(capsys.readouterr().out))
    _test(tmp_path, ONE)._source_again()
    assert said == [WAIT, "", ""]


@pytest.mark.parametrize("reads,shown", [
    ([TWO, UNKNOWN, UNKNOWN, UNKNOWN], TWO), ([UNKNOWN, LOCAL, OSError("busy"), MARKED], LOCAL),
    ([TWO, LOCAL, UNKNOWN, UNKNOWN], LOCAL)])
def test_a_change_that_was_seen_stays_the_reason_when_a_later_read_fails(tmp_path, monkeypatch, reads, shown):
    test = _test(tmp_path, ONE)
    _reads(monkeypatch, reads)
    test._source_again()
    assert test.report.problems == [CHANGED]
    assert "the source changed during the test" in test.report.tan_source
    assert test.report.details == [f"source at the start: {ONE}\nsource at the end: {shown}"]


@pytest.mark.parametrize("start,reads,said,what", [
    (ONE, [TWO] * 4, CHANGED, "the source changed during the test"),
    (ONE, [LOCAL] * 4, CHANGED, "the source changed during the test"),
    (ONE, [UNKNOWN, UNKNOWN, UNKNOWN, TWO], CHANGED, "the source changed during the test"),
    (LOCAL, [ONE] * 4, CHANGED, "the source changed during the test"),
    (ONE, [UNKNOWN] * 4, UNREAD, "the source could not be read again at the end of the test"),
    (ONE, [MARKED] * 4, UNREAD, "the source could not be read again at the end of the test"),
    (ONE, [OSError("busy")] * 4, UNREAD, "the source could not be read again at the end of the test")])
def test_the_reason_says_whether_the_source_changed(tmp_path, monkeypatch, start, reads, said, what):
    test = _test(tmp_path, start)
    left, pauses = _reads(monkeypatch, reads)
    test._source_again()
    assert left == [] and pauses == [brt.SOURCE_PAUSE_S] * 3 and test.report.finished is False
    assert test.report.problems == [said]
    began = start.partition("; commit ")[2]
    assert test.report.tan_source == f"commit not known: {what}, which began with commit {began}"
    last = "commit not known: busy" if isinstance(reads[-1], Exception) else reads[-1]
    assert test.report.details == [f"source at the start: {start}\nsource at the end: {last}"]
    assert not brt.CLEAN_SOURCE.fullmatch(test.report.tan_source)  # `board_proof.py post` refuses it


@pytest.mark.parametrize("start", [None, UNKNOWN])
def test_a_source_without_a_commit_is_not_called_changed(tmp_path, monkeypatch, start):
    test = _test(tmp_path, start)
    _reads(monkeypatch, [])
    test._source_again()
    assert test.report.finished and test.report.problems == [] and test.report.tan_source == start


GIT_STATUS, NO_COMMIT, OTHER_SCRIPT = (
    "`git status` shows local changes", "The commit of the tested tan is not known",
    "This test script is not")


@pytest.mark.parametrize("source,why", [
    (ONE, None), (LOCAL, GIT_STATUS), (UNKNOWN, NO_COMMIT), (MARKED, OTHER_SCRIPT),
    ("commit not known: this tan is not a source install the script recognises", NO_COMMIT)])
def test_a_source_that_cannot_be_released_is_said_before_the_first_run(
        tmp_path, monkeypatch, capsys, source, why):
    test, seen = _test(tmp_path), []
    _reads(monkeypatch, [source] * 2)

    def version(_argv, out, *_more):
        out.parent.mkdir()
        out.write_text("tan 0.9.0\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(brt, "run_program", version)
    monkeypatch.setattr(test, "lock", SimpleNamespace(take=lambda: None))
    monkeypatch.setattr(test, "flash", SimpleNamespace(check=lambda: None))
    monkeypatch.setattr(test, "note_options", lambda: None)
    monkeypatch.setattr(test, "stage", seen.append)
    monkeypatch.setattr(test, "check", lambda when: seen.append((when, capsys.readouterr().out)))
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("it asked"))
    test._go()
    (when, said), *later = seen
    assert when == "before" and later == ["connections", ("after", "")] and test.report.finished
    lines = said.splitlines()
    assert lines[0] == f"Tested tan: {source}"
    if why is None:
        assert len(lines) == 1
        return
    assert lines[1] == "THE RESULT OF THIS TEST CANNOT BE STORED FOR A RELEASE."
    assert lines[2].startswith(f"  {why}") and len(lines) == 4
    assert lines[3] == "  Press Ctrl-C now to stop and correct this. For a test only, let it go on."


def test_a_file_with_other_line_endings_is_a_local_change_and_the_advice_corrects_it(source, monkeypatch):
    """An editor on Windows saved a file with CRLF: `git status` shows it, `git diff` shows nothing."""
    tan, package, _ = source
    monkeypatch.setenv("PYTHONPATH", str(package.parent))
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(package.parents[1])]

    def run(*command):
        return subprocess.run([*git, *command], check=True, timeout=60, capture_output=True, text=True).stdout

    (package.parents[1] / ".gitattributes").write_text("* text=auto eol=lf\n")
    run("add", ".")
    run("commit", "-qm", "x")
    name = brt.SCRIPT_FILES[0]
    (package.parents[1] / name).write_bytes(b"one\r\n")
    assert run("status", "--porcelain") == f" M {name}\n" and run("diff") == ""
    text = brt.tan_source(str(tan))
    assert text.endswith(" WITH LOCAL CHANGES")
    assert ("If `git status --short` shows a file with ` M` and `git diff` shows nothing for it, only its "
            "line endings differ: run `git add` with that file.") in brt.not_for_release(text)
    run("add", name)
    assert brt.not_for_release(brt.tan_source(str(tan))) == ""


@NOT_ON_MACOS
@pytest.mark.parametrize("now", [TWO, f"{ONE} WITH LOCAL CHANGES"])
@pytest.mark.parametrize("plan,first,after", [
    ({}, 0, 2), ({"connections3": {"errors": ["probe.jlink-crashed"]}}, 1, 1)])
def test_a_source_that_changes_during_the_test_proves_nothing(tmp_path, monkeypatch, now, plan, first, after):
    """`first`: the exit code without the change."""
    monkeypatch.setattr(brt, "RELEASE_RUNS", {"connections": 3, "ram": 3, "flash": 3})
    monkeypatch.setattr(brt, "SOURCE_PAUSE_S", 0)
    for folder, answers, code in (("same", [ONE, ONE], first), ("changed", [ONE] + [now] * 4, after)):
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
            f"commit not known: the source changed during the test, which began with commit {A}"
            if changed else ONE)
        assert record["complete"] is not changed


def test_macos_is_refused_in_one_sentence(tmp_path, monkeypatch, capsys):
    tan = _bench(tmp_path)
    with monkeypatch.context() as patched:
        patched.setattr(sys, "platform", "darwin")
        assert brt.main(_args(tan)) == 2
    assert "untested on macOS" in capsys.readouterr().out and not (tan.parent / "calls.txt").exists()
