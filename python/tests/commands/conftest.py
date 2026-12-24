# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1312: `tan flash` enumerates the host's J-Links (read-only sysfs)
before a Flow D entry. A bench host carries several, which would refuse every
pre-existing in-process Flow D test for a reason it is not about -- so by
default no probe is visible. Tests of the selection inject their own
enumerator (or patch `flash_cmd.enumerate_jlinks` again); subprocess runs get
the same default from `tests/commands/_no_usb/sitecustomize.py`.

The same shape for the yocto_wic in-use guard: the real write path asks the
host whether the target is mounted, which differs per CI image (no /sys on
macOS). Every test gets a host with nothing mounted and nothing claimed;
`test_yocto_wic_target_in_use.py` installs its own fake over this one."""
import subprocess
import tempfile
import uuid

import pytest

from tan.commands import (
    flash_cmd, flash_detached, flash_raw, flash_sector_guard, jlink_running,
)
from tan.commands import jlink_detached as jd
from tan.commands import jlink_notes, jlink_runner
from tan.core import jlink_session as js
from tan.core.block_busy import HostFs
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_crash import crashed


@pytest.fixture(autouse=True)
def _no_visible_jlinks(monkeypatch):
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [])


class _FakeProcess:
    """The program of a write session whose J-Link is a test double. `None`: it still runs."""

    pid = 4242

    def __init__(self, code):
        self.code, self.looks = code, 0

    def poll(self):
        self.looks += 1
        return None if self.looks < 3 else self.code


@pytest.fixture(autouse=True)
def _write_session_of_a_test_double(request, monkeypatch):
    """tan-cli#1731: the write session starts detached. When a test replaced `flash_cmd._spawn_jlink`
    or another start of `flash_cmd`, that double also does the write here, and everything around the
    start is the real code. The double is a wrapper, but J-Link itself when it says that it
    crashed."""
    if request.module.__name__.rpartition(".")[2].startswith("test_jlink_"):
        return  # these replace parts of the start itself

    def starts():
        return (flash_cmd._spawn_jlink, flash_cmd._execute, flash_cmd._spawn, subprocess.run,
                subprocess.Popen)

    real, doubles, execute = jd.run_write, starts(), flash_cmd._execute

    def start(plan, ticket, exe):
        if flash_cmd._execute is not execute:
            return flash_cmd._execute(plan, True, None, ticket.cwd, None, jlink_exe=exe)
        env = {"extra_env": ticket.env} if ticket.env else {}
        return flash_cmd._spawn_jlink(
            list(plan.argv), plan.jlink_script, True, 5.0, None, ticket.cwd, exe, **env)

    def run_write(ticket, exe, show=None):
        if starts() == doubles:
            return real(ticket, exe, show)
        script = (ticket.folder / "session.jlink").read_text(encoding="utf-8")
        plan = FlashPlan(argv=tuple(ticket.argv[:-1]), ok_message="",
                         jlink_script=script.removeprefix(js.SCRIPT_PREAMBLE))
        monkeypatch.setattr(jd, "_STEP_S", 0)
        monkeypatch.setattr(jd, "_DOUBT_S", 0)
        made[str(ticket.folder)] = flash_sector_guard.is_wrapper(exe) is False
        with jd._Signals() as signals:
            ticket.use(exe)
            try:
                outcome = start(plan, ticket, exe)
            except BaseException:  # the test kills tan
                ticket.close()
                raise
            ticket.direct = crashed(outcome.returncode)
            for name, text in (("stdout.log", outcome.stdout), ("stderr.log", outcome.stderr)):
                (ticket.folder / f"{name}.part").write_text(text, encoding="utf-8")
            ticket.close()
            for name in ("stdout.log", "stderr.log"):
                (ticket.folder / f"{name}.part").replace(ticket.folder / name)
            if not outcome.started:
                return jd.WriteResult(jd.End.NOT_STARTED, ticket.folder, error=outcome.stderr)
            if outcome.timed_out:
                (ticket.folder / "stdout.log").unlink()  # tan cannot tell
            return jd.Running(ticket, _FakeProcess(
                0 if outcome.success else outcome.returncode or 1), True).wait(
                signals.got, show)

    made: dict[str, bool] = {}  # folder: J-Link was started without a wrapper
    real_runs = jd.session_runs

    def session_runs(folder):
        """Of a session without an end: `jlink_running.running` of the test knows whether the
        J-Link of the double still runs."""
        if str(folder) not in made:
            return real_runs(folder)
        runs = jlink_running.running(None)
        if runs:
            return jd.Runs.YES
        return jd.Runs.NO if runs is False and made[str(folder)] else jd.Runs.UNKNOWN

    monkeypatch.setattr(jd, "session_runs", session_runs)
    monkeypatch.setattr(jd, "run_write", run_write)
    monkeypatch.setattr(flash_detached, "CLOSING_S", 0)


@pytest.fixture(autouse=True)
def _own_flash_backup_store(monkeypatch, tmp_path_factory):
    """tan-cli#1712: never the store of the user who runs the tests. The folder is only made when
    a test writes to it."""
    state = str(tmp_path_factory.getbasetemp() / f"state-{uuid.uuid4().hex}")
    monkeypatch.setenv("LOCALAPPDATA", state)
    monkeypatch.setenv("XDG_STATE_HOME", state)


@pytest.fixture(autouse=True)
def _own_temp_folder_and_mram_window(request, monkeypatch, tmp_path_factory):
    """tan-cli#1712: a flash test leaves no `tan-*` folder in the temp folder of the user, and its
    SDK, which has no metadata, is one that knows the MRAM of an Ensemble E8."""
    if not request.module.__name__.rpartition(".")[2].startswith("test_flash_"):
        return
    folder = tmp_path_factory.getbasetemp() / f"t-{uuid.uuid4().hex[:8]}"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setattr(flash_raw, "_mram_window", lambda _ctx: (0x80000000, 0x580000))
    # tan-cli#1731: no real wait for a probe that restarts or a J-Link that still reads.
    monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_notes, "_sleep", lambda _s: None)


@pytest.fixture(autouse=True)
def _idle_host_for_yocto_wic(monkeypatch):
    monkeypatch.setattr(
        flash_cmd,
        "YOCTO_WIC_HOST_FS",
        HostFs(
            read_text=lambda _p: "",
            exists=lambda p: p.startswith("/sys/dev/block/"),
            isdir=lambda _p: True,
            rdev=lambda _p: (8, 0),
            listdir=lambda _p: [],
            open_excl=lambda _p: None,
        ),
    )
