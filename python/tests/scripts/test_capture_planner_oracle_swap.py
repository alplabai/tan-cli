# SPDX-License-Identifier: Apache-2.0
"""`capture_planner_oracle.py` replaces the fixture whole or not at all (tan-cli#1652).

Every test runs the real tool against a small fake alp-sdk and a fixture under
`tmp_path`. A sync client's lock is simulated by making the `os` calls fail
with `PermissionError`, which is what `WinError 5` raises.
"""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "capture_planner_oracle.py"

FAKE_PLANNER = '''
def load_board_yaml(board):
    return board.read_text(encoding="utf-8").strip()
def emit_build_plan(project, board_yaml, build_root):
    if project == "volatile":
        return "2026-01-01 10:00"
    return f"new {project}"
def _emit(project):
    return f"new {project}"
emit_system_manifest = emit_ipc_contract_h = emit_dts_reservations = _emit
emit_dts_partitions = emit_storage_mounts_c = emit_tfm_sysbuild_conf = _emit
'''


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _snapshot(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
        for p in root.rglob("*") if p.is_file()
    }


@pytest.fixture
def rig(tmp_path, monkeypatch):
    sdk, out = tmp_path / "sdk", tmp_path / "fixtures" / "planner_oracle"
    _write(sdk / "scripts" / "alp_orchestrate" / "__init__.py", FAKE_PLANNER)
    for name in ("a", "b"):
        _write(sdk / "examples" / name / "board.yaml", name)
        _write(out / "emits" / "examples" / name / "build-plan.json", f"old {name}")
    _write(out / "emits" / "examples" / "gone" / "build-plan.json", "old gone")
    _write(out / "synthetic" / "s" / "board.yaml", "s")
    _write(out / "synthetic" / "s" / "build-plan.error", "old refusal")
    _write(out / "PROVENANCE.txt", "old provenance")
    _write(out / "unrelated.txt", "keep me")

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "alp_orchestrate", raising=False)
    spec = importlib.util.spec_from_file_location("capture_planner_oracle", SCRIPT)
    assert spec and spec.loader
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    if "fixture_swap" in sys.modules:
        monkeypatch.setattr(sys.modules["fixture_swap"], "RETRY_DELAYS", (0, 0))

    def capture() -> int:
        return tool.main(["--sdk", str(sdk), "--sdk-ref", "f" * 40, "--out", str(out)])

    yield capture, sdk, out
    sys.modules.pop("alp_orchestrate", None)


def _assert_new(out: Path) -> None:
    held = _snapshot(out)
    assert held.pop("PROVENANCE.txt").count("f" * 40) == 1
    assert held.pop("unrelated.txt") == "keep me"
    assert held.pop("synthetic/s/board.yaml") == "s"
    assert len(held) == 3 * 7  # two example boards and one synthetic, seven modes
    assert all(text.startswith("new ") for text in held.values()), held


def _siblings(out: Path) -> list[str]:
    return sorted(p.name for p in out.parent.iterdir() if p != out)


def _lock(monkeypatch, name: str, locked, times: int | None = None) -> list[str]:
    """Make ``os.<name>`` fail for paths ``locked`` accepts, ``times`` times."""
    real, hits = getattr(os, name), []

    def fake(path, *args, **kwargs):
        if locked(str(path), *map(str, args)) and (times is None or len(hits) < times):
            hits.append(str(path))
            raise PermissionError(13, "Access is denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, name, fake)
    return hits


def test_a_capture_replaces_the_old_one_and_keeps_other_files(rig):
    capture, _, out = rig
    assert capture() == 0
    _assert_new(out)
    assert _siblings(out) == []


def test_a_first_capture_needs_no_existing_directory(rig, tmp_path):
    capture, _, out = rig
    out.rename(tmp_path / "aside")
    assert capture() == 0
    assert (out / "emits/examples/a/build-plan.json").read_text(encoding="utf-8") == "new a"
    assert _siblings(out) == []


def test_a_directory_that_stays_locked_against_deletion_leaves_the_new_capture(
    rig, monkeypatch, capsys
):
    capture, _, out = rig
    hits = _lock(monkeypatch, "rmdir", lambda p, *a: Path(p).name == "b")
    assert capture() == 0
    assert hits
    _assert_new(out)
    assert "could not be deleted" in capsys.readouterr().err
    monkeypatch.undo()
    assert _siblings(out) == [".planner_oracle.old"]


def test_a_brief_delete_lock_is_waited_out(rig, monkeypatch):
    capture, _, out = rig
    hits = _lock(monkeypatch, "rmdir", lambda p, *a: Path(p).name == "b", times=2)
    assert capture() == 0
    assert len(hits) == 2
    _assert_new(out)
    assert _siblings(out) == []


def test_read_only_files_do_not_stop_a_capture(rig):
    capture, _, out = rig
    for path in [p for p in out.rglob("*") if p.is_file()]:
        path.chmod(stat.S_IREAD)
    assert capture() == 0
    _assert_new(out)
    assert _siblings(out) == []


@pytest.mark.parametrize("step", ["first", "second"])
def test_a_locked_rename_keeps_the_complete_old_capture(rig, monkeypatch, step):
    capture, _, out = rig
    before = _snapshot(out)
    source = out.name if step == "first" else f".{out.name}.new"
    _lock(monkeypatch, "rename", lambda p, *a: Path(p).name == source)
    with pytest.raises(SystemExit) as failure:
        capture()
    assert _snapshot(out) == before
    assert _siblings(out) == []
    assert "On disk: the PREVIOUS capture" in str(failure.value)
    assert "--out" in str(failure.value)


def test_a_failed_rollback_names_both_captures_and_the_next_run_recovers(
    rig, monkeypatch, capsys
):
    capture, _, out = rig
    before = _snapshot(out)
    # Only the first rename works: the swap and its rollback both fail.
    _lock(monkeypatch, "rename", lambda p, target: Path(target).name == out.name)
    with pytest.raises(SystemExit) as failure:
        capture()
    assert "On disk: NOTHING at" in str(failure.value)
    old, new = out.with_name(f".{out.name}.old"), out.with_name(f".{out.name}.new")
    assert str(old) in str(failure.value) and str(new) in str(failure.value)
    assert _snapshot(old) == before
    _assert_new(new)

    monkeypatch.undo()
    sys.modules.pop("alp_orchestrate", None)
    assert capture() == 0
    assert "restored the previous capture" in capsys.readouterr().err
    _assert_new(out)
    assert _siblings(out) == []


def test_an_incomplete_leftover_is_never_restored(rig):
    capture, _, out = rig
    old = out.with_name(f".{out.name}.old")
    out.rename(old)
    (old / "PROVENANCE.txt").unlink()  # what an interrupted delete leaves
    with pytest.raises(SystemExit, match="may be incomplete"):
        capture()
    assert not out.exists() and old.exists()


def test_a_failure_while_writing_keeps_the_complete_old_capture(rig, monkeypatch):
    capture, _, out = rig
    before = _snapshot(out)
    real = Path.mkdir

    def full(self, *args, **kwargs):
        if self.name == "b":
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", full)
    with pytest.raises(SystemExit, match="On disk: the PREVIOUS capture"):
        capture()
    assert _snapshot(out) == before
    assert _siblings(out) == []


def test_a_refused_emit_changes_nothing(rig, capsys):
    """The synthetic board is refused AFTER earlier modes and boards rendered."""
    capture, _, out = rig
    _write(out / "synthetic" / "t" / "board.yaml", "volatile")
    before = _snapshot(out)
    with pytest.raises(SystemExit, match="refusing to write the fixture"):
        capture()
    assert _snapshot(out) == before
    assert "On disk: the PREVIOUS capture" in capsys.readouterr().err


def test_an_interrupt_during_the_clean_up_reports_the_new_capture(rig, monkeypatch, capsys):
    capture, _, out = rig

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("shutil.rmtree", interrupt)
    with pytest.raises(KeyboardInterrupt):
        capture()
    _assert_new(out)
    assert "On disk: the complete NEW capture" in capsys.readouterr().err
