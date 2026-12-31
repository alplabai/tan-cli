# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a `west flash` that starts J-Link by itself. First the rule, then the real command with a
stand-in for `west` that writes until the test lets it end (`fake_jlink.py`)."""
from __future__ import annotations

import contextlib
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_raw, flash_west, jlink_lease, jlink_notes, other_core_notes
from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.core import jlink_lease_messages as lease_messages
from tan.core import west_jlink_messages as words
from tests.commands.detached_jlink import PROGRAMS, PYTHON, posix, sees_all, until
from tests.commands.test_flash_atoc_guard import _codes, _flash, _project
from tests.commands.test_flash_detached import Flash, _codes as _envelope_codes, _ends

UNCHECKED = "flash.west-jlink-unchecked"
ENSEMBLE, OTHER, DEVICE = "alif:ensemble:e8", "nordic:nrf52:nrf52840", "AE822FA0E5597LS0_M55_HE"
HELPER = f'"{PYTHON}" -c "import time; time.sleep(60)"'  # with the marker of tan in its environment
MANIFEST = f"""schema_version: 1
hw_info: {{sku: S, silicon: "{OTHER}"}}
slices:
- {{core_id: app, os: zephyr, output_artefact: app/zephyr/zephyr.bin, status: ok,
   flash_method: zephyr_west_flash, flash_args: {{}}}}
helper_mcus: []
boot_order: []
"""


@pytest.fixture
def on(tmp_path, monkeypatch):
    """A board with this chip. `device`: the J-Link flash device that the SDK metadata names for it."""
    def made(silicon: str | None, device: str | None = None) -> None:
        path = tmp_path / "build" / "system-manifest.yaml"
        more = f', silicon: "{silicon}"' if silicon else ""
        path.write_text(path.read_text(encoding="utf-8").replace("{sku: S}", f"{{sku: S{more}}}"),
                        encoding="utf-8", newline="\n")
        found = silicon and ("metadata", silicon, {"debug": {"jlink_flash_device": device}})
        monkeypatch.setattr(flash_raw, "_sku_variant", lambda _ctx: found)
    return made


# ── which runner on which board ─────────────────────────────────────────────


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("named", [False, True], ids=["runners.yaml", "flash_args"])
def test_the_jlink_runner_is_refused_where_tan_has_its_own_way(tmp_path, monkeypatch, on, dry_run, named):
    if named:
        _project(tmp_path, flash_runner="alif_flash", flash_args="{runner: jlink}")
    else:
        _project(tmp_path, flash_runner="jlink")
    on(ENSEMBLE, DEVICE)
    spawned = []
    code, data, issues, text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned, dry_run=dry_run)
    assert code == 1 and spawned == []
    assert _codes(issues) == ["flash.entry-failed"], issues
    assert words.REFUSED in issues[0].message and any(words.REFUSED in line for line in text)
    assert "build again" in words.REFUSED and "SETOOLS" in words.REFUSED
    assert "Remove `runner: jlink` if you set it" in words.REFUSED
    (entry,) = data["entries"]
    assert entry["status"] == "failed" and entry["west"] == {"runner": "jlink", "refused": True}


def test_an_ensemble_chip_whose_data_tan_cannot_read_gives_a_warning(tmp_path, monkeypatch, on):
    _project(tmp_path, flash_runner="jlink")
    on(ENSEMBLE)
    monkeypatch.setattr(flash_raw, "_sku_variant", lambda _ctx: None)
    spawned = []
    code, data, issues, _text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1
    assert [(i.code, i.severity) for i in issues] == [(UNCHECKED, "warning")]
    assert "tan could not read the data of this chip" in issues[0].message
    west = data["entries"][0]["west"]
    assert west["refused"] is False and west["chipDataUnread"] is True


@pytest.mark.parametrize("silicon", [OTHER, "renesas:rzv2n:n44", "alif:ensemble:e4", ENSEMBLE, None])
def test_the_jlink_runner_on_any_other_board_goes_on(tmp_path, monkeypatch, on, silicon):
    """Also on an Ensemble chip without a J-Link flash device (E4), and on a board that the SDK does not
    know: tan has no way of its own there."""
    _project(tmp_path, flash_runner="jlink")
    on(silicon)
    spawned = []
    code, data, issues, text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1
    assert [(i.code, i.severity) for i in issues] == [(UNCHECKED, "info")]
    assert words.UNCHECKED in issues[0].message and issues[0].message in text
    assert data["entries"][0]["west"]["runner"] == "jlink"


@pytest.mark.parametrize("silicon, device", [(ENSEMBLE, DEVICE), (OTHER, None)])
@pytest.mark.parametrize("runner", ["alif_flash", "rzv2n_mtd_flash", "openocd"])
def test_every_other_runner_is_as_before(tmp_path, monkeypatch, on, runner, silicon, device):
    _project(tmp_path, flash_runner=runner)
    on(silicon, device)
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: pytest.fail("not as before"))
    monkeypatch.setattr(flash_west.jlink_lease, "Lease", lambda *_a: pytest.fail("not as before"))
    spawned = []
    code, data, issues, _text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1 and UNCHECKED not in _codes(issues)
    assert "west" not in data["entries"][0]


@pytest.mark.parametrize("silicon, device", [(ENSEMBLE, DEVICE), (OTHER, None)])
def test_a_runner_that_tan_cannot_read_gives_one_warning(tmp_path, monkeypatch, on, silicon, device):
    _project(tmp_path, flash_runner=None)
    on(silicon, device)
    spawned = []
    code, data, issues, _text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned)
    assert code == 0 and len(spawned) == 1
    assert [(i.code, i.severity) for i in issues] == [(UNCHECKED, "warning")]
    assert "runners.yaml" in issues[0].message
    assert "do not start another tan command with this probe until `west` has ended" in issues[0].message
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
def test_a_west_that_starts_does_not_advise_a_restart(west, monkeypatch):
    """The core that an earlier tan halted. The text is on the screen while the J-Link of `west` writes."""
    monkeypatch.setenv("XDG_STATE_HOME", str(west.state))
    other_core_notes.halted(("000999000001", "3-4.3"), "m55_hp")  # the probe of `flash_tan.py`
    west.start().half()
    said = west.said()
    west.go()
    _ends(west, 0)
    west.done()
    (line,) = [line for line in said.splitlines() if "An earlier tan halted the M55-HP" in line]
    assert line.endswith(") and did not let it go on, so it may still be halted."), line
    assert "tan reset" not in said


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
    said = json.dumps(envelope)
    assert "It may be writing, so do not end it while it works" in said
    assert "it hangs. Then you can only end it yourself" in said and "--probe-serial" not in said
    assert jlink_lease.write_runs() == lease_messages.EARLIER_RUNS  # `tan doctor` stays away too
    west.go()
    west.done()
    if not pt.SEES_ALL:
        # macOS: nobody saw how `west` ended, and tan cannot see its programs, so it asks the user and never
        # guesses. `test_a_west_that_died_where_tan_cannot_see_its_jlink` runs that command.
        until(lambda: "tan cannot see whether its J-Link still writes" in (jlink_lease.write_runs() or ""),
              "the question to the user")
        assert "--jlink-ended" in jlink_lease.write_runs()
        return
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
    assert "cannot ask here" not in west.said()  # tan sees one probe, so there is nothing to ask


@pytest.fixture
def helper(west):
    """A server that a rebuild leaves, as sccache does: its own session, no output, tan's marker."""
    pid = west.folder / "helper"
    west.helper = f'setsid {HELPER} >/dev/null 2>&1 </dev/null &\necho $! > "{pid}"\n'
    yield west
    if pid.exists():
        with contextlib.suppress(OSError):
            os.kill(int(pid.read_text()), signal.SIGKILL)


@sees_all
def test_a_helper_of_a_failed_west_stops_nobody(helper):
    helper.program(f"{helper.helper}sleep 0.3\nexit 1")
    helper.start("json")
    _ends(helper, 1)
    os.kill(int((helper.folder / "helper").read_text()), 0)  # it still runs
    helper.program("exit 0")
    code, envelope = helper.again()
    assert code == 0, envelope


@sees_all
def test_a_helper_that_opens_its_session_after_the_first_look_stops_nobody(helper):
    """tan has already counted it as a program that `west` waits for."""
    (helper.folder / "note-looks").touch()
    late = f'"{PYTHON}" "{PROGRAMS / "late_helper.py"}" "{helper.folder}"'
    helper.program(
        f'{late} >/dev/null 2>&1 </dev/null &\necho $! > "{helper.folder / "helper"}"\nexit 1')
    helper.start("json")
    until((helper.folder / "own-session").exists, "the own session of the helper")
    _ends(helper, 1)
    os.kill(int((helper.folder / "helper").read_text()), 0)  # it still runs
    assert [n["ended"] for n in helper.notes()] == [True]


@sees_all
@pytest.mark.parametrize("number", [15, 9])  # SIGTERM, SIGKILL: Windows has no name for the second
def test_a_wrapper_in_its_own_session_counts_after_the_end_of_a_killed_west(west, number):
    """The user has a wrapper around J-Link. It looks like a helper, but `west` did not wait for its end."""
    (west.folder / "note-looks").touch()
    west.program(
        f'"{PYTHON}" "{PROGRAMS / "late_helper.py"}" "{west.folder}" "{PYTHON}" '
        f'"{PROGRAMS / "fake_jlink.py"}" "{west.folder}" uncounted >/dev/null 2>&1 </dev/null\nexit $?')
    west.start("json").half()
    (session,) = west.sessions
    os.kill(json.loads((session / "process.json").read_text(encoding="utf-8"))["pid"], number)
    _still_counts(west, session)


@sees_all
@pytest.mark.parametrize("code", [241, 247])
def test_a_jlink_counts_after_the_end_of_its_killed_wrapper(west, code):
    """The real `west` ends with 256 - N when signal N ended the program that it started. That program has
    started another one, which goes on in its own session."""
    pid = west.folder / "wrapper"
    late = (f'"{PYTHON}" "{PROGRAMS / "late_helper.py"}" "{west.folder}" "{PYTHON}" '
            f'"{PROGRAMS / "fake_jlink.py"}" "{west.folder}" uncounted')
    (west.folder / "wrap").write_text(f"{late}\nexit $?\n", encoding="utf-8")
    (west.folder / "note-looks").touch()
    west.program(f'sh "{west.folder / "wrap"}" >/dev/null 2>&1 </dev/null &\necho $! > "{pid}"\n'
                 f"wait $!\nexit {code}")
    west.start("json").half()
    (session,) = west.sessions
    os.kill(int(pid.read_text()), 256 - code)
    _still_counts(west, session)


def _still_counts(west, session):
    """`west` has ended, and its J-Link goes on in a session of its own."""
    assert (west.folder / "own-session").exists()
    # tan writes this file after its first look at what `west` left. It is gone when tan does not wait.
    until(lambda: (session / "exited.json").exists() or west.tan.poll() is not None, "the end of west")
    code, envelope = west.again()
    assert code == 1 and _envelope_codes(envelope)[-1] == "flash.probe-busy", envelope
    assert west.tan.poll() is None and len(west.lines("starts")) == 1
    west.go()
    west.done()
    _ends(west, 1)


@sees_all
def test_a_helper_of_a_west_without_its_tan_stops_nobody(helper):
    write = f'"{PYTHON}" "{PROGRAMS / "fake_jlink.py"}" "{helper.folder}" uncounted'
    helper.program(f"{helper.helper}{write}\nexit $?")
    helper.start().half()
    helper.tan.kill()
    helper.tan.wait(40)
    code, envelope = helper.again()
    assert code == 1 and _envelope_codes(envelope)[-1] == "flash.jlink-still-running", envelope
    helper.go()
    helper.done()
    helper.program("exit 0")
    until(lambda: helper.again("last")[0] == 0, "a flash after the end of the first one")
    os.kill(int((helper.folder / "helper").read_text()), 0)


@posix
def test_a_silent_west_can_hang(west):
    west.env["TAN_TEST_SILENT_S"] = "0.2"
    west.start().half()
    west.hears("it hangs. Then you can only end it yourself")
    west.go()
    _ends(west, 0)
    west.done()


@posix
def test_a_failed_west_that_could_not_ask_for_the_probe(west):
    (west.folder / "unlisted").touch()  # as on Windows and macOS
    west.program("echo 'FATAL ERROR: no such device' >&2\nexit 1")
    west.start("json")
    _ends(west, 1)
    said = json.loads(west.said().splitlines()[-1])["issues"][0]["message"]
    assert "no such device" in said and "If more than one J-Link probe is connected" in said
    assert "--dev-id <serial number>" in said


@sees_all
@pytest.mark.parametrize("west, second, session, name, counts", [
    (True, [7], 7, "PID 7 (sccache)", False),  # a helper, when `west` ended with an error
    (True, [7], 5, "PID 7 (sccache)", True),  # `west` waits for it
    (True, [7], 7, "PID 7 (JLinkExe)", True),
    (True, [7], 7, "PID 7", True),  # the name cannot be read
    (True, [7], PermissionError, "PID 7 (sccache)", True),
    (True, [], 7, "PID 7 (sccache)", True),  # it dies: the marker goes first
    (True, None, 7, "PID 7 (sccache)", True),  # tan cannot look
    (False, [7], 7, "PID 7 (sccache)", True)])  # tan started J-Link itself
def test_a_remembered_program_counts_unless_it_is_a_helper(
        tmp_path, monkeypatch, west, second, session, name, counts):
    """`second`: the programs with the marker at the second look. At the end the program has ended."""
    (tmp_path / "started").write_text(json.dumps({"west": west}), encoding="ascii")
    (tmp_path / "process.json").write_text('{"pid": 5}', encoding="ascii")
    marked, sessions, starts = [7], 5, "100"

    def getsid(_pid):
        if sessions is PermissionError:
            raise PermissionError
        return sessions

    monkeypatch.setattr(jd.pt, "marked_pids", lambda _run: marked)
    monkeypatch.setattr(jd.pt, "start_time", lambda _pid: starts)
    monkeypatch.setattr(jd.pt, "named", lambda _pids: [name])
    monkeypatch.setattr(jd.os, "getsid", getsid)
    looks = jd._Looks(tmp_path, "run")
    assert looks.marked() == [7]
    marked, sessions = second, session
    for code in (None, -15, -9, 143, 137, 241, 247):  # `west` is not known to have ended by itself
        assert looks.judge(False, False, code) is jd.Runs.YES
    assert looks.marked() == [7]  # for a message: it forgets nothing
    assert (looks.judge(False, False, 1) is jd.Runs.YES) is counts
    assert looks.marked() == ([7] if counts else [])
    marked, starts = [], None
    assert looks.marked() == []


@posix
@pytest.mark.parametrize("code, runs", [
    (0, jd.Runs.NO), (1, jd.Runs.NO), (143, jd.Runs.UNKNOWN), (241, jd.Runs.UNKNOWN),
    (247, jd.Runs.UNKNOWN), (-15, jd.Runs.UNKNOWN)])
def test_after_a_signal_a_west_is_not_known_to_have_ended_on_macos(tmp_path, monkeypatch, code, runs):
    """tan cannot see the programs there, so the code of `west` decides."""
    (tmp_path / "started").write_text('{"west": true}', encoding="ascii")
    monkeypatch.setattr(jd.pt, "SEES_ALL", False)
    monkeypatch.setattr(jd.pt, "marked_pids", lambda _run: [])
    assert jd._Looks(tmp_path, "run").judge(False, False, code) is runs


@pytest.mark.parametrize("probes, output, asks", [
    (None, "", True), (1, "", False), (0, "", False),
    (None, "FATAL ERROR: re-build in /b failed", False)])
def test_the_probe_question_is_named_only_where_it_can_be_the_cause(monkeypatch, probes, output, asks):
    failed = flash_west.WestOutcome(success=False, stderr=f"{output}\nend", captured=True)
    lease = SimpleNamespace(take=lambda _names: None, close=lambda: None)
    monkeypatch.setattr(flash_west, "_guard", lambda *_a: (None, probes))
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: failed)
    monkeypatch.setattr(flash_west.jlink_lease, "Lease", lambda *_a: lease)
    monkeypatch.setattr(flash_west.jlink_notes, "probe_names", lambda _guard: None)
    plan = SimpleNamespace(argv=["west", "flash", "--build-dir", "b"])
    outcome = flash_west.run(plan, None, "id", {"west": {"runner": "jlink"}})
    assert ("cannot ask here" in outcome.stderr) is asks


@sees_all
@pytest.mark.parametrize("name, counts", [
    ("PID 7", True), ("PID 7 (JLinkExe)", True), ("PID 7 (sccache)", False)])
def test_a_program_without_a_readable_name_may_be_jlink(tmp_path, monkeypatch, name, counts):
    (tmp_path / "process.json").write_text('{"pid": 5}', encoding="ascii")
    monkeypatch.setattr(jd.os, "getsid", lambda _pid: 7)
    monkeypatch.setattr(jd.pt, "named", lambda _pids: [name])
    assert jd._Looks(tmp_path, "run")._works_for_west(7) is counts


def test_west_gets_no_advice_that_tan_flash_refuses():
    said = lease_messages.for_west(f"The probe is busy.{lease_messages.CAN_TELL}")
    assert "--probe-serial" not in said and "wait for that end" in said


@pytest.mark.parametrize("code, held, listed, runs", [
    (0, True, True, jd.Runs.NO), (1, False, False, jd.Runs.NO), (1, True, True, jd.Runs.YES),
    (1, False, True, jd.Runs.UNKNOWN), (1, True, False, jd.Runs.UNKNOWN), (1, None, False, jd.Runs.UNKNOWN),
    (1, False, None, jd.Runs.UNKNOWN), (3, False, True, jd.Runs.UNKNOWN)])
def test_on_windows_a_failed_west_can_be_a_killed_one(tmp_path, monkeypatch, code, held, listed, runs):
    """`taskkill` ends only `west`, with exit code 1. Its J-Link does not hold the output file."""
    (tmp_path / "started").write_text('{"west": true}', encoding="ascii")
    monkeypatch.setattr(jd, "_WINDOWS", True)
    monkeypatch.setattr(jd.jlink_running, "running", lambda: listed)
    looks = jd._Looks(tmp_path, "run")
    assert looks.judge(held, False, code) is runs
    assert looks.proves_the_end(code) is (code == 0)
    monkeypatch.setattr(jd, "_WINDOWS", False)
    monkeypatch.setattr(jd.pt, "SEES_ALL", False)  # macOS: the gap that `docs/setools.md` names
    assert looks.judge(held, False, code) is jd.Runs.NO


#: Three ways in which J-Link goes on after `west` has failed.
LEFT = {"same session": ("python", ""), "named as J-Link": ("JLinkExe", ""),
        "named as J-Link, own session": ("JLinkExe", "setsid ")}


@sees_all
@pytest.mark.parametrize("how", LEFT)
@pytest.mark.parametrize("code", [1, 247])
def test_a_west_that_fails_before_its_jlink_ends(west, how, code):
    """A `--commander` wrapper that is killed: `west` ends with an error, and J-Link writes on."""
    name, session = LEFT[how]
    link = west.folder / "programs" / name
    link.parent.mkdir()
    link.symlink_to(PYTHON)
    west.program(f'{session}"{link}" "{PROGRAMS / "fake_jlink.py"}" "{west.folder}" uncounted '
                 f'>/dev/null 2>&1 &\nwhile [ ! -e "{west.folder / "half"}" ]; do sleep 0.05; done\n'
                 f"exit {code}")
    west.start("json").half()
    west.hears("`west` has ended with an error, but PID ")
    assert "leave it alone if it can be J-Link" in west.said()
    again, envelope = west.again()
    assert again == 1 and _envelope_codes(envelope)[-1] == "flash.probe-busy", envelope
    west.go()
    _ends(west, 1)
    west.done()
    assert west.sessions == [] and [n["ended"] for n in west.notes()] == [True]


@sees_all
def test_a_failed_build_waits_for_no_helper(west):
    """The helper is in the session of `west` and has its output open."""
    pid = west.folder / "helper"
    west.program(f'{HELPER} &\necho $! > "{pid}"\necho "FATAL ERROR: re-build in /b failed" >&2\nexit 1')
    try:
        west.start("json")
        _ends(west, 1)
        os.kill(int(pid.read_text()), 0)  # it still runs
        assert "still runs" not in west.said() and [n["ended"] for n in west.notes()] == [True]
    finally:
        with contextlib.suppress(OSError):
            os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("ended, counts", [(True, False), (False, True)])
def test_only_the_note_of_an_open_west_asks_for_its_programs(monkeypatch, ended, counts):
    note = jlink_notes.Note(Path("n"), "run", "", "", ended, False, 0.0, 0.0, session="s", west=True)
    monkeypatch.setattr(jd, "session_runs", lambda _folder: jd.Runs.YES)
    monkeypatch.setattr(jd, "programs", lambda _folder: ["PID 7 (sccache)"])
    assert (jlink_notes._runs(note, None)[0] is jlink_notes.Runs.YES) is counts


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
    (west.folder / "another").touch()  # it can be the one of `west`, so the answer does not count yet
    code, envelope = west.again()
    assert code == 1 and _envelope_codes(envelope) == ["flash.jlink-still-running"], envelope
    assert envelope["data"]["jlinkEnded"]["cleared"] == [] and west.notes() == [note]
    (west.folder / "another").unlink()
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
