# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1312: `tan flash` enumerates the host's J-Links (read-only sysfs)
before a Flow D entry. A bench host carries several, which would refuse every
pre-existing in-process Flow D test for a reason it is not about -- so by
default no probe is visible. Tests of the selection inject their own
enumerator (or patch `flash_cmd.enumerate_jlinks` again); subprocess runs get
the same default from `tests/child_guard.py`.

The same shape for the yocto_wic in-use guard: the real write path asks the
host whether the target is mounted, which differs per CI image (no /sys on
macOS). Every test gets a host with nothing mounted and nothing claimed;
`test_yocto_wic_target_in_use.py` installs its own fake over this one."""
import subprocess
import tempfile
import uuid

import pytest

from tan.commands import (
    flash_cmd, flash_detached, flash_jlink, flash_other_core, flash_raw, flash_sector_guard,
    flash_stopped, flash_west, jlink_running,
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


@pytest.fixture(autouse=True)
def _no_write_of_another_test(monkeypatch):
    """As at the start of `flash_stopped.run`: a test can call what is below it."""
    monkeypatch.setattr(flash_stopped, "_write", None)
    monkeypatch.setattr(flash_stopped, "_heard", [])
    monkeypatch.setattr(flash_stopped, "_without_jlink", None)
    monkeypatch.setattr(flash_stopped, "_was_cut", False)


@pytest.fixture(autouse=True)
def _boards_without_the_port_of_the_other_core(request, monkeypatch):
    """tan-cli#1825: the simulated boards of these tests have one core. `test_flash_other_core*` have two."""
    if not request.module.__name__.rpartition(".")[2].startswith("test_flash_other_core"):
        monkeypatch.setattr(flash_other_core, "has_ports", lambda _ctx: False)
        return
    # Those end tan in the middle of a session. On macOS the next command then looks at the names of all programs,
    # and another test can run a `JLinkExe` at that moment.
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)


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
    """tan-cli#1731: the write session starts detached, and so does a read session after a write that is
    not proven good. When a test replaced J-Link (`jlink_double`) or another start of `flash_cmd`, that
    double also does these sessions here, and everything around the start is the real code. The double is
    a wrapper, but J-Link itself when it says that it crashed."""
    if request.module.__name__.rpartition(".")[2].startswith("test_jlink_"):
        return  # these replace parts of the start itself

    def starts():
        return (flash_jlink.start, flash_cmd._execute, flash_cmd._spawn, subprocess.run,
                subprocess.Popen)

    real, doubles, execute = jd._run, starts(), flash_cmd._execute
    js_end = "Script processing completed."

    def start(plan, ticket, exe):
        if flash_cmd._execute is not execute and ticket.limit_s is None:
            with monkeypatch.context() as patch:  # the double can call the real one, which only reads
                patch.setattr(flash_jlink, "run", lambda argv, script, timeout, exe, _guard, cwd: (
                    flash_jlink.start(argv, script, timeout, exe, cwd)))
                return flash_cmd._execute(plan, True, None, ticket.cwd, None, jlink_exe=exe)
        env = {"extra_env": ticket.env} if ticket.env else {}
        return flash_jlink.start(list(plan.argv), plan.jlink_script, 5.0, exe, ticket.cwd, **env)

    def run(ticket, exe, show=None, before=()):
        if starts() == doubles:
            return real(ticket, exe, show, before)
        script = (ticket.folder / "session.jlink").read_text(encoding="utf-8")
        plan = FlashPlan(argv=tuple(ticket.argv[:-1]), ok_message="",
                         jlink_script=script.removeprefix(js.SCRIPT_PREAMBLE))
        monkeypatch.setattr(jd, "_STEP_S", 0)
        monkeypatch.setattr(jd, "_DOUBT_S", 0)
        made[str(ticket.folder)] = flash_sector_guard.is_wrapper(exe) is False
        with jd._Signals() as signals:
            signals.got += before
            ticket.use(exe)
            try:
                outcome = start(plan, ticket, exe)
            except BaseException:  # the test kills tan
                ticket.close()
                raise
            ticket.direct = crashed(outcome.returncode)
            stdout = outcome.stdout
            if "ShowEmuList" in script and outcome.success and js_end not in stdout:
                stdout += f"\n{js_end}\n"  # most doubles only give the probes
            for name, text in (("stdout.log", stdout), ("stderr.log", outcome.stderr)):
                (ticket.folder / f"{name}.part").write_text(text, encoding="utf-8")
            ticket.close()
            for name in ("stdout.log", "stderr.log"):
                (ticket.folder / f"{name}.part").replace(ticket.folder / name)
            if not outcome.started:
                return jd.WriteResult(jd.End.NOT_STARTED, ticket.folder, error=outcome.stderr)
            code = 0 if outcome.success else outcome.returncode or 1
            if outcome.timed_out and ticket.limit_s is not None:
                code, ticket.limit_s = None, 0.0  # it runs on, and tan does not wait
            elif outcome.timed_out:
                (ticket.folder / "stdout.log").unlink()  # tan cannot tell
            return jd.Running(ticket, _FakeProcess(code), True).wait(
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

    real_west = flash_west._detached

    def west(plan, ctx, *rest):
        """A `west flash` whose start is a test double."""
        if starts() == doubles:
            return real_west(plan, ctx, *rest)
        flash_stopped.cannot_tell()
        return flash_cmd._execute(plan, ctx.capture, ctx.venv_bin, ctx.workspace)

    monkeypatch.setattr(flash_west, "_detached", west)
    monkeypatch.setattr(jd, "session_runs", session_runs)
    monkeypatch.setattr(jd, "_run", run)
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
