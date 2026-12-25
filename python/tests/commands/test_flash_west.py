# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a `west flash` that starts J-Link by itself. First the rule, then the real command with a
stand-in for `west` that writes until the test lets it end (`fake_jlink.py`)."""
from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_west, jlink_lease
from tan.core import jlink_lease_messages as lease_messages
from tan.core import west_jlink_messages as words
from tests.commands.detached_jlink import PROGRAMS, PYTHON, posix, until
from tests.commands.test_flash_atoc_guard import _codes, _flash, _project
from tests.commands.test_flash_detached import Flash, _codes as _envelope_codes, _ends

UNCHECKED = "flash.west-jlink-unchecked"
ENSEMBLE, OTHER = "alif:ensemble:e8", "nordic:nrf52:nrf52840"
MANIFEST = f"""schema_version: 1
hw_info: {{sku: S, silicon: "{OTHER}"}}
slices:
- {{core_id: app, os: zephyr, output_artefact: app/zephyr/zephyr.bin, status: ok,
   flash_method: zephyr_west_flash, flash_args: {{}}}}
helper_mcus: []
boot_order: []
"""


def _on(tmp_path, silicon: str | None) -> None:
    path = tmp_path / "build" / "system-manifest.yaml"
    more = f', silicon: "{silicon}"' if silicon else ""
    path.write_text(path.read_text(encoding="utf-8").replace("{sku: S}", f"{{sku: S{more}}}"),
                    encoding="utf-8", newline="\n")


# ── which runner on which board ─────────────────────────────────────────────


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("named", [False, True], ids=["runners.yaml", "flash_args"])
def test_the_jlink_runner_on_an_alif_ensemble_chip_is_refused(tmp_path, monkeypatch, dry_run, named):
    if named:
        _project(tmp_path, flash_runner="alif_flash", flash_args="{runner: jlink}")
    else:
        _project(tmp_path, flash_runner="jlink")
    _on(tmp_path, ENSEMBLE)
    spawned = []
    code, data, issues, text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned, dry_run=dry_run)
    assert code == 1 and spawned == []
    assert _codes(issues) == ["flash.entry-failed"], issues
    assert words.REFUSED in issues[0].message and any(words.REFUSED in line for line in text)
    (entry,) = data["entries"]
    assert entry["status"] == "failed" and entry["west"] == {"runner": "jlink", "refused": True}


@pytest.mark.parametrize("silicon", [OTHER, "renesas:rzv2n:n44", None])
def test_the_jlink_runner_on_any_other_board_goes_on(tmp_path, monkeypatch, silicon):
    _project(tmp_path, flash_runner="jlink")
    _on(tmp_path, silicon)
    spawned = []
    code, data, issues, text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1
    assert [(i.code, i.severity) for i in issues] == [(UNCHECKED, "info")]
    assert words.UNCHECKED in issues[0].message and issues[0].message in text
    assert data["entries"][0]["west"]["runner"] == "jlink"


@pytest.mark.parametrize("silicon", [ENSEMBLE, OTHER])
@pytest.mark.parametrize("runner", ["alif_flash", "rzv2n_mtd_flash", "openocd"])
def test_every_other_runner_is_as_before(tmp_path, monkeypatch, runner, silicon):
    _project(tmp_path, flash_runner=runner)
    _on(tmp_path, silicon)
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: pytest.fail("not as before"))
    monkeypatch.setattr(flash_west.jlink_lease, "Lease", lambda *_a: pytest.fail("not as before"))
    spawned = []
    code, data, issues, _text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1 and UNCHECKED not in _codes(issues)
    assert "west" not in data["entries"][0]


@pytest.mark.parametrize("silicon", [ENSEMBLE, OTHER])
def test_a_runner_that_tan_cannot_read_gives_one_warning(tmp_path, monkeypatch, silicon):
    _project(tmp_path, flash_runner=None)
    _on(tmp_path, silicon)
    spawned = []
    code, data, issues, _text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1
    assert [(i.code, i.severity) for i in issues] == [(UNCHECKED, "warning")]
    assert "runners.yaml" in issues[0].message
    assert data["entries"][0]["west"]["runner"] is None


@pytest.mark.parametrize("runners, wanted", [
    (("openocd", "openocd"), "openocd"), (("openocd", "pyocd"), "openocd/pyocd"),
    (("openocd", "jlink"), "jlink"), ((None, "jlink"), "jlink"), (("openocd", None), None)])
def test_a_build_with_several_images(tmp_path, runners, wanted):
    images = [f"image{n}" for n in range(len(runners))]
    rows = "".join(f"  - name: {i}\n    build_dir: {(tmp_path / i).as_posix()}\n" for i in images)
    (tmp_path / "domains.yaml").write_text(
        f"default: image0\nbuild_dir: {tmp_path.as_posix()}\ndomains:\n{rows}", encoding="utf-8")
    for image, runner in zip(images, runners):
        (tmp_path / image / "zephyr").mkdir(parents=True)
        if runner:
            (tmp_path / image / "zephyr" / "runners.yaml").write_text(
                f"flash-runner: {runner}\n", encoding="utf-8")
    found, reason = flash_west._runner({}, str(tmp_path), "")
    assert found == wanted and bool(reason) is (wanted is None)


# ── the real command ────────────────────────────────────────────────────────


class West(Flash):
    """`tan flash` with a `west` whose J-Link stops half way until the test lets it go on."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        self.what = "west"
        zephyr = folder / "build" / "app" / "zephyr"
        zephyr.mkdir(parents=True)
        (zephyr / "zephyr.bin").write_bytes(b"\x00")
        (folder / "build" / "system-manifest.yaml").write_text(MANIFEST, encoding="utf-8")
        self.runner("jlink")
        self.program(f'"{PYTHON}" "{PROGRAMS / "fake_jlink.py"}" "{folder}" uncounted\nexit $?')
        self.env["PATH"] = f"{folder / 'bin'}{os.pathsep}{os.environ['PATH']}"

    def runner(self, name: str) -> None:
        (self.folder / "build" / "app" / "zephyr" / "runners.yaml").write_text(
            f"flash-runner: {name}\n", encoding="utf-8")

    def program(self, lines: str) -> None:
        path = self.folder / "bin" / "west"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{lines}\n", encoding="utf-8")
        path.chmod(0o755)

    @property
    def sessions(self) -> list[Path]:
        return list(self.state.glob("tan/jlink-reads/*"))

    def notes(self) -> list[dict]:
        return [json.loads(p.read_text(encoding="ascii")) for p in self.state.glob("tan/jlink-notes/*.json")]

    def half(self):
        until(lambda: (self.folder / "half").exists() and list(
            self.state.glob("tan/jlink-reads/*/process.json")), f"half of the write; {self.said()}")
        return self

    def done(self) -> None:
        """All of it was written, by one start, and nobody sent a signal."""
        until((self.folder / "done").exists, "the end of the J-Link of west")
        assert self.lines("signals") == [] and len(self.lines("starts")) == 1
        assert len((self.folder / "flash.bin").read_bytes()) == 64 * 1024
        assert self.lines("sessions") == []  # tan started no J-Link itself


@pytest.fixture
def west(tmp_path):
    run = West(tmp_path)
    (tmp_path / "usb").touch()
    yield run
    run.go()
    if run.tan is not None and run.tan.poll() is None:
        run.tan.kill()
        run.tan.wait(40)


@posix
def test_west_holds_the_probe_and_leaves_nothing(west):
    west.start("json").half()
    code, envelope = west.again()
    assert code == 1 and _envelope_codes(envelope)[-1] == "flash.probe-busy", envelope
    west.go()
    _ends(west, 0)
    west.done()
    (entry,) = json.loads(west.said().splitlines()[-1])["data"]["entries"]
    assert entry["west"]["session"]["end"] == "ended"
    assert west.sessions == [] and west.notes() == []


@posix
def test_the_output_of_west_is_shown_while_it_runs(west):
    west.start().half()
    west.hears("Programming flash")
    west.go()
    _ends(west, 0)
    west.done()


@posix
def test_a_west_that_works_for_long_says_nothing_about_the_board(west):
    """Its first output can be a build, so no word about a J-Link that does not reach the board."""
    west.program(f'"{PYTHON}" "{PROGRAMS / "fake_jlink.py"}" "{west.folder}" quiet\nexit $?')
    west.env["TAN_TEST_NOTE_S"] = "0"
    west.start().half()
    west.hears("`west flash` is still at work after 0s. tan keeps waiting.")
    west.go()
    _ends(west, 0)
    assert "has not reached the board" not in west.said()


@posix
def test_west_has_no_time_limit(west):
    west.env["TAN_TEST_LIMIT_S"] = "0.2"
    west.start().half()
    with pytest.raises(Exception, match="timed out"):
        west.tan.wait(1.5)
    west.go()
    _ends(west, 0)
    west.done()


@posix
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_first_signal_waits_for_west(west, number):
    west.start().half()
    west.tan.send_signal(number)
    west.hears("`west flash` goes on" if number == signal.SIGINT else "tan was told to end")
    west.go()
    _ends(west, 0 if number == signal.SIGINT else 128 + number)  # as a write of Flow D
    west.done()
    assert west.sessions == [] and west.notes() == []


@posix
@pytest.mark.parametrize("how", ["ctrl-c", "kill"])
def test_a_west_without_its_tan_stops_the_next_command(west, how, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(west.state))
    west.start().half()
    if how == "kill":
        west.tan.kill()
    else:
        west.tan.send_signal(signal.SIGINT)
        west.hears("goes on")
        west.tan.send_signal(signal.SIGINT)
    west.tan.wait(40)
    code, envelope = west.again()
    assert code == 1 and _envelope_codes(envelope)[-1] == "flash.jlink-still-running", envelope
    assert "It may be writing, so do not end it" in json.dumps(envelope)
    assert jlink_lease.write_runs() == lease_messages.EARLIER_RUNS  # `tan doctor` stays away too
    west.go()
    west.done()
    until(lambda: jlink_lease.write_runs() is None, "the end of the J-Link of west")
    until(lambda: west.again("last")[0] == 0, "a flash after the end of the first one")
    assert len(west.lines("starts")) == 2 and west.sessions == [] and west.notes() == []


@posix
def test_a_failed_west_is_an_ended_one(west):
    west.program("echo 'FATAL ERROR: no such device' >&2\nexit 1")
    west.start("json")
    _ends(west, 1)
    envelope = json.loads(west.said().splitlines()[-1])
    assert _envelope_codes(envelope)[0] == "flash.entry-failed"
    assert "no such device" in envelope["issues"][0]["message"]
    assert west.sessions == [] and [n["ended"] for n in west.notes()] == [True]


@posix
def test_the_jlink_of_a_west_that_died(west):
    """Its J-Link still writes, so nobody may stop it, and no message may say that the write is over."""
    west.program(f'"{PYTHON}" "{PROGRAMS / "fake_jlink.py"}" "{west.folder}" uncounted &\nkill -9 $$')
    west.start().half()
    code, envelope = west.again()
    assert code == 1 and _envelope_codes(envelope)[-1] == "flash.probe-busy", envelope
    west.tan.kill()
    west.tan.wait(40)
    _code, envelope = west.again()
    assert _envelope_codes(envelope)[-1] == "flash.jlink-still-running", envelope
    assert "It may be writing, so do not end it" in envelope["issues"][-1]["message"]
    west.go()
    west.done()


@posix
def test_a_west_that_died_where_tan_cannot_see_its_jlink(west):
    """Nothing proves the end, so the next command waits for the answer of the user."""
    (west.folder / "blind").touch()
    west.program("kill -9 $$")
    west.start("json")
    _ends(west, 1)
    assert "may still be writing" in west.said()
    (note,) = west.notes()
    assert note["ended"] is False and note["reads"] is False
    code, envelope = west.again()
    assert code == 1 and _envelope_codes(envelope)[-1] == "flash.jlink-still-running"
    said = envelope["issues"][-1]["message"]
    assert "It may still be writing" in said and "It only reads" not in said
    wanted = said.partition("--jlink-ended ")[2].split()[0].strip("`.,")
    west.what, west.env["TAN_TEST_ARGS"] = "probe", f"--jlink-ended {wanted}"
    _code, envelope = west.again()
    assert envelope["data"]["jlinkEnded"]["cleared"], envelope
    assert west.sessions == [] and all(n["ended"] for n in west.notes())


@posix
def test_an_unknown_runner_is_not_stopped_either(west):
    west.runner("")
    west.start().half()
    west.tan.send_signal(signal.SIGINT)
    west.hears("goes on")
    west.go()
    west.tan.wait(40)
    west.done()


@posix
def test_west_works_without_a_state_folder(west):
    west.state.write_text("a file", encoding="utf-8")
    temp = west.folder / "temp"
    temp.mkdir()
    west.env["TMPDIR"] = str(temp)
    west.go()
    west.start()
    _ends(west, 0)
    west.done()
    assert list(temp.glob("tan-*")) == []


@posix
def test_a_west_that_is_not_there(west):
    (west.folder / "bin" / "west").unlink()
    west.env["PATH"] = str(west.folder / "bin")
    west.start("json")
    west.tan.wait(40)
    assert west.tan.returncode != 0 and west.sessions == [] and west.notes() == []


def test_the_start_of_the_other_methods_stays_the_same(monkeypatch):
    """No J-Link and no unknown runner: `_execute`, with its time limit."""
    seen = []
    monkeypatch.setattr(flash_cmd, "_execute", lambda *a, **kw: seen.append((a, kw)))

    class Context:
        capture, venv_bin, workspace = True, "bin", "ws"

    flash_west.run("plan", Context, "id", {})
    assert seen == [(("plan", True, "bin", "ws"), {})]
