# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1694: `tan doctor` and `tan flash` agree on which J-Link Commander is used, and
a JDK's `jlink` is refused by name. Fake files only; no J-Link program is started.

The doctor tests run the whole check list (`_collect`) and replace only the start of J-Link
programs, so they judge what doctor starts and says, not its helpers. The connection test has
its own file, `test_doctor_jlink_connection.py`."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from tan.commands import doctor_cmd, flash_cmd, jlink_process
from tan.commands.jlink_process import Spawned
from tan.core import jlink_binary
from tests.commands import jlink_double
from tests.commands.test_flash_command import _flow_d_run

BANNER = (
    "SEGGER J-Link Commander V9.50 (Compiled Jun 10 2026 12:27:02)\n"
    "DLL version V9.50, compiled Jun 10 2026 12:20:00\n\n"
)
#: What a file named `JLinkExe` needs to be found on PATH here.
EXE = ".exe" if os.name == "nt" else ""
#: The program SEGGER ships on this host.
SEGGER_NAME = "JLink.exe" if os.name == "nt" else "JLinkExe"

windows_only = pytest.mark.skipif(os.name != "nt", reason="needs Windows' PATH name matching")


def _exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """No J-Link on PATH or in TAN_JLINK; `tests/conftest.py` hides the install folders."""
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("TAN_JLINK", raising=False)
    return tmp_path


@pytest.fixture
def jdk_jlink(tmp_path):
    exe = _exe(tmp_path / "jdk" / "bin" / "jlink.exe")
    (tmp_path / "jdk" / "release").write_text('JAVA_VERSION="21.0.5"\n', encoding="utf-8")
    return exe


class FakeCommander:
    """Answers every start of a J-Link program with `output` and records it."""

    def __init__(self, monkeypatch, output=BANNER):
        self.output, self.started, self.scripts, self.argvs = output, [], [], []
        monkeypatch.setattr(jlink_process, "run_process", self._run)
        monkeypatch.setattr(doctor_cmd, "connection_verdict", lambda *_a: ("unknown", "", None))

    def _run(self, argv, exe, timeout, extra_env=None, watch=None, listener=None):
        self.started.append(exe)
        self.argvs.append(list(argv))
        assert argv[-2] == "-CommanderScript" and timeout > 0
        self.scripts.append(Path(argv[-1]).read_text(encoding="utf-8"))
        return Spawned(self.output, returncode=0)


def _doctor(project):
    checks = doctor_cmd._collect(None, workspace_root=str(project))
    return next(c for c in checks if c.name == "jlink")


def _install(tmp_path, monkeypatch, *names):
    folders = [tmp_path / "SEGGER" / name for name in names]
    for folder in folders:
        _exe(folder / SEGGER_NAME)
    monkeypatch.setattr(
        jlink_binary, "_install_roots", lambda env, platform: [str(f) for f in folders]
    )
    return [str(folder / SEGGER_NAME) for folder in folders]


# ── how doctor starts Commander ─────────────────────────────────────────────


def test_the_version_is_read_with_the_firmware_update_off_and_no_probe_open(host, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(_exe(host / "bin" / f"JLinkExe{EXE}")).parent))
    fake = FakeCommander(monkeypatch)
    assert _doctor(host).status == "pass"
    assert fake.scripts == ["exec DisableAutoUpdateFW\nexit\n"]
    assert fake.argvs[0][1:3] == ["-NoGui", "1"]


def test_doctor_finds_the_commander_in_an_install_folder(host, monkeypatch):
    (exe,) = _install(host, monkeypatch, "JLink_V1016")
    fake = FakeCommander(monkeypatch, BANNER.replace("V9.50", "V10.16"))
    check = _doctor(host)
    assert check.status == "pass" and "V10.16" in check.detail and exe in check.detail
    assert fake.started == [exe]


@pytest.mark.parametrize("name", ["JLinkExe", "JLink"])
def test_doctor_ignores_a_jlink_of_the_projects_own_venv(host, monkeypatch, name):
    """tan-cli#1336: `tan flash` never takes it, activated on PATH or not."""
    venv = host / "proj" / ".venv"
    _exe(venv / "bin" / f"{name}{EXE}")
    _exe(venv / "bin" / "JLink_x64.dll")  # so that `JLink` would pass as SEGGER's
    (venv / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    monkeypatch.setenv("PATH", str(venv / "bin"))
    fake = FakeCommander(monkeypatch)
    check = _doctor(host / "proj")
    assert fake.started == [] and check.status == "warn"
    assert str(venv) not in check.detail


def test_doctor_uses_tan_jlink(host, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(_exe(host / "bin" / f"JLinkExe{EXE}")).parent))
    mine = _exe(host / "mine" / "JLinkExe")
    monkeypatch.setenv("TAN_JLINK", mine)
    fake = FakeCommander(monkeypatch)
    assert mine in _doctor(host).detail and fake.started == [mine]


@pytest.mark.parametrize("missing", [False, True])
def test_doctor_says_why_tan_jlink_is_unusable_and_starts_nothing(
    host, monkeypatch, jdk_jlink, missing
):
    monkeypatch.setenv("PATH", str(Path(_exe(host / "bin" / f"JLinkExe{EXE}")).parent))
    named = str(host / "nope") if missing else jdk_jlink
    monkeypatch.setenv("TAN_JLINK", named)
    fake = FakeCommander(monkeypatch)
    check = _doctor(host)
    assert fake.started == [] and check.status == "warn"
    assert f"TAN_JLINK names {named}" in check.detail and "TAN_JLINK" in check.fix
    assert ("no file" if missing else "Java JDK") in check.detail


@windows_only
def test_doctor_never_starts_a_jdks_jlink(host, monkeypatch, jdk_jlink):
    monkeypatch.setenv("PATH", str(Path(jdk_jlink).parent))
    fake = FakeCommander(monkeypatch)
    check = _doctor(host)
    assert fake.started == [] and check.status == "warn" and "jdk" not in check.detail


# ── the version ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "tail",
    [
        "",
        "J-Link Command File read successfully.\nProcessing script file...\n"
        "J-Link>exec DisableAutoUpdateFW\nJ-Link>exit\n",
        # V9.88 and later print the result of `exec`.
        "Processing script file...\nJ-Link>exec DisableAutoUpdateFW\nResult: 0.00\nJ-Link>exit\n",
    ],
)
@pytest.mark.parametrize("before", ["", "wrapper 1.2 on 10.0\n"])
def test_the_version_is_read_with_and_without_an_exec_result(host, monkeypatch, before, tail):
    _install(host, monkeypatch, "JLink_V950")
    monkeypatch.setenv("PATH", str(Path(_exe(host / "bin" / f"JLinkExe{EXE}")).parent))
    FakeCommander(monkeypatch, before + BANNER + tail)
    check = _doctor(host)
    assert check.status == "pass" and "J-Link V9.50" in check.detail


def test_a_number_that_is_not_the_jlink_version_is_not_taken_for_it(host, monkeypatch):
    monkeypatch.setenv("PATH", str(Path(_exe(host / "bin" / f"JLinkExe{EXE}")).parent))
    FakeCommander(monkeypatch, "Result: 10.00\nFirmware: J-Link V11 compiled Apr 1 2025 10:02:30\n")
    check = _doctor(host)
    assert check.status == "warn" and "version could not be read" in check.detail


def test_the_hint_to_read_the_version_by_hand_opens_no_probe():
    """Commander started without the script opens the probe and may update its firmware."""
    fix = doctor_cmd.jlink_check(found="/usr/bin/JLinkExe", version=None).fix
    assert "exec DisableAutoUpdateFW" in fix and "-CommanderScript" in fix
    assert fix.index("DisableAutoUpdateFW") < fix.index("run `JLinkExe")
    assert "unprompted" not in fix


# ── no temp folder ──────────────────────────────────────────────────────────


@pytest.fixture
def no_temp_folder(monkeypatch):
    real = tempfile.mkstemp

    def mkstemp(*args, suffix=None, **kwargs):
        if suffix == ".jlink":
            raise FileNotFoundError(2, "No usable temporary directory found")
        return real(*args, suffix=suffix, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)


def test_doctor_keeps_its_report_without_a_temp_folder(host, monkeypatch, no_temp_folder):
    monkeypatch.setenv("PATH", str(Path(_exe(host / "bin" / f"JLinkExe{EXE}")).parent))
    fake = FakeCommander(monkeypatch)
    check = _doctor(host)
    assert fake.started == [] and check.status == "warn"
    assert "version could not be read" in check.detail


def test_flash_refuses_without_a_temp_folder(tmp_path, monkeypatch, no_temp_folder):
    started: list = []
    monkeypatch.setattr(jlink_process, "run_process", lambda *a, **_k: started.append(a))
    real = jlink_double.now()
    jlink_double.put(monkeypatch, lambda *a, **k: real(*a, **k))  # no double of `_flow_d_run`
    rc, data, _issues, _lines, _sdk = _flow_d_run(tmp_path, monkeypatch)
    entry = data["entries"][0]
    assert rc == 1 and entry["status"] == "failed" and started == []
    assert "J-Link did not start (could not spawn: cannot write its script file" in entry["message"]


# ── what tan did not use ────────────────────────────────────────────────────


def test_doctor_names_an_install_folder_it_passed_over(host, monkeypatch):
    used, unknown = _install(host, monkeypatch, "JLink_V974", "JLink")
    FakeCommander(monkeypatch)
    detail = _doctor(host).detail
    assert f"passed over {os.path.dirname(unknown)}," in detail and "set TAN_JLINK" in detail
    assert used in detail


def test_doctor_names_no_folder_when_none_was_passed_over(host, monkeypatch):
    _used, unknown = _install(host, monkeypatch, "JLink_V974", "JLink_V950")
    FakeCommander(monkeypatch)
    assert "passed over" not in _doctor(host).detail
    # A named binary decides alone: nothing was passed over.
    _install(host, monkeypatch, "JLink_V974", "JLink")
    monkeypatch.setenv("TAN_JLINK", unknown)
    assert "passed over" not in _doctor(host).detail


# ── a newer J-Link that PATH hides (tan-cli#1693) ───────────────────────────


def _on_path(host, monkeypatch, content="\x7fELF"):
    program = _exe(host / "bin" / f"JLinkExe{EXE}")
    Path(program).write_text(content, encoding="utf-8")
    monkeypatch.setenv("PATH", str(Path(program).parent))
    return program


def test_doctor_warns_when_path_has_an_older_j_link(host, monkeypatch):
    """The order stays: PATH wins, and the check says how to choose the newer one."""
    newest, _old = _install(host, monkeypatch, "JLink_V1016", "JLink_V974")
    used = _on_path(host, monkeypatch)
    fake = FakeCommander(monkeypatch)
    check = _doctor(host)
    assert len(fake.started) == 1 and check.status == "warn"
    started = fake.started[0]  # Windows spells the suffix as `%PATHEXT%` does
    assert started.lower() == used.lower() and check.detail.startswith(
        f"tan uses J-Link V9.50 from PATH ({started}), but the newer V10.16 is installed ({newest}). "
        "J-Link V9.50 (")
    assert check.fix == f"Set TAN_JLINK to {newest}, or put its folder first on PATH."


@pytest.mark.parametrize("folders,content", [
    (("JLink_V950",), "\x7fELF"), (("JLink_V946",), "\x7fELF"), (("JLink",), "\x7fELF"), ((), "\x7fELF"),
    (("JLink_V1016",), "#!/bin/sh\n")])  # a wrapper: its J-Link can run on another PC
def test_doctor_has_no_such_warning_otherwise(host, monkeypatch, folders, content):
    _install(host, monkeypatch, *folders)
    _on_path(host, monkeypatch, content)
    FakeCommander(monkeypatch)
    check = _doctor(host)
    assert check.status == "pass" and "is installed (" not in check.detail


def test_a_named_j_link_is_the_choice_of_the_user(host, monkeypatch):
    _install(host, monkeypatch, "JLink_V1016")
    monkeypatch.setenv("TAN_JLINK", _on_path(host, monkeypatch))
    FakeCommander(monkeypatch)
    assert _doctor(host).status == "pass"


@windows_only
def test_a_jlink_exe_without_seggers_library_is_named(host, monkeypatch):
    shim = _exe(host / "shims" / "JLink.exe")
    monkeypatch.setenv("PATH", str(host / "shims"))
    fake = FakeCommander(monkeypatch)
    detail = _doctor(host).detail
    message = flash_cmd._no_jlink_message(None, str(host))
    for text in (detail, message):
        # Lower case: the PATH lookup spells the suffix as `%PATHEXT%` does (`JLink.EXE`).
        assert shim.lower() in text.lower() and "--jlink or TAN_JLINK" in text
    assert "trusted location" in message and fake.started == []
    # Also when another J-Link was found instead.
    _install(host, monkeypatch, "JLink_V974")
    assert shim.lower() in _doctor(host).detail.lower()


@windows_only
def test_a_java_shim_is_not_named(host, monkeypatch):
    _exe(host / "shims" / "jlink.exe")
    monkeypatch.setenv("PATH", str(host / "shims"))
    assert "skipped" not in flash_cmd._no_jlink_message(None, str(host))


@windows_only
@pytest.mark.parametrize("skip_missing", [False, True])
def test_the_flow_d_refusal_names_the_skipped_jlink(tmp_path, monkeypatch, skip_missing):
    shim = _exe(tmp_path / "faketools" / "JLink.exe")
    _run_flash(monkeypatch, skip_missing, unlink=tmp_path / "faketools" / "JLinkExe.exe")
    _rc, data, _issues, _lines, _sdk = _flow_d_run(tmp_path, monkeypatch)
    entry = data["entries"][0]
    assert entry["status"] == ("skipped" if skip_missing else "failed")
    assert shim.lower() in entry["message"].lower() and "--jlink or TAN_JLINK" in entry["message"]


# ── a JDK's jlink named by the operator ─────────────────────────────────────


def _run_flash(monkeypatch, skip_missing, unlink=None):
    run = flash_cmd._run

    def wrapped(**kwargs):
        if unlink is not None:
            unlink.unlink()
        return run(**{**kwargs, "skip_missing_tools": skip_missing})

    monkeypatch.setattr(flash_cmd, "_run", wrapped)


@pytest.mark.parametrize("skip_missing", [False, True])
def test_flash_refuses_a_jdk_named_by_the_operator(tmp_path, monkeypatch, jdk_jlink, skip_missing):
    jlink_double.put(monkeypatch, lambda *a, **k: pytest.fail("started"))
    _run_flash(monkeypatch, skip_missing)
    rc, data, _issues, _lines, _sdk = _flow_d_run(
        tmp_path, monkeypatch, probe_kwargs={"jlink_path": jdk_jlink}
    )
    entry = data["entries"][0]
    assert rc == 1 and entry["status"] == "failed" and entry["jlink"]["binary"] is None
    assert "--jlink names" in entry["message"] and "Java JDK" in entry["message"]


def test_the_other_jlink_commands_word_the_refusal_the_same_way(host, jdk_jlink):
    assert "Java JDK" in flash_cmd._no_jlink_message(jdk_jlink)
    assert flash_cmd._no_jlink_message(None) == flash_cmd._NO_TRUSTED_JLINK


def test_a_version_known_to_crash_is_a_warning_with_the_reason_and_the_next_step():
    check = doctor_cmd.jlink_check(found="/usr/bin/JLinkExe", version=(9, 74))
    assert check.status == "warn"
    assert check.detail == (
        "J-Link V9.74 (/usr/bin/JLinkExe) crashes now and then when it opens the probe.")
    assert "newer than V9.74" in check.fix
    # Says when a newer J-Link is installed but not used.
    noted = doctor_cmd.jlink_check(found="/usr/bin/JLinkExe", version=(9, 74), note="Passed over X.")
    assert noted.detail == f"{check.detail} Passed over X."


@pytest.mark.parametrize("version", [(9, 50), (9, 75), (10, 16), (12, 0)])
def test_good_and_unknown_newer_versions_pass(version):
    assert doctor_cmd.jlink_check(found="/usr/bin/JLinkExe", version=version).status == "pass"
