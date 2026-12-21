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
    assert _siblings(out) == [".planner_oracle.tan-capture-old"]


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


def _pair(out: Path) -> tuple[Path, Path]:
    """The ``(old, new)`` sibling directories."""
    return (out.with_name(".planner_oracle.tan-capture-old"),
            out.with_name(".planner_oracle.tan-capture-new"))


def _link(link: Path, target: Path) -> None:
    """A directory link inside `tmp_path`: a junction on Windows (needs no
    privilege), a symlink elsewhere."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _interrupt_rename(monkeypatch, *when: tuple[str, str, str]) -> None:
    """Ctrl+C at a rename: each item is (source name, target name, before|after)."""
    real = os.rename

    def fake(source, target):
        key = (Path(source).name, Path(target).name)
        if (*key, "before") in when:
            raise KeyboardInterrupt
        real(source, target)
        if (*key, "after") in when:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "rename", fake)


@pytest.mark.parametrize("step", ["first", "second"])
def test_a_locked_rename_keeps_the_complete_old_capture(rig, monkeypatch, capsys, step):
    capture, _, out = rig
    before = _snapshot(out)
    source = out.name if step == "first" else _pair(out)[1].name
    _lock(monkeypatch, "rename", lambda p, *a: Path(p).name == source)
    with pytest.raises(SystemExit, match="--out"):
        capture()
    assert _snapshot(out) == before
    assert _siblings(out) == []
    assert "On disk: the PREVIOUS capture" in capsys.readouterr().err


def test_a_failed_rollback_names_both_captures_and_the_next_run_recovers(
    rig, monkeypatch, capsys
):
    capture, _, out = rig
    before = _snapshot(out)
    # Only the first rename works: the swap and its rollback both fail.
    _lock(monkeypatch, "rename", lambda p, target: Path(target).name == out.name)
    with pytest.raises(SystemExit):
        capture()
    old, new = _pair(out)
    said = capsys.readouterr().err
    assert "On disk: NOTHING at" in said and str(old) in said and str(new) in said
    assert _snapshot(old) == before
    _assert_new(new)

    monkeypatch.undo()
    sys.modules.pop("alp_orchestrate", None)
    assert capture() == 0
    assert "restored the previous capture" in capsys.readouterr().err
    _assert_new(out)
    assert _siblings(out) == []


def test_a_locked_rename_on_a_first_capture_keeps_the_new_one(
    rig, monkeypatch, capsys, tmp_path
):
    """Finding 2: with nothing at `--out`, the staged capture is the only one."""
    capture, _, out = rig
    out.rename(tmp_path / "aside")
    _lock(monkeypatch, "rename", lambda p, *a: True)
    with pytest.raises(SystemExit):
        capture()
    _, new = _pair(out)
    kept = _snapshot(new)
    assert "PROVENANCE.txt" in kept and len(kept) == 1 + 2 * 7
    said = capsys.readouterr().err
    assert f"The complete NEW capture is at {new}" in said and "Rename the one to keep" in said

    # The next run does not delete it either; it asks.
    monkeypatch.undo()
    sys.modules.pop("alp_orchestrate", None)
    with pytest.raises(SystemExit, match="holds a complete capture from an earlier run"):
        capture()
    assert _snapshot(new) == kept and not out.exists()


def test_a_leftover_old_beside_a_complete_out_is_deleted(rig):
    capture, _, out = rig
    _write(_pair(out)[0] / "emits" / "x.json", "leftover")
    assert capture() == 0
    _assert_new(out)
    assert _siblings(out) == []


def test_a_leftover_old_beside_an_incomplete_out_is_refused(rig, capsys):
    """Finding 1: `--out` is a fragment, so the leftover may be the good one."""
    capture, _, out = rig
    old, _ = _pair(out)
    out.rename(old)
    _write(out / "synthetic" / "s" / "board.yaml", "s")
    before, fragment = _snapshot(old), _snapshot(out)
    with pytest.raises(SystemExit, match="cannot tell which capture to keep") as refusal:
        capture()
    assert str(out) in str(refusal.value) and str(old) in str(refusal.value)
    assert _snapshot(old) == before and _snapshot(out) == fragment
    assert "may be incomplete" in capsys.readouterr().err


def test_an_incomplete_leftover_is_never_restored(rig, capsys):
    """Finding 7: `On disk:` must not promise that the next run restores it."""
    capture, _, out = rig
    old, _ = _pair(out)
    out.rename(old)
    (old / "PROVENANCE.txt").unlink()  # what an interrupted delete leaves
    with pytest.raises(SystemExit, match="may be incomplete"):
        capture()
    assert not out.exists() and old.exists()
    said = capsys.readouterr().err
    assert "may be incomplete" in said and "puts the previous one back" not in said


def test_a_stale_partial_new_is_replaced(rig):
    capture, _, out = rig
    _write(_pair(out)[1] / "emits" / "examples" / "stale" / "x.json", "half")
    assert capture() == 0
    _assert_new(out)
    assert _siblings(out) == []


def test_the_marker_is_written_last(rig, monkeypatch):
    """Finding 6: until everything else is there, the staged copy is unmarked."""
    capture, _, out = rig
    real, seen = os.replace, []

    def spy(source, target, *args, **kwargs):
        if Path(target) == _pair(out)[1] / "PROVENANCE.txt":
            seen.append((Path(target).exists(), len(_snapshot(Path(target).parent))))
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", spy)
    assert capture() == 0
    # 21 emits, board.yaml, unrelated.txt and the marker's own partial file.
    assert seen == [(False, 24)]


def test_foreign_siblings_and_a_wrong_sdk_path_delete_nothing(rig, tmp_path):
    """Finding 3."""
    capture, sdk, out = rig
    for name in (".planner_oracle.old", ".planner_oracle.new"):
        _write(out.parent / name / "mine.txt", "user data")
    assert capture() == 0
    assert _siblings(out) == [".planner_oracle.new", ".planner_oracle.old"]

    for directory in _pair(out):
        _write(directory / "file.txt", "left alone")
    (sdk / "scripts" / "alp_orchestrate" / "__init__.py").unlink()
    with pytest.raises(SystemExit, match="no longer ships the planner"):
        capture()
    assert all((d / "file.txt").exists() for d in _pair(out))


@pytest.mark.parametrize("which", [0, 1], ids=["old", "new"])
def test_a_linked_sibling_is_refused_and_its_target_untouched(rig, tmp_path, which):
    """Finding 4."""
    capture, _, out = rig
    target = tmp_path / "elsewhere"
    _write(target / "PROVENANCE.txt", "someone else's")
    _link(_pair(out)[which], target)
    before = _snapshot(out)
    with pytest.raises(SystemExit, match="symlink or junction"):
        capture()
    assert _snapshot(target) == {"PROVENANCE.txt": "someone else's"}
    assert _snapshot(out) == before


def test_delete_tree_itself_refuses_a_link(rig, tmp_path):
    target = tmp_path / "elsewhere"
    _write(target / "PROVENANCE.txt", "someone else's")
    _link(tmp_path / "link", target)
    with pytest.raises(SystemExit, match="symlink or junction"):
        sys.modules["fixture_swap"].delete_tree(tmp_path / "link")
    assert (target / "PROVENANCE.txt").exists()


def test_a_link_inside_out_is_refused(rig, tmp_path):
    """Finding 8."""
    capture, _, out = rig
    target = tmp_path / "elsewhere"
    _write(target / "file.txt", "outside")
    _link(out / "synthetic" / "linked", target)
    with pytest.raises(SystemExit, match="symlink or junction"):
        capture()
    assert (target / "file.txt").exists() and _siblings(out) == []


@pytest.mark.skipif(os.name == "nt", reason="Windows has no owner/exec mode bits")
def test_modes_are_kept_and_the_owner_can_write(rig):
    """Finding 8."""
    capture, _, out = rig
    (out / "unrelated.txt").chmod(0o555)
    (out / "synthetic" / "s").chmod(0o555)
    out.chmod(0o555)
    assert capture() == 0
    assert stat.S_IMODE((out / "unrelated.txt").stat().st_mode) == 0o755
    assert stat.S_IMODE((out / "synthetic" / "s").stat().st_mode) == 0o755
    assert _siblings(out) == []  # a read-only directory must not outlive the run


def test_a_staged_capture_that_vanishes_is_rolled_back(rig, monkeypatch, capsys):
    """Finding 5."""
    capture, _, out = rig
    before = _snapshot(out)
    _, new = _pair(out)
    real = os.rename

    def fake(source, target):
        real(source, target)
        if Path(source).name == out.name:
            new.rename(out.parent.parent / "taken away")

    monkeypatch.setattr(os, "rename", fake)
    with pytest.raises(SystemExit):
        capture()
    assert _snapshot(out) == before
    assert "On disk: the PREVIOUS capture" in capsys.readouterr().err


def test_a_failure_while_writing_keeps_the_complete_old_capture(rig, monkeypatch, capsys):
    capture, _, out = rig
    before = _snapshot(out)
    real = Path.mkdir

    def full(self, *args, **kwargs):
        if self.name == "b":
            raise OSError(28, "No space left on device")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", full)
    with pytest.raises(SystemExit, match="No space left"):
        capture()
    assert _snapshot(out) == before
    assert _siblings(out) == []
    assert "On disk: the PREVIOUS capture" in capsys.readouterr().err


def test_a_refused_emit_changes_nothing(rig, capsys):
    """The synthetic board is refused AFTER earlier modes and boards rendered."""
    capture, _, out = rig
    _write(out / "synthetic" / "t" / "board.yaml", "volatile")
    before = _snapshot(out)
    with pytest.raises(SystemExit, match="refusing to write the fixture"):
        capture()
    assert _snapshot(out) == before
    assert "On disk: the PREVIOUS capture" in capsys.readouterr().err


@pytest.mark.parametrize("at", ["after the first rename", "after the second rename"])
def test_an_interrupt_around_the_renames_is_reported_truthfully(rig, monkeypatch, capsys, at):
    capture, _, out = rig
    before = _snapshot(out)
    old, new = _pair(out)
    first = at == "after the first rename"
    _interrupt_rename(monkeypatch, (
        (out.name, old.name, "after") if first else (new.name, out.name, "after")))
    with pytest.raises(KeyboardInterrupt):
        capture()
    said = capsys.readouterr().err
    if first:
        assert _snapshot(out) == before and _siblings(out) == []
        assert "On disk: the PREVIOUS capture" in said
    else:
        _assert_new(out)
        assert "On disk: the complete NEW capture" in said


def test_an_interrupt_during_the_rollback_keeps_both(rig, monkeypatch, capsys):
    capture, _, out = rig
    before = _snapshot(out)
    old, new = _pair(out)
    _interrupt_rename(
        monkeypatch, (out.name, old.name, "after"), (old.name, out.name, "before"))
    with pytest.raises(KeyboardInterrupt):
        capture()
    assert _snapshot(old) == before
    _assert_new(new)
    said = capsys.readouterr().err
    assert "On disk: NOTHING at" in said and "puts the previous one back first" in said


def test_an_interrupt_during_the_final_delete_reports_the_new_capture(rig, monkeypatch, capsys):
    capture, _, out = rig

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("shutil.rmtree", interrupt)
    with pytest.raises(KeyboardInterrupt):
        capture()
    _assert_new(out)
    assert "On disk: the complete NEW capture" in capsys.readouterr().err


def test_a_second_interrupt_during_the_clean_up_still_says_what_is_on_disk(
    rig, monkeypatch, capsys
):
    """Finding 9: the first lands in the swap, the second in `abandon`."""
    capture, _, out = rig
    before = _snapshot(out)
    _interrupt_rename(monkeypatch, (out.name, _pair(out)[0].name, "before"))

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("shutil.rmtree", interrupt)
    with pytest.raises(KeyboardInterrupt):
        capture()
    assert _snapshot(out) == before
    assert "On disk: the PREVIOUS capture" in capsys.readouterr().err


def _hook_rename(monkeypatch, source_name: str, action, when: str) -> None:
    """Run ``action`` just before or after the first rename of ``source_name``."""
    real, done = os.rename, []

    def fake(source, target):
        hit = Path(source).name == source_name and not done
        if hit:
            done.append(True)
        if hit and when == "before":
            action()
        real(source, target)
        if hit and when == "after":
            action()

    monkeypatch.setattr(os, "rename", fake)


def test_an_out_recreated_between_the_renames_is_not_called_new(rig, monkeypatch, capsys):
    capture, _, out = rig
    before = _snapshot(out)
    old, new = _pair(out)
    _hook_rename(monkeypatch, out.name, lambda: _write(out / "emits" / "x", "stray"), "after")
    with pytest.raises(SystemExit):
        capture()
    assert _snapshot(out) == {"emits/x": "stray"}
    assert _snapshot(old) == before
    _assert_new(new)
    said = capsys.readouterr().err
    assert "is NOT a capture from this tool" in said and "On disk: the" not in said
    assert str(old) in said and str(new) in said
    assert f"Move {out} away, then rename the one to keep" in said


def test_an_out_that_appears_during_the_first_rename_is_not_called_new(
    rig, monkeypatch, capsys, tmp_path
):
    capture, _, out = rig
    out.rename(tmp_path / "aside")
    _, new = _pair(out)
    _hook_rename(monkeypatch, new.name, lambda: _write(out / "emits" / "x", "stray"), "before")
    with pytest.raises(SystemExit):
        capture()
    assert _snapshot(out) == {"emits/x": "stray"} and (new / "PROVENANCE.txt").is_file()
    said = capsys.readouterr().err
    assert "is NOT a capture from this tool" in said and str(new) in said

    # The next run keeps it too, and says what to do in which order.
    monkeypatch.undo()
    sys.modules.pop("alp_orchestrate", None)
    with pytest.raises(SystemExit) as refusal:
        capture()
    assert f"first move {out} away, then rename {new} to {out}" in str(refusal.value)
    said = capsys.readouterr().err
    assert f"The complete capture from an earlier run is at {new}" in said


def test_an_out_that_appears_while_rendering_is_never_replaced(
    rig, monkeypatch, capsys, tmp_path
):
    capture, _, out = rig
    out.rename(tmp_path / "aside")
    real = os.replace

    def fake(source, target, *args, **kwargs):  # the marker is written before `commit`
        real(source, target, *args, **kwargs)
        out.mkdir()

    monkeypatch.setattr(os, "replace", fake)
    with pytest.raises(SystemExit, match="something else has created it"):
        capture()
    assert list(out.iterdir()) == [] and (_pair(out)[1] / "PROVENANCE.txt").is_file()
    assert "is NOT a capture from this tool" in capsys.readouterr().err


def test_a_leftover_that_stays_locked_names_the_manual_step(rig, monkeypatch):
    capture, _, out = rig
    old, _ = _pair(out)
    _write(old / "locked" / "x.json", "leftover")
    before = _snapshot(out)
    _lock(monkeypatch, "rmdir", lambda p, *a: Path(p).name == "locked")
    with pytest.raises(SystemExit, match="by hand") as refusal:
        capture()
    assert str(old) in str(refusal.value)
    assert _snapshot(out) == before


@pytest.mark.parametrize("which", ["out", "old", "new"])
def test_a_plain_file_in_the_way_is_refused(rig, tmp_path, which):
    capture, _, out = rig
    path = {"out": out, "old": _pair(out)[0], "new": _pair(out)[1]}[which]
    if which == "out":
        out.rename(tmp_path / "aside")
    path.write_text("a file", encoding="utf-8")
    with pytest.raises(SystemExit, match="is a file, but this tool needs a directory"):
        capture()
    assert path.read_text(encoding="utf-8") == "a file"


@pytest.mark.skipif(os.name == "nt", reason="Windows has no owner/exec mode bits")
def test_an_unreadable_directory_in_a_leftover_is_deleted(rig):
    capture, _, out = rig
    old, _ = _pair(out)
    _write(old / "closed" / "x.json", "leftover")
    (old / "closed").chmod(0)
    assert capture() == 0
    assert _siblings(out) == []
