# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1694: `tan doctor` and `tan flash` agree on which J-Link Commander is used, and
a JDK's `jlink` is refused by name. Fake files only; no J-Link program is started."""
from __future__ import annotations

import os

import pytest

from tan.commands import doctor_cmd, doctor_jlink, flash_cmd
from tan.core import jlink_binary
from tests.commands.test_flash_command import _flow_d_run

BANNER = (
    "SEGGER J-Link Commander V9.50 (Compiled Jun 10 2026 12:27:02)\n"
    "DLL version V9.50, compiled Jun 10 2026 12:20:00\n\n"
)


@pytest.fixture
def no_jlink(tmp_path, monkeypatch):
    """No J-Link on PATH or in TAN_JLINK; `tests/conftest.py` hides the install folders."""
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.delenv("TAN_JLINK", raising=False)


@pytest.fixture
def jdk_jlink(tmp_path):
    home = tmp_path / "jdk"
    (home / "bin").mkdir(parents=True)
    (home / "release").write_text('JAVA_VERSION="21.0.5"\n', encoding="utf-8")
    exe = home / "bin" / "jlink.exe"
    exe.write_text("", encoding="utf-8")
    exe.chmod(0o755)
    return str(exe)


def _jlink_check(checks):
    return next(c for c in checks if c.name == "jlink")


def test_doctor_finds_the_commander_in_an_install_folder(tmp_path, monkeypatch, no_jlink):
    folder = tmp_path / "SEGGER" / "JLink_V1016"
    folder.mkdir(parents=True)
    names = ("JLinkExe", "JLink.exe")
    exe = folder / names[os.name == "nt"]  # the name SEGGER ships on this host
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(jlink_binary, "_install_roots", lambda env, platform: [str(folder)])
    started = []
    monkeypatch.setattr(
        doctor_cmd, "jlink_banner",
        lambda path: started.append(path) or BANNER.replace("V9.50", "V10.16"),
    )
    check = _jlink_check(doctor_cmd._collect(None, workspace_root=str(tmp_path)))
    assert check.status == "pass" and "V10.16" in check.detail and str(exe) in check.detail
    assert started == [str(exe)] == [jlink_binary.resolve_jlink(None).path]


def test_doctor_says_why_tan_jlink_is_unusable_and_starts_nothing(
    tmp_path, monkeypatch, no_jlink, jdk_jlink
):
    monkeypatch.setattr(doctor_cmd, "jlink_banner", lambda *_a: pytest.fail("started"))
    monkeypatch.setattr(doctor_cmd, "on_path", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("TAN_JLINK", jdk_jlink)
    check = _jlink_check(doctor_cmd._collect(None, workspace_root=str(tmp_path)))
    assert check.status == "warn" and "Java JDK" in check.detail and "TAN_JLINK" in check.fix
    missing = str(tmp_path / "nope")
    monkeypatch.setenv("TAN_JLINK", missing)
    assert doctor_jlink.find_commander(str(tmp_path)) == (
        None, f"TAN_JLINK names {missing}, which is no file."
    )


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
def test_the_version_is_read_with_and_without_an_exec_result(tail):
    assert doctor_jlink.banner_version(BANNER + tail) == (9, 50)
    assert doctor_jlink.banner_version(tail) is None


def test_the_version_is_not_taken_from_another_number():
    noise = "wrapper 1.2 on 10.0\nResult: 0.00\nFirmware: J-Link V11 compiled Apr 1 2025 10:02:30\n"
    assert doctor_jlink.banner_version(noise + BANNER) == (9, 50)
    assert doctor_jlink.banner_version(noise) is None and doctor_jlink.banner_version(None) is None


@pytest.mark.parametrize("skip_missing", [False, True])
def test_flash_refuses_a_jdk_named_by_the_operator(tmp_path, monkeypatch, jdk_jlink, skip_missing):
    monkeypatch.setattr(flash_cmd, "_spawn_jlink", lambda *a, **k: pytest.fail("started"))
    run = flash_cmd._run
    monkeypatch.setattr(
        flash_cmd, "_run", lambda **kw: run(**{**kw, "skip_missing_tools": skip_missing})
    )
    rc, data, _issues, _lines, _sdk = _flow_d_run(
        tmp_path, monkeypatch,
        flash_args=(
            '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000", '
            'atoc: atoc.bin, atoc_address: "0x8057F5B0", confirm: true, atoc_unqueryable: true}'
        ),
        probe_kwargs={"jlink_path": jdk_jlink},
    )
    entry = data["entries"][0]
    assert rc == 1 and entry["status"] == "failed" and entry["jlink"]["binary"] is None
    assert "--jlink names" in entry["message"] and "Java JDK" in entry["message"]


def test_the_other_jlink_commands_word_the_refusal_the_same_way(monkeypatch, jdk_jlink):
    monkeypatch.delenv("TAN_JLINK", raising=False)
    assert "Java JDK" in flash_cmd._no_jlink_message(jdk_jlink)
    assert flash_cmd._no_jlink_message(None) == flash_cmd._NO_TRUSTED_JLINK
