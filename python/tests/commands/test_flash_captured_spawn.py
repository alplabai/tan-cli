# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: tan never kills a J-Link that writes the flash, not at a Ctrl-C and not at its own
time limit. Real programs, no J-Link."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from tan.commands import flash_captured_spawn, flash_cmd, flash_interrupt

#: Says something, then "writes" for a while.
SLOW = ("import pathlib, sys, time; print('started', flush=True); time.sleep(1.5); "
        "pathlib.Path(sys.argv[1]).write_text('done')")


def _finished(path, seconds=6.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not path.exists():
        time.sleep(0.05)
    return path.exists()


@pytest.mark.parametrize("capture", [True, False])
@pytest.mark.parametrize("keep", [True, False])
def test_the_time_limit(tmp_path, keep, capture):
    out = flash_cmd._spawn(
        [sys.executable, "-c", SLOW, str(tmp_path / "f")], capture, 0.7, keep_running=keep)
    assert out.timed_out and not out.success and "started" in out.stderr
    assert out.stderr.endswith("still runs" if keep else "was killed")
    assert _finished(tmp_path / "f", 6.0 if keep else 2.0) == keep


@pytest.mark.skipif(os.name == "nt", reason="Python sees the Ctrl-C only after the program there")
@pytest.mark.parametrize("keep", [True, False])
def test_ctrl_c(tmp_path, keep):
    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    timer = threading.Timer(0.7, os.kill, (os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            flash_captured_spawn.run(
                [sys.executable, "-c", SLOW, str(tmp_path / "f")], keep, 30, env=os.environ)
    finally:
        timer.join()
        signal.signal(signal.SIGINT, old)
    assert _finished(tmp_path / "f", 6.0 if keep else 2.0) == keep


def test_the_output_is_that_of_subprocess_run():
    code = "import sys; print('a'); print('\\u00fc'); print('e', file=sys.stderr); sys.exit(3)"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    got = [flash_captured_spawn.run([sys.executable, "-c", code], keep, 30, env=env)
           for keep in (True, False)]
    assert [(g.returncode, g.stdout, g.stderr) for g in got] == [(3, "a\n\u00fc\n", "e\n")] * 2


class _Seen(Exception):
    pass


@pytest.mark.parametrize("orig", [None, "", "/usr/lib/host"])
@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize("keep", [True, False])
def test_the_program_gets_exactly_the_environment_of_the_flash(
        tmp_path, monkeypatch, keep, frozen, orig):
    """`frozen`: a packaged tan. `orig`: its `LD_LIBRARY_PATH_ORIG`, which can be missing."""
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

    extra = {"TAN_TEST": "1"}
    expected = {**flash_cmd._child_env(tmp_path), **extra}
    monkeypatch.setattr(flash_captured_spawn.subprocess, "Popen" if keep else "run", start)
    with pytest.raises(_Seen):
        flash_cmd._spawn(
            ["JLinkExe"], True, 5, venv_bin=tmp_path, extra_env=extra, keep_running=keep)
    assert seen == [expected]
    packaged_only = None if frozen else "/tan/_internal"
    assert seen[0].get("LD_LIBRARY_PATH") == {None: packaged_only, "": None}.get(orig, orig)


def test_only_the_write_session_is_kept(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(flash_cmd, "_spawn", lambda *a, **k: seen.append(k.get("keep_running")))
    write, check = "connect\nloadbin a.bin 0x80000000, noreset\nexit\n", "ShowEmuList\nexit\n"

    def spawn(script):
        flash_cmd._spawn_jlink(["JLinkExe"], script, True, 5)

    spawn(write)  # such as `--ram`: it writes no flash
    with flash_interrupt.writing(None, "m55_hp", []):
        spawn(check)
        spawn(write)
    spawn(write)
    assert seen == [None, None, True, None]


def test_the_limit_of_a_kept_program_is_a_time_limit():
    assert issubclass(flash_captured_spawn.StillRuns, subprocess.TimeoutExpired)
