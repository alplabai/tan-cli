# SPDX-License-Identifier: Apache-2.0
"""A write by a program that is not J-Link has no time limit, and a signal ends it with a clear text
(tan-cli#1739). Every program here is a small Python script in the test's own folder, under the name of
the real one. No test names a real device: `dd` here only writes a file."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_long_write, flash_stopped, flash_west
from tan.core import interrupt_note
from tan.core import long_write_messages as words
from tan.core.flash_plan import FlashPlan

PYTHON_ROOT = Path(__file__).resolve().parents[2]
posix = pytest.mark.skipif(os.name == "nt", reason="needs POSIX signals and programs without .exe")

#: Says something, then "writes" for a while.
SLOW = ("import pathlib, sys, time; print('started', flush=True); time.sleep(1.5); "
        "pathlib.Path(sys.argv[1]).write_text('done')")
#: Like `dd status=progress`: a line without an end on stderr, and the number of its process in a file.
WRITER = """
import os, pathlib, signal, sys, time
here = pathlib.Path(__file__).parent
for number in (signal.SIGINT, signal.SIGTERM):
    signal.signal(number, signal.SIG_IGN if {stubborn} else signal.SIG_DFL)
sys.stderr.write("\\r4096 bytes (4.1 kB) copied, 1 s, 4 kB/s")
sys.stderr.flush()
(here / "{name}.pid").write_text(str(os.getpid()))
if {seconds}:
    time.sleep({seconds})
sys.exit({code})
"""
CARD = "/dev/tan-test-no-such-card"
DISK_TEXT = (
    f"`dd` was stopped before the write was complete, so {CARD} may hold an incomplete image. Do not "
    "start a board from it: run the same command again and let it finish.")
_CUT = "`west flash` was stopped before its end, so the board may hold an incomplete program. "
SEEN_TEXT = f"{_CUT}Keep the board switched on, run the same command again and let it finish."
UNSEEN_TEXT = (
    f"{_CUT}tan cannot see whether a program that it started is still writing to the board. Keep the board "
    "switched on, make sure that no such program runs, then run the same command again and let it finish.")
#: Only Linux shows what `west` started, so on macOS tan says that it cannot see it.
BOARD_TEXT = SEEN_TEXT if sys.platform.startswith("linux") else UNSEEN_TEXT


@pytest.fixture(autouse=True)
def as_in_a_terminal():
    """A test run in the background can have some of the signals ignored."""
    old = {n: signal.signal(n, signal.SIG_DFL) for n in (
        getattr(signal, name, None) for name in ("SIGHUP", "SIGQUIT")) if n is not None}
    old[signal.SIGINT] = signal.signal(signal.SIGINT, signal.default_int_handler)
    interrupt_note.added_to("")
    yield
    interrupt_note.added_to("")
    for number, handler in old.items():
        signal.signal(number, handler)


def _program(folder, name, seconds=30, code=0, stubborn=False, body=None):
    path = folder / name
    path.write_text(f"#!{sys.executable}\n" + (body or WRITER.format(
        name=name, seconds=seconds, code=code, stubborn=stubborn)), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _wait_for(path, seconds=20.0, proc=None):
    end = time.monotonic() + seconds
    while time.monotonic() < end and (proc is None or proc.poll() is None):
        if path.exists() and (text := path.read_text()):
            return int(text)
        time.sleep(0.02)
    raise AssertionError(f"{path} did not come")


def _runs(pid):
    """An ended one that nobody has reaped does not count."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")


def _press(folder, *names, number=signal.SIGINT, times=1):
    """Send the signal to tan alone when all programs run."""
    def go():
        for name in names:
            _wait_for(folder / f"{name}.pid")
        for _ in range(times):
            os.kill(os.getpid(), number)
            time.sleep(0.4)

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread


def _quick_notes(monkeypatch, first=0.3, every=0.4):
    monkeypatch.setattr(flash_long_write, "FIRST_NOTE_S", first)
    monkeypatch.setattr(flash_long_write, "NOTE_EVERY_S", every)


# ── no time limit ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("capture", [True, False])
def test_a_slow_write_is_not_stopped(tmp_path, monkeypatch, capture):
    """The old limit, made short, was over long before the end."""
    monkeypatch.setattr(flash_cmd, "_FLASH_TIMEOUT_S", 0.3)
    file = tmp_path / "f"
    out = flash_cmd._execute(FlashPlan(argv=(sys.executable, "-c", SLOW, str(file)), ok_message=""), capture)
    assert out.success and file.read_text() == "done" and "started" in out.stdout


@pytest.mark.parametrize("capture", [True, False])
def test_a_slow_pipeline_is_not_stopped(tmp_path, monkeypatch, capture):
    monkeypatch.setattr(flash_cmd, "_FLASH_TIMEOUT_S", 0.3)
    file = tmp_path / "f"
    left = (sys.executable, "-c", "print('image')")
    out = flash_cmd._execute(
        FlashPlan(argv=(*left, "|", sys.executable, "-c", SLOW, str(file)), ok_message=""), capture)
    assert out.success and file.read_text() == "done"


def test_a_decompressor_that_hangs_after_the_write_has_a_limit(monkeypatch):
    """It writes nothing any more."""
    monkeypatch.setattr(flash_cmd, "_FLASH_TIMEOUT_S", 0.5)
    left = [sys.executable, "-c", "import os, time; os.close(1); time.sleep(30)"]
    began = time.monotonic()
    out = flash_cmd._spawn_pipeline(left, [sys.executable, "-c", "input"], True)
    assert not out.success and out.returncode == -1 and time.monotonic() - began < 15


@posix
def test_a_helper_that_holds_the_output_open_does_not_hold_tan(tmp_path):
    """Without a time limit, a wait for the end of the output would never end."""
    began = time.monotonic()
    out = flash_cmd._spawn(["sh", "-c", "sleep 25 & echo said; exit 0"], True)
    assert out.success and out.stdout == "said\n" and time.monotonic() - began < 15


def test_the_output_is_that_of_subprocess_run():
    code = ("import sys; print('a'); print('\\u00fc'); sys.stdout.flush(); "
            "sys.stderr.write('1\\r2\\r\\n'); sys.exit(3)")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    want = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", env=env)
    old = os.environ.get("PYTHONIOENCODING")
    os.environ["PYTHONIOENCODING"] = "utf-8"
    try:
        got = flash_cmd._spawn([sys.executable, "-c", code], True)
    finally:
        os.environ.pop("PYTHONIOENCODING")
        if old is not None:
            os.environ["PYTHONIOENCODING"] = old
    assert (got.returncode, got.stdout, got.stderr) == (want.returncode, want.stdout, want.stderr)


class _Seen(Exception):
    pass


@pytest.mark.parametrize("orig", [None, "", "/usr/lib/host"])
@pytest.mark.parametrize("frozen", [True, False])
def test_the_program_gets_the_environment_of_the_flash(tmp_path, monkeypatch, frozen, orig):
    """And the marker. `frozen`: a packaged tan. `orig`: its `LD_LIBRARY_PATH_ORIG`, which can be missing."""
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tan/_internal", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tan/_internal")
    if orig is None:
        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    else:
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", orig)
    seen = []

    def start(*_a, env, **_k):
        seen.append(env)
        raise _Seen

    expected = flash_cmd._child_env(tmp_path)
    monkeypatch.setattr(flash_cmd.subprocess, "Popen", start)
    with pytest.raises(_Seen):
        flash_cmd._spawn(["west"], True, venv_bin=tmp_path)
    assert [{k: v for k, v in e.items() if k != flash_long_write.pt.MARKER} for e in seen] == [expected]
    packaged_only = None if frozen else "/tan/_internal"
    assert seen[0].get("LD_LIBRARY_PATH") == {None: packaged_only, "": None}.get(orig, orig)


# ── "still running" ─────────────────────────────────────────────────────────


@posix
def test_the_notes_go_to_stderr_with_the_amount_of_dd(tmp_path, monkeypatch, capsys):
    _quick_notes(monkeypatch)
    dd = _program(tmp_path, "dd", seconds=1.6)
    out = flash_cmd._spawn([dd, f"of={CARD}"], True)
    said = capsys.readouterr()
    assert out.success and said.out == ""
    lines = said.err.splitlines()
    assert 2 <= len(lines) <= 4 and set(lines) == {
        f"tan: `dd` has been writing to {CARD} for more than 1 minute (4096 bytes so far). tan has no time "
        f"limit for it. Ctrl-C stops it, and {CARD} may then be incomplete."}


@posix
def test_a_note_does_not_go_into_the_progress_line(tmp_path, monkeypatch, capfd):
    """The terminal shows the progress of `dd`, and it does not end its line."""
    _quick_notes(monkeypatch, every=60)
    dd = _program(tmp_path, "dd", seconds=1.2)
    assert flash_cmd._spawn_pipeline([sys.executable, "-c", ""], [dd, f"of={CARD}"], False).success
    assert "4 kB/s\ntan: `dd` has been writing" in capfd.readouterr().err


def test_a_quick_write_says_nothing(capsys):
    assert flash_cmd._spawn([sys.executable, "-c", "print('x')"], True).success
    assert capsys.readouterr() == ("", "")


# ── Ctrl-C ──────────────────────────────────────────────────────────────────


def _ctx(capture=True):
    return SimpleNamespace(
        capture=capture, venv_bin=None, workspace=None, stopped_by=[], ctrl_c_in=[])


def _flash(argv, ctx):
    return flash_west.run(FlashPlan(argv=tuple(argv), ok_message=""), ctx, "a55", {})


@posix
@pytest.mark.parametrize("stubborn", [False, True])
@pytest.mark.parametrize("capture", [True, False])
def test_ctrl_c_ends_a_write(tmp_path, monkeypatch, capsys, capture, stubborn):
    monkeypatch.setattr(flash_long_write, "TERM_S", 0.5)
    dd = _program(tmp_path, "dd", stubborn=stubborn)
    _press(tmp_path, "dd")
    with pytest.raises(KeyboardInterrupt):
        _flash([dd, f"of={CARD}"], _ctx(capture))
    assert not _runs(_wait_for(tmp_path / "dd.pid"))
    assert capsys.readouterr().err.endswith(f"{DISK_TEXT}\n")
    assert interrupt_note.added_to("interrupted") == f"interrupted: {DISK_TEXT}"
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@posix
@pytest.mark.parametrize("stubborn", ["neither", "gunzip", "dd"])
def test_ctrl_c_leaves_neither_program_of_a_pipeline(tmp_path, monkeypatch, stubborn):
    monkeypatch.setattr(flash_long_write, "TERM_S", 0.5)
    left, dd = (_program(tmp_path, n, stubborn=n == stubborn) for n in ("gunzip", "dd"))
    _press(tmp_path, "gunzip", "dd", times=2)  # the second one must not end the clean-up
    with pytest.raises(KeyboardInterrupt):
        _flash([left, "-c", "x.wic.gz", "|", dd, f"of={CARD}"], _ctx())
    assert not any(_runs(_wait_for(tmp_path / f"{n}.pid")) for n in ("gunzip", "dd"))
    assert interrupt_note.added_to("") == f": {DISK_TEXT}"


@posix
def test_a_west_that_ends_with_code_0_after_ctrl_c_was_interrupted_too(tmp_path):
    west = _program(tmp_path, "west", body=(
        "import os, pathlib, time\n"
        "pid = pathlib.Path(__file__).parent / 'west.pid'\n"
        "try:\n    pid.write_text(str(os.getpid()))\n    time.sleep(30)\n"
        "except KeyboardInterrupt:\n    pass\n"))

    def both():  # as in a terminal
        pid = _wait_for(tmp_path / "west.pid")
        os.kill(pid, signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=both, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        _flash([west, "flash"], _ctx())
    assert interrupt_note.added_to("") == f": {BOARD_TEXT}"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux shows them")
def test_the_runner_of_west_is_stopped_and_a_program_apart_is_named(tmp_path):
    """The second one can be a helper of the build, or a runner in its own session: tan cannot tell."""
    for name in ("runner", "helper"):
        _program(tmp_path, name)
    west = _program(tmp_path, "west", body=(
        "import os, pathlib, subprocess, time\n"
        "here = pathlib.Path(__file__).parent\n"
        "subprocess.Popen([here / 'helper'], start_new_session=True)\n"
        "subprocess.Popen([here / 'runner'])\n"
        "(here / 'west.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n"))
    _press(tmp_path, "west", "runner", "helper")
    with pytest.raises(KeyboardInterrupt):
        _flash([west, "flash"], _ctx())
    helper = _wait_for(tmp_path / "helper.pid")
    try:
        assert not _runs(_wait_for(tmp_path / "runner.pid")) and _runs(helper)
        assert interrupt_note.added_to("") == (
            ": `west flash` was stopped before its end, so the board may hold an incomplete program. tan did not "
            f"stop PID {helper} (helper), which it started and which may still be writing. Keep the board switched "
            "on, wait until no such program writes to the board, then run the same command again and let it finish.")
    finally:
        os.kill(helper, signal.SIGKILL)


@posix
def test_a_program_that_cannot_be_stopped_is_named(tmp_path, monkeypatch):
    """Like a `dd` that waits for a slow card inside of the system."""
    for limit in ("OWN_END_S", "TERM_S", "KILL_S"):
        monkeypatch.setattr(flash_long_write, limit, 0.1)
    monkeypatch.setattr(flash_long_write.Write, "_send", lambda _self, _kill: None)
    dd = _program(tmp_path, "dd", stubborn=True)
    _press(tmp_path, "dd")
    try:
        out = flash_cmd._spawn([dd, f"of={CARD}"], True)
    finally:
        pid = _wait_for(tmp_path / "dd.pid")
        os.kill(pid, signal.SIGKILL)
    assert not out.success and out.stderr == (
        f"The write was interrupted, but dd (PID {pid}) did not end and may still be writing, so {CARD} may "
        "hold an incomplete image. Wait until it has ended, then run the same command again.")


def test_a_signal_after_the_end_of_the_program_keeps_the_good_write(monkeypatch):
    """But no other entry starts."""
    outcome = flash_long_write.Write.outcome

    def late(write, made):
        signal.raise_signal(signal.SIGINT)
        return outcome(write, made)

    monkeypatch.setattr(flash_long_write.Write, "outcome", late)
    ctx = _ctx()
    assert _flash([sys.executable, "-c", ""], ctx).success
    assert ctx.ctrl_c_in == ["a55"] and not ctx.stopped_by


# ── the whole command ───────────────────────────────────────────────────────


def _start(tmp_path, *options, ignored=None, seconds=30, note_s=0.2, stderr=subprocess.PIPE):
    """`tan flash` of a card with a `dd` that is only a script. `stderr=None`: closed, as with `2>&-`."""
    tools = tmp_path / "tools"
    tools.mkdir()
    _program(tools, "dd", seconds=seconds)
    _program(tools, "gunzip", seconds=seconds)
    build = tmp_path / "build"
    build.mkdir()
    (build / "a.wic.gz").write_bytes(b"x")
    (build / "system-manifest.yaml").write_text(
        "schema_version: 1\nslices:\n"
        "  - core_id: a55\n    os: yocto\n    status: ok\n    flash_method: yocto_wic\n"
        f"    output_artefact: a.wic.gz\n    flash_args: {{target: {CARD}, confirm: true}}\n",
        encoding="utf-8")
    code = ("import signal, sys\nsignal.signal(signal.SIGINT, signal.default_int_handler)\n"
            "from tan.commands import flash_cmd, flash_long_write\n"
            f"flash_long_write.FIRST_NOTE_S = {note_s}\n"
            "flash_cmd._yocto_wic_block_device_refusal = lambda *a, **k: None\n"
            "from tan.cli import main\nsys.argv = ['tan', *sys.argv[1:]]\nmain()\n")
    (tmp_path / "sdk" / "scripts").mkdir(parents=True)
    (tmp_path / "sdk" / "scripts" / "alp_project.py").write_text("")

    def at_start():
        # The test run itself can have it ignored (`nohup`).
        signal.signal(signal.SIGHUP, signal.SIG_IGN if ignored == signal.SIGHUP else signal.SIG_DFL)
        if stderr is None:
            os.close(2)

    proc = subprocess.Popen(
        [sys.executable, "-c", code, "flash", "--build-root", str(build),
         "--sdk-root", str(tmp_path / "sdk"), *options],
        stdout=subprocess.PIPE, stderr=stderr, text=True, cwd=tmp_path,
        env={**os.environ, "PATH": str(tools), "PYTHONPATH": str(PYTHON_ROOT)}, start_new_session=True,
        preexec_fn=at_start)
    try:
        pids = [_wait_for(tools / f"{n}.pid", 60, proc) for n in ("gunzip", "dd")]
    except AssertionError:
        proc.kill()
        raise AssertionError(proc.communicate()) from None
    time.sleep(0.8)
    return proc, pids


@posix
@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize("number", [n for n in map(
    lambda name: getattr(signal, name, None), ("SIGINT", "SIGTERM", "SIGHUP")) if n is not None])
def test_the_whole_command(tmp_path, number, as_json):
    proc, pids = _start(tmp_path, *(("--format", "json") if as_json else ()))
    # Ctrl-C in a terminal reaches all of them.
    (os.killpg if number == signal.SIGINT else os.kill)(proc.pid, number)
    out, err = proc.communicate(timeout=60)
    assert not any(map(_runs, pids)) and "Traceback" not in err
    assert f"tan: `dd` has been writing to {CARD}" in err
    if not as_json:
        assert proc.returncode == 128 + number and out == ""
        # Once, and not behind the progress of `dd`.
        assert err.count(DISK_TEXT) == 1
        assert "\n\n\n" not in err
        assert not [line for line in err.splitlines() if "kB/s" in line and ("tan" in line or "a55" in line)], err
        return
    envelope = json.loads(out)
    assert proc.returncode == envelope["exitCode"] == 1 and not envelope["ok"], out
    issue = next(i for i in envelope["issues"] if i["code"] == "cli.interrupted")
    assert issue["message"] == {
        signal.SIGINT: f"interrupted (Ctrl-C): {DISK_TEXT}",
    }.get(number, f"tan was told to end ({number.name}) and started no other entry. {DISK_TEXT}")
    if number != signal.SIGINT:
        (entry,) = envelope["data"]["entries"]
        assert envelope["data"]["interrupted"] == number.name
        assert entry["status"] == "failed" and entry["message"] == f"yocto_wic[a55]: {DISK_TEXT}"


# ── a signal at any moment (#1739) ──────────────────────────────────────────


@pytest.fixture
def terms():
    """SIGTERM does not end the test run: the ones that reach the old handler are counted."""
    got = []
    old = signal.signal(signal.SIGTERM, lambda number, _frame: got.append(number))
    yield got
    signal.signal(signal.SIGTERM, old)


def _handlers():
    return {n: signal.getsignal(getattr(signal, n)) for n in flash_long_write._SIGNALS if hasattr(signal, n)}


@posix
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_right_after_the_outcome_is_not_lost(monkeypatch, terms, number):
    outcome = flash_long_write.Write.outcome

    def late(write, made):
        out = outcome(write, made)
        signal.raise_signal(number)
        return out

    monkeypatch.setattr(flash_long_write.Write, "outcome", late)
    ctx, before = _ctx(), _handlers()
    assert _flash([sys.executable, "-c", ""], ctx).success
    assert (ctx.ctrl_c_in == ["a55"]) is (number == signal.SIGINT)
    assert bool(ctx.stopped_by) is (number == signal.SIGTERM)
    assert _handlers() == before and not terms


@posix
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("moment", range(8))
def test_a_signal_while_the_handlers_come_back_is_not_lost(monkeypatch, terms, number, moment):
    """`moment`: before or after the first, second, ... handler comes back."""
    real, calls, before = signal.signal, [0], _handlers()

    def change(which, handler):
        if handler not in before.values():  # tan's own one
            return real(which, handler)
        place = calls[0]
        calls[0] += 2
        if place == moment:
            signal.raise_signal(number)
        out = real(which, handler)
        if place + 1 == moment:
            signal.raise_signal(number)
        return out

    monkeypatch.setattr(flash_long_write.signal, "signal", change)
    ctx = _ctx()
    try:
        assert _flash([sys.executable, "-c", ""], ctx).success
        ended = bool(ctx.ctrl_c_in or ctx.stopped_by or terms)
    except KeyboardInterrupt:
        ended = True
    assert calls[0] == 8, "SIGINT, SIGTERM, SIGHUP and SIGQUIT"
    assert ended and _handlers() == before


@posix
def test_the_handlers_are_the_old_ones_after_a_good_and_after_a_stopped_write(tmp_path, terms):
    before = _handlers()
    assert _flash([sys.executable, "-c", ""], _ctx()).success
    assert _handlers() == before
    dd = _program(tmp_path, "dd")
    _press(tmp_path, "dd", number=signal.SIGTERM)
    assert not _flash([dd, f"of={CARD}"], _ctx()).success
    assert _handlers() == before


@posix
def test_a_west_that_ends_with_code_0_after_sigterm_is_no_good_write(tmp_path, terms):
    west = _program(tmp_path, "west", body=(
        "import os, pathlib, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
        "(pathlib.Path(__file__).parent / 'west.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n"))
    _press(tmp_path, "west", number=signal.SIGTERM)
    ctx = _ctx()
    out = _flash([west, "flash"], ctx)
    assert out.returncode == 0 and not out.success and out.stderr == BOARD_TEXT
    assert ctx.stopped_by == [("a55", "signal")]


@posix
def test_an_error_during_the_wait_leaves_no_program(tmp_path, monkeypatch):
    _quick_notes(monkeypatch)
    before = _handlers()
    left, dd = (_program(tmp_path, n) for n in ("gunzip", "dd"))

    def note(_write, _said):
        _wait_for(tmp_path / "gunzip.pid"), _wait_for(tmp_path / "dd.pid")
        raise RuntimeError("planted")

    monkeypatch.setattr(flash_long_write.Write, "_note", note)
    with pytest.raises(RuntimeError, match="planted"):
        flash_cmd._spawn_pipeline([left], [dd, f"of={CARD}"], True)
    assert not any(_runs(_wait_for(tmp_path / f"{n}.pid")) for n in ("gunzip", "dd"))
    assert _handlers() == before


@posix
def test_after_ctrl_c_the_program_has_a_second_to_end_by_itself(tmp_path):
    west = _program(tmp_path, "west", body=(
        "import os, pathlib, signal, sys, time\n"
        "here = pathlib.Path(__file__).parent\n"
        "signal.signal(signal.SIGTERM, lambda *a: ((here / 'how').write_text('SIGTERM'), os._exit(1)))\n"
        "try:\n    (here / 'west.pid').write_text(str(os.getpid()))\n    time.sleep(30)\n"
        "except KeyboardInterrupt:\n    time.sleep(0.4)\n    (here / 'how').write_text('by itself')\n"))

    def both():
        pid = _wait_for(tmp_path / "west.pid")
        os.kill(pid, signal.SIGINT)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=both, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        _flash([west, "flash"], _ctx())
    assert (tmp_path / "how").read_text() == "by itself"


@posix
def test_a_second_signal_after_the_write_does_not_hide_the_text(tmp_path, capsys, terms):
    """SIGTERM ended the write, and Ctrl-C ends tan before its output is there."""
    dd = _program(tmp_path, "dd")
    _press(tmp_path, "dd", number=signal.SIGTERM)

    def both():
        _flash([dd, f"of={CARD}"], _ctx())
        signal.raise_signal(signal.SIGINT)

    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(both)
    assert capsys.readouterr().err == f"{DISK_TEXT}\n"
    assert interrupt_note.added_to("") == f": {DISK_TEXT}"


@posix
def test_the_result_does_not_begin_in_the_progress_line(tmp_path, capfd, terms):
    dd = _program(tmp_path, "dd")
    _press(tmp_path, "dd", number=signal.SIGTERM)
    assert not _flash([sys.executable, "-c", "", "|", dd, f"of={CARD}"], _ctx(capture=False)).success
    assert capfd.readouterr().err.endswith("4 kB/s\n")


def test_a_note_without_a_thread_does_not_end_the_write(monkeypatch):
    """Python could not start one: `RuntimeError: can't start new thread`."""
    _quick_notes(monkeypatch)
    start, asked = threading.Thread.start, []

    def none(thread):
        if thread._target is flash_long_write._write_raw:
            asked.append(1)
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", none)
    # pytest's own stderr has no real handle.
    monkeypatch.setattr(sys, "stderr", sys.__stderr__)
    assert flash_cmd._spawn([sys.executable, "-c", "import time; time.sleep(1)"], True).success
    assert asked


# ── the two programs of a pipeline ──────────────────────────────────────────


@posix
def test_a_dd_that_fails_early_ends_the_decompressor(monkeypatch):
    """tan must not hold the pipe between them open."""
    monkeypatch.setattr(flash_cmd, "_FLASH_TIMEOUT_S", 3.0)
    left = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(8 << 20))"]
    out = flash_cmd._spawn_pipeline(left, [sys.executable, "-c", "raise SystemExit(3)"], True)
    assert not out.success and "did not end" not in out.stderr


#: Gives all of its image and then hangs.
HANGS = ("import os, pathlib, time\nos.close(1)\ntime.sleep(0.5)\n"
         "(pathlib.Path(__file__).parent / 'gunzip.pid').write_text(str(os.getpid()))\ntime.sleep(30)\n")


@posix
def test_a_note_after_the_end_of_dd_names_the_decompressor(tmp_path, monkeypatch, capsys):
    _quick_notes(monkeypatch, every=60)
    monkeypatch.setattr(flash_cmd, "_FLASH_TIMEOUT_S", 1.0)
    left, dd = _program(tmp_path, "gunzip", body=HANGS), _program(tmp_path, "dd", seconds=0)
    assert not flash_cmd._spawn_pipeline([left], [dd, f"of={CARD}"], True).success
    assert capsys.readouterr().err == (
        "tan: `dd` has ended, and tan has been waiting for `gunzip` for more than 1 minute. If it does not end "
        "by itself, tan ends it.\n")


@posix
def test_ctrl_c_after_the_end_of_dd_does_not_say_that_dd_was_stopped(tmp_path):
    left, dd = _program(tmp_path, "gunzip", body=HANGS), _program(tmp_path, "dd", seconds=0)
    _press(tmp_path, "gunzip", "dd")
    with pytest.raises(KeyboardInterrupt):
        _flash([left, "|", dd, f"of={CARD}"], _ctx())
    assert interrupt_note.added_to("") == (
        f": `dd` had ended, but `gunzip` was stopped before its end, so tan cannot tell whether the image on "
        f"{CARD} is complete. Do not start a board from it: run the same command again and let it finish.")


# ── programs that tan cannot see, or does not stop ──────────────────────────


@posix
def test_where_tan_cannot_see_the_children_it_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(flash_long_write.pt, "SEES_ALL", False)
    west = _program(tmp_path, "west")
    _press(tmp_path, "west")
    with pytest.raises(KeyboardInterrupt):
        _flash([west, "flash"], _ctx())
    assert interrupt_note.added_to("") == f": {UNSEEN_TEXT}"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux shows them")
def test_a_runner_counts_until_it_is_gone(monkeypatch):
    """A killed one loses its marker before it closes its files and its USB device (tan-cli#1741)."""
    runner = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    seen = [[runner.pid], []]
    monkeypatch.setattr(flash_long_write.pt, "marked_pids", lambda _marker: seen.pop(0) if seen else [])
    write = flash_long_write.Write(["west", "flash"], shown=False)
    try:
        assert write._others() == [runner.pid] == write._others()
    finally:
        runner.kill()
        runner.communicate()
    assert write._others() == []


@posix
@pytest.mark.parametrize("capture", [True, False])
def test_a_program_that_asks_a_question_nobody_sees_gets_no_input(capture):
    """In a JSON run its question is only in the output that tan keeps."""
    read, write = os.pipe()
    old = os.dup(0)
    os.dup2(read, 0)
    timer = threading.Timer(2.0, os.write, (write, b"answer\n"))
    timer.start()
    try:
        out = flash_cmd._spawn([sys.executable, "-c", "import sys; print(repr(sys.stdin.readline()))"], capture)
    finally:
        os.dup2(old, 0)
        timer.join()
        for fd in (read, write, old):
            os.close(fd)
    assert out.stdout.strip() == ("''" if capture else r"'answer\n'")


def test_after_a_good_write_the_next_entry_names_nothing_to_do(monkeypatch):
    from tan.commands import flash_write_guard

    outcome = flash_long_write.Write.outcome

    def late(write, made):
        flash_long_write.signal.raise_signal(signal.SIGTERM)
        return outcome(write, made)

    old = signal.signal(signal.SIGTERM, lambda *_a: None)
    try:
        monkeypatch.setattr(flash_long_write.Write, "outcome", late)
        ctx = _ctx()
        assert _flash([sys.executable, "-c", ""], ctx).success
    finally:
        signal.signal(signal.SIGTERM, old)
    (entry,) = flash_write_guard.not_started(SimpleNamespace(kind="slice", id="m55", co_slices=()), ctx)
    assert entry.message == (
        "m55: not started, nothing was written for it, because tan was told to end during the write of a55. "
        "To write it, flash only the entries that were not started.")


@posix
def test_an_ignored_signal_stays_ignored(tmp_path):
    """`nohup tan flash`."""
    proc, pids = _start(tmp_path, ignored=signal.SIGHUP)
    proc.send_signal(signal.SIGHUP)
    time.sleep(1)
    assert proc.poll() is None and all(map(_runs, pids))
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=60)
    assert proc.returncode == 143 and "SIGHUP" not in err and not any(map(_runs, pids))



# ── a stderr that nobody reads ──────────────────────────────────────────────


def _full_stderr(tmp_path, *options, **more):
    """tan with a stderr that is full before its first note."""
    read, write = os.pipe()
    proc, pids = _start(tmp_path, *options, stderr=write, note_s=2.5, **more)
    os.set_blocking(write, False)
    for size in (4096, 1):
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(write, b"x" * size)
    os.set_blocking(write, True)
    os.close(write)
    time.sleep(3)  # the note hangs now
    return proc, pids, read


def _read_all(read, into):
    with os.fdopen(read, "rb") as pipe:
        into.append(pipe.read().decode().replace("x", ""))


@posix
@pytest.mark.parametrize("what", ["good end", "SIGINT", "SIGTERM"])
@pytest.mark.parametrize("as_json", [True, False])
def test_a_stderr_that_is_read_late(tmp_path, what, as_json):
    """The write ends while a note of tan hangs. The result is the usual one, and Python does not crash."""
    proc, pids, read = _full_stderr(
        tmp_path, *(("--format", "json") if as_json else ()), seconds=6 if what == "good end" else 30)
    if what != "good end":
        proc.send_signal(getattr(signal, what))
    end = time.monotonic() + 30
    while any(map(_runs, pids)):
        assert time.monotonic() < end
        time.sleep(0.1)
    time.sleep(2.5)
    err: list[str] = []
    reader = threading.Thread(target=_read_all, args=(read, err))
    reader.start()
    out, _ = proc.communicate(timeout=60)
    reader.join(30)
    assert "Fatal Python error" not in err[0]
    text = {"good end": 0, "SIGINT": 130, "SIGTERM": 143}[what]
    assert proc.returncode == (text if not as_json or not text else 1), err
    if as_json:
        assert json.loads(out)["exitCode"] == proc.returncode
        assert what == "good end" or DISK_TEXT in out
    elif text:
        assert DISK_TEXT in err[0]


@posix
@pytest.mark.parametrize("as_json", [True, False])
def test_ctrl_c_ends_tan_when_nobody_ever_reads_stderr(tmp_path, as_json):
    proc, pids, read = _full_stderr(tmp_path, *(("--format", "json") if as_json else ()))
    try:
        proc.send_signal(signal.SIGINT)
        out, _ = proc.communicate(timeout=20)
        assert proc.returncode == (1 if as_json else 130) and not any(map(_runs, pids))
        assert not as_json or DISK_TEXT in out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        os.close(read)


@posix
@pytest.mark.parametrize("number", [None, signal.SIGINT, signal.SIGTERM])
def test_a_note_with_a_closed_stderr_does_not_end_the_write(tmp_path, number):
    """In a JSON run `sys.stderr` is tan's own object then, with nothing behind it."""
    proc, pids = _start(tmp_path, "--format", "json", stderr=None, seconds=30 if number else 3)
    if number:
        proc.send_signal(number)
    out, _ = proc.communicate(timeout=60)
    envelope = json.loads(out)
    assert proc.returncode == envelope["exitCode"] == (1 if number else 0), out
    assert not any(map(_runs, pids)) and (DISK_TEXT in out) == bool(number)


# ── the texts ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("argv, job", [
    (["/usr/bin/dd", "if=a", "of=/dev/x"], words.Job("dd", "/dev/x")),
    (["bmaptool", "copy", "a.wic", "/dev/x"], words.Job("bmaptool", "/dev/x")),
    (["/v/bin/west", "flash", "--build-dir", "b"], words.Job("west flash")),
    (["west.exe", "flash"], words.Job("west flash")),
    (["cmake", "--build", "b"], words.Job("cmake")),
    (["ssh", "h", "x"], words.Job("ssh", remote=True)),
])
def test_what_is_written(argv, job):
    assert words.job(argv) == job


@pytest.mark.parametrize("program, said, amount", [
    ("dd", "\r10 bytes copied\r5000 bytes (5.0 kB) copied, 2 s", 5000),
    ("dd", "\r4 bytes (4 B, 4 B) copied\n1+0 records in\n", 4),
    ("dd", "0 bytes", None),  # it can be the rest of a longer number
    ("dd", "", None),
    ("west flash", "\r5000 bytes", None),
])
def test_the_amount(program, said, amount):
    assert words.written(words.Job(program), said) == amount


def test_a_program_that_did_not_end_and_one_that_tan_did_not_stop():
    west = words.Job("west flash")
    assert words.interrupted(west, ["west (PID 5)", "PID 6 (runner)"], ["PID 7 (openocd)"]) == (
        "The write was interrupted, but west (PID 5) and PID 6 (runner) did not end and may still be writing, so "
        "the board may hold an incomplete program. Wait until that has ended. tan did not stop PID 7 (openocd), "
        "which it started and which may still be writing too: wait until no such program writes to the board. Then "
        "run the same command again.")


def test_the_note_for_a_board():
    assert words.still_running(words.Job("west flash"), 380, None) == (
        "tan: `west flash` has been running for more than 6 minutes and may be writing to the board. tan has "
        "no time limit for it. Ctrl-C stops it, and the board may then be incomplete.")


def test_the_first_text_comes_when_that_of_jlink_comes():
    from tan.core.jlink_session import HANG_LIMIT_S

    assert flash_long_write.FIRST_NOTE_S == HANG_LIMIT_S
