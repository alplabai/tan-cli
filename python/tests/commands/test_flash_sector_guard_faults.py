# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: what the sector guard does when J-Link, a wrapper, the board or an earlier run
does not behave. The harness is that of `test_flash_sector_guard.py`."""
from __future__ import annotations

import dataclasses
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_sector_guard, jlink_running
from tan.core import flash_backup as backup
from tan.core.jlink_probe import JLinkProbe
from tan.core.sector_pad import Region
from tests.commands import jlink_double
from tests.commands.fake_board import SECTOR, Board, parse
from tests.commands.flow_d_transcripts import DONE, STOPPED_AT_HALT, is_board_read, is_halt_check
from tests.commands.test_flash_sector_guard import (
    APP_AT, ATOC, ATOC_AT, ATOC_SECTOR, C_SERIAL, ON_C, JLink, Says, _codes, _flash, _issue,
    _jlink, _killed_run, _message, _records, _store,
)
from tests.commands.test_flash_write_guard import ARMED, _sessions, _two_slices

FF = b"\xff" * SECTOR


@pytest.fixture(autouse=True)
def temp(tmp_path, monkeypatch):
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def _asleep(_n, script, _board, text):
    return text.replace("01010001", "FFFFFFFF") if is_board_read(script) else None


def _kept(temp):
    return sorted(p.name for d in temp.glob("tan-sectors-*") for p in d.iterdir())


# ── the files of a J-Link that may still run ────────────────────────────────


def _lost(monkeypatch, **kw):
    return JLink(monkeypatch, stop_at=lambda l: l.startswith("loadbin") and "8057C000" in l, **kw)


def test_a_jlink_that_may_still_write_keeps_its_files(tmp_path, monkeypatch, temp):
    fake = _lost(monkeypatch, stop_status=255)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _records()[0].jlink_may_run
    files = [c[1] for c in parse(fake.scripts[1])]
    assert files and all(Path(f).is_file() for f in files)
    folder = str(Path(files[0]).parent)
    assert _jlink(out)["keptFolders"] == [folder]
    (said,) = [line for line in out[3] if "temporary files" in line]
    assert folder in said and "delete" in said and "no JLinkExe or JLink.exe runs" in said


@pytest.mark.parametrize("readback", [False, True])
def test_j_link_reads_and_writes_only_files_of_the_sector_folders(tmp_path, monkeypatch, readback):
    """So the folder with the signed package can go while J-Link still runs."""
    fake = JLink(monkeypatch, after=lambda _n, script, board, _text: (
        board.poke(ATOC_AT, b"\0") if "loadbin" in script else None))
    _flash(tmp_path, monkeypatch, probe_kwargs={"readback": readback})
    files = [Path(c[1]) for script in fake.scripts for c in parse(script)]
    assert len(files) > 6
    assert {f.parent.name.rpartition("-")[0] for f in files} <= {"tan-sectors", "tan-readback"}


def test_a_setools_folder_that_stays_is_a_warning():
    left = {"scratch": "/tmp/tan-setools-x", "scratchRemoved": False}
    entry = type("E", (), {"id": "m55_hp", "method": "alif_mram_jlink", "issue_code": None,
                          "extra": {"setools": left}})()
    (note,) = flash_sector_guard.notes(entry, [])
    assert (note.code, note.severity) == ("flash.setools-scratch-left", "warning")
    assert "/tmp/tan-setools-x" in note.message and "signing keys" in note.message
    left["scratchRemoved"] = True
    assert flash_sector_guard.notes(entry, []) == []


def test_the_files_stay_when_the_time_limit_ends_the_write(tmp_path, monkeypatch, temp):
    fake = JLink(monkeypatch)
    real = fake._spawn

    def spawn(argv, script, *a, **k):
        out = real(argv, script, *a, **k)
        if "loadbin" not in script:
            return out
        head = out.stdout.partition("J-Link>loadbin")[0]
        return dataclasses.replace(
            out, success=False, stdout="", stderr=head, returncode=-1, timed_out=True)

    jlink_double.put(monkeypatch, spawn)
    assert _flash(tmp_path, monkeypatch)[0] == 1
    assert "new-8057C000.bin" in _kept(temp)


def test_the_files_stay_when_tan_is_stopped(tmp_path, monkeypatch, temp):
    _killed_run(tmp_path, monkeypatch)
    assert "new-8057C000.bin" in _kept(temp)


@pytest.mark.parametrize("readback", [False, True])
@pytest.mark.parametrize("crash", [False, True])
def test_no_files_stay_when_jlink_has_ended(tmp_path, monkeypatch, temp, crash, readback):
    fake = _lost(monkeypatch) if crash else JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"readback": readback})
    assert out[0] == int(crash) and "write" in fake.kinds
    assert list(temp.iterdir()) == [] and "keptFolders" not in _jlink(out)


# ── is the new data really there? ───────────────────────────────────────────


@pytest.mark.parametrize("asleep", [True, False])
def test_a_failed_check_of_the_new_data_with_exit_0_is_no_good_write(tmp_path, monkeypatch, asleep):
    """V9.74 can go on after `ERROR: Verify failed.` and exit with 0."""
    def after(n, script, board, text):
        if "loadbin" in script:
            board.poke(ATOC_AT, b"\0\0")
            head, load, tail = text.partition("J-Link>loadbin")
            return head + load + "Verify failed @ address 0x8057F5B0.\nERROR: Verify failed.".join(
                tail.rsplit("Verify successful.", 1))
        return _asleep(n, script, board, text) if asleep else None

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and out[1]["entries"][0]["status"] == "failed"
    assert _jlink(out)["haltBeforeWrite"]["newDataChecks"] == {"passed": 1, "expected": 2}
    assert "incomplete program" in _message(out)
    assert [r.state for r in _records()] == ["open"]


@pytest.mark.parametrize("folder, page", [
    ("\u00c7a\u011fr\u0131", "cp1254"), ("M\u00fcller", "cp1252"), ("M\u00fcller", "utf-8"),
    ("a b", "utf-8")])
def test_any_name_of_the_user_folder_works(tmp_path, monkeypatch, folder, page):
    """J-Link prints the path in the code page of Windows; tan reads UTF-8."""
    (tmp_path / folder).mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / folder))
    JLink(monkeypatch, after=lambda _n, _s, _b, text: text.encode(page).decode("utf-8", "replace"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == [], out


# ── exit 0, but the output does not show the write ──────────────────────────


def _middle_lost(text):
    return text.partition("J-Link>loadbin")[0] + "J-Link>exit\n\nScript processing completed.\n"


def _first_check_failed_too(text):
    return _middle_lost(text).replace(
        "Verify successful.", "Verify failed @ address 0x80014000.\nERROR: Verify failed.", 1)


def _other_words(text):
    return text.replace("J-Link>loadbin", "J-Link>program").replace("'loadbin'", "'program'").replace(
        "Verify successful.", "Verification passed.")


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize("shown", [_middle_lost, _first_check_failed_too, _other_words])
def test_a_write_that_the_output_does_not_show_is_never_called_nothing(
        tmp_path, monkeypatch, shown, complete):
    def after(_n, script, board, text):
        if "loadbin" not in script:
            return None
        if not complete:
            board.sectors[ATOC_SECTOR] = bytearray(FF)
        return shown(text)

    fake = JLink(monkeypatch, after=after)
    old = fake.board.read(ATOC_SECTOR, SECTOR)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1  # and no second write
    assert fake.kinds == ["read", "write", "compare"] + ["halted compare"] * (not complete)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert "wrote nothing" not in _message(out)
    (record,) = _records()
    assert record.sectors[-1].old == old
    if complete:
        assert "it holds all the new data" in _message(out) and record.state == "done"
    else:
        assert "are 0xFF" in _message(out) and str(record.path) in _message(out)
        assert record.state == "open"


CONNECTED = "J-Link>connect\nCortex-M55 identified.\n"
STOP = "\nScript processing completed.\n"


@pytest.mark.parametrize("shown", [
    "J-Link>r\nReset failed.\n" + STOP,
    CONNECTED + STOP,
    CONNECTED + "J-Link>h\n****** Error: Failed to halt CPU\nJ-Link>mem32 0xE000EDF0, 0x1\n"
    "E000EDF0 = 01010001 \nJ-Link>exit\n" + STOP,
])
def test_a_write_with_a_failed_exit_status_is_never_called_nothing(tmp_path, monkeypatch, shown):
    """J-Link wrote, a sector is erased, and only a part of the output is left."""
    def after(_n, script, board, _text):
        if "loadbin" in script:
            board.sectors[ATOC_SECTOR] = bytearray(FF)
            return shown

    fake, real = JLink(monkeypatch, after=after), flash_cmd._execute
    old = fake.board.read(ATOC_SECTOR, SECTOR)

    def execute(plan, *args, **kw):
        outcome = real(plan, *args, **kw)
        if "loadbin" in (plan.jlink_script or ""):
            return dataclasses.replace(outcome, success=False, returncode=1)
        return outcome

    monkeypatch.setattr(flash_cmd, "_execute", execute)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "compare", "halted compare"]
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert "wrote nothing" not in _message(out) and "are 0xFF" in _message(out)
    (record,) = _records()
    assert record.state == "open" and record.sectors[-1].old == old


# ── the check of the old data fails ─────────────────────────────────────────


@pytest.mark.parametrize("beside", [False, True])
def test_data_that_changed_and_was_overwritten_is_called_so(tmp_path, monkeypatch, beside):
    """J-Link went on after the failed check, and wrote the copy that tan had read before.
    `beside`: other data beside the program is no longer that copy."""
    def before(_n, script, board):
        if "loadbin" in script:
            board.poke(ATOC_SECTOR + 0x10, b"\x81")

    def after(_n, script, board, text):
        if "loadbin" not in script:
            return None
        for name, path, address, _size in parse(script):
            if name == "loadbin":
                board.poke(address, Path(path).read_bytes())
        if beside:
            board.poke(ATOC_SECTOR + 0x80, b"\x90")
        return text.removesuffix(STOP) + "\nJ-Link>exit\n" + STOP

    fake = JLink(monkeypatch, before=before, after=after)
    old = fake.board.read(ATOC_SECTOR, 0x40)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1
    assert fake.kinds == ["read", "write", "compare"] + ["halted compare"] * beside
    assert fake.board.read(ATOC_SECTOR, 0x40) == old
    older = "had changed after tan had read it, and the write put the older copy back"
    assert (older in _message(out)) == (not beside)
    assert ("flash.neighbour-changed" in _codes(out)) == beside


def test_a_hidden_first_write_stops_the_second_try(tmp_path, monkeypatch):
    """A wrapper started J-Link two times and shows only the second one: the first one had
    already erased the sector."""
    _two_slices(monkeypatch)
    base = 0x80300000  # the package of the first entry

    def before(n, _script, board):
        if n == 1:
            board.sectors[base] = bytearray(FF)

    fake = JLink(monkeypatch, before=before)
    old = fake.board.read(base, SECTOR)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "read"]  # no second write, no entry 2
    (record,) = _records()
    assert record.state == "open" and record.sectors[-1].old == old
    assert _codes(out)[0] == "flash.old-data-changed"
    assert str(record.path) in _message(out)
    assert "run the same command again: tan then asks whether to put the old data" in _message(out)
    assert "wrote nothing" not in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert out[1]["entries"][1]["status"] == "skipped"


def test_a_check_that_fails_for_another_reason_says_so(tmp_path, monkeypatch):
    def before(_n, script, board):
        if "loadbin" in script:
            board.poke(ATOC_SECTOR + 0x10, b"\x81")

    fake = JLink(monkeypatch, before=before, after=lambda _n, script, _b, text: (
        text.replace("Reading 16384 bytes data", "Loading").partition("Verify failed")[0]
        + "Could not read memory.\n\nScript processing completed.\n"
        if "loadbin" in script else None))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert _codes(out) == ["flash.entry-failed"]
    assert "Could not read memory." in _message(out) and "wrote nothing" in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"


# ── older records ───────────────────────────────────────────────────────────


def _on(usb_path):
    return {"enumerate_probes": lambda: [JLinkProbe(usb_path, C_SERIAL)]}


def _named(usb_path):
    """Without the option, tan does not take it: it can be another probe with this serial number
    (tan-cli#1745, `jlink_missing`)."""
    return {**_on(usb_path), "probe_usb_path": usb_path}


@pytest.mark.parametrize("runs", [True, False])
def test_the_same_probe_on_another_usb_port_is_not_another_probe(tmp_path, monkeypatch, runs):
    record = _killed_run(tmp_path, monkeypatch, probe_kwargs=_on("3-4.3"))
    assert (record.probe_serial, record.usb_path) == (C_SERIAL, "3-4.3")
    monkeypatch.setattr(jlink_running, "running", lambda _exe: runs)
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs=_named("3-4.5"))
    if runs:
        assert _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []
        assert _records() == [record]
        return
    assert out[0] == 0 and str(record.path) in _issue(out, "flash.backup-open").message
    assert _records()[0] == dataclasses.replace(
        record, jlink_may_run=False, session=None)
    # The mark is gone: a J-Link that flashes another board later does not stop this one.
    monkeypatch.setattr(jlink_running, "running", lambda _exe: True)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=_named("3-4.5"))[0] == 0


@pytest.mark.parametrize("port", ["3-4.3", ""])
def test_a_run_with_the_same_serial_number_that_is_alive_is_called_so(tmp_path, monkeypatch, port):
    """Two probes can have the same serial number, and both flashes can be healthy."""
    record = _killed_run(tmp_path, monkeypatch, probe_kwargs=_on("3-4.3"))
    if not port:  # that run did not know the USB path
        shutil.rmtree(record.path)
        record = backup.save_record(
            _store(), "m55_hp", [(Region("atoc", ATOC_AT, len(ATOC)), ATOC)],
            {ATOC_SECTOR: b"\x11" * SECTOR}, probe_serial=C_SERIAL)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: True)
    fake = JLink(monkeypatch)
    with backup.probe_lock(_store(), C_SERIAL, port or None) as held:
        assert held
        out = _flash(tmp_path, monkeypatch, probe_kwargs=_named("3-4.5"))
    assert _codes(out) == ["flash.probe-busy"] and fake.scripts == [] and _records() == [record]
    assert "Another tan command uses a J-Link probe with the same serial number, so tan " \
           "wrote nothing" in _message(out)
    assert "did not end properly" not in _message(out)


def _save(fill, stamp, *, probe=None, chip=None):
    """An older `open` record whose J-Link has ended, with the old data `fill`."""
    record = backup.save_record(
        _store(), "m55_hp", [(Region("atoc", ATOC_AT, len(ATOC)), ATOC)],
        {ATOC_SECTOR: fill * SECTOR}, probe_serial=probe, chip_id=chip,
        now=datetime(2026, 1, stamp, tzinfo=UTC))
    return backup.set_jlink_may_run(record, False)


def test_the_message_names_every_record_that_has_data(tmp_path, monkeypatch):
    erased, first, second = _save(b"\xff", 1), _save(b"\x11", 2), _save(b"\x22", 3)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    said = _issue(out, "flash.backup-open")
    assert out[0] == 0 and said.severity == "warning"
    assert (f"the newest first, is in {second.path} (2026-01-03 00:00:00 UTC), "
            f"{first.path} (2026-01-02 00:00:00 UTC)") in said.message
    assert "2 earlier flashes did not end properly or could not be checked, so" in said.message
    assert "already be erased" in said.message and str(erased.path) not in said.message
    assert "move these folders to another place: then this warning ends" in said.message
    left = _jlink(out)["openBackups"]
    assert [(r["path"], r["onlyErased"]) for r in left["records"]] == [
        (str(erased.path), True), (str(first.path), False), (str(second.path), False)]
    assert (left["count"], left["oldestWithData"]) == (3, str(first.path))


def test_records_without_any_data_are_no_warning(tmp_path, monkeypatch):
    _save(b"\xff", 1)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert _codes(out) == [] and _jlink(out)["openBackups"]["oldestWithData"] is None


def test_the_warning_ends_when_the_folder_is_moved_away(tmp_path, monkeypatch):
    record = _save(b"\x11", 1)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert _codes(out) == ["flash.backup-open"]
    assert "If you miss nothing, move that folder to another place" in _issue(
        out, "flash.backup-open").message
    record.path.rename(tmp_path / "moved")
    assert _codes(_flash(tmp_path, monkeypatch)) == []


NO_REPAIR = (
    "Run the same command again. If that fails too, tan cannot repair the board: do not switch it "
    "off, and contact Alp Lab support with {}.")


@pytest.mark.parametrize("good", [False, True])
@pytest.mark.parametrize("where", ["halt check", "write"])
def test_a_core_that_does_not_halt_after_an_open_flash(tmp_path, monkeypatch, where, good):
    """A `tan reset` could start the incomplete program of the earlier flash."""
    backup.set_write_good(_save(b"\x11", 1), good)
    newest = backup.set_write_good(_save(b"\x22", 2), good)
    _save(b"\xff", 3) if not good else None

    def after(_n, script, _board, _text):
        hit = is_halt_check(script) if where == "halt check" else "loadbin" in script
        return STOPPED_AT_HALT if hit else None

    JLink(monkeypatch, after=after, stop_at=lambda line: line == "h", stop_status=1)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1
    said = _message(out).removeprefix("alif_mram_jlink[m55_hp]: ")
    if good:
        assert said.startswith("The core did not halt") and "`tan reset`" in said
        return
    # Not "run the same command again" when tan has just tried three times.
    tries, advice = (" in 3 tries", NO_REPAIR.partition("too, ")[2]) if (
        where == "halt check") else ("", NO_REPAIR)
    assert said.startswith(
        "An earlier flash of this board may be incomplete; keep it switched on. The core did not "
        f"halt{tries}, so tan wrote nothing for this entry. " + advice.format(newest.path))


@pytest.mark.parametrize("text, what", [
    ("Cannot connect to target.\n", "The board did not answer"), ("", "J-Link reported no chip ID")])
def test_a_board_without_an_id_after_an_open_flash(tmp_path, monkeypatch, text, what):
    record = _save(b"\x11", 1)
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True, id_check=(
        flash_cmd._Outcome(success=False, stdout=text + DONE, returncode=1)))
    assert out[0] == 1 and [kind for kind, _s in seen] == ["id"]
    assert _message(out) == (
        "alif_mram_jlink[m55_hp]: An earlier flash of this board may be incomplete; keep it "
        f"switched on. {what}, so tan wrote nothing for this entry. Check that the debug cable is "
        "connected, and run the same command again. "
        + NO_REPAIR.partition(". ")[2].format(record.path))


@pytest.mark.parametrize("earlier", [True, False])
def test_a_probe_that_is_not_found_after_an_open_flash(tmp_path, monkeypatch, earlier):
    _save(b"\x11", 1) if earlier else None
    _seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True, id_check=(
        flash_cmd._Outcome(success=False, returncode=1, stdout=(
            "J-Link>connect\nNo emulators connected\n" + DONE))))
    keep = "An earlier flash of this board may be incomplete; keep it switched on. "
    assert out[0] == 1 and _message(out) == (
        f"alif_mram_jlink[m55_hp]: {keep if earlier else ''}No J-Link probe was found. Connect the probe "
        "over USB and run the command again. Nothing was written for this entry.")


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
@pytest.mark.parametrize("name", ["no-power", "probe-busy"])
def test_no_power_or_a_busy_probe_after_an_open_flash(tmp_path, monkeypatch, version, name):
    """Recorded. The board may hold an incomplete program, so nobody is told to switch it off."""
    record = _save(b"\x11", 1)
    text = (Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts" / version
            / f"{name}.txt").read_text(encoding="utf-8")
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True, id_check=(
        flash_cmd._Outcome(success=True, stdout=text, returncode=0)))
    assert out[0] == 1 and {kind for kind, _s in seen} == {"id"}
    keep = "An earlier flash of this board may be incomplete; keep it switched on. "
    assert _message(out) == "alif_mram_jlink[m55_hp]: " + keep + (
        "The board has no power (target voltage 0.0 V), so tan wrote nothing for this entry. Check that "
        "the board is switched on and that the debug cable is connected, and run the same command again. "
        + NO_REPAIR.partition(". ")[2].format(record.path) if name == "no-power" else
        "Another program seems to use the J-Link probe. Close it, for example OpenOCD or another "
        "debugger, and run the command again. Nothing was written for this entry.")


@pytest.mark.parametrize("chip", ["", "Found SW-DP with ID 0x4C013477\n"])
def test_no_target_voltage_does_not_hide_the_support_after_an_open_flash(tmp_path, monkeypatch, chip):
    record = _save(b"\x11", 1)
    _seen, out = _sessions(tmp_path, monkeypatch, halt=flash_cmd._Outcome(
        success=False, stdout=f"VTref=0.000V\n{chip}{STOPPED_AT_HALT}", returncode=1))
    assert out[0] == 1 and _message(out) == (
        "alif_mram_jlink[m55_hp]: An earlier flash of this board may be incomplete; keep it switched on. "
        "The core did not halt in 3 tries, so tan wrote nothing for this entry. "
        + NO_REPAIR.partition("too, ")[2].format(record.path))


TWIN = "000999000003"
TWINS = [JLinkProbe("1-2", TWIN), JLinkProbe("1-3", TWIN)]


@pytest.mark.parametrize("usb,options,said", [
    (TWINS, {}, "Several J-Link probes with the same serial are connected and tan cannot tell which one to "
                "use. Choose one with --probe-usb-path and a J-Link wrapper that shows only that probe. "
                "Found: 1-2 (serial 999000003), 1-3 (serial 999000003)."),
    (TWINS, {"probe_serial": TWIN}, f"Several J-Link probes have the serial {TWIN}. Choose one with "
                                    "--probe-usb-path and a J-Link wrapper that shows only that probe. "
                                    "Found: 1-2 (serial 999000003), 1-3 (serial 999000003)."),
    (None, {}, "Several J-Link probes have the same serial, and J-Link cannot tell them apart. Use a J-Link "
               f"wrapper that shows only the wanted probe. Found: {TWIN}, {TWIN}.")])
@pytest.mark.parametrize("probe", [None, TWIN])
def test_no_probe_is_unplugged_after_an_open_flash(tmp_path, monkeypatch, usb, options, said, probe):
    """The board with the incomplete program can be at one of "the others"."""
    record = _save(b"\x11", 1, probe=probe)
    fake = JLink(monkeypatch, emulators=(TWIN, TWIN))
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: usb, **options})
    assert out[0] == 1 and fake.scripts == []
    message = _message(out)
    assert message.startswith(f"{said} An earlier flash ") and message.endswith(
        f" did not end well ({record.path}), so the board may hold an incomplete program: keep it switched on.")


def test_a_record_of_another_chip_is_not_of_this_board(tmp_path, monkeypatch):
    other = backup.set_write_good(_save(b"\x11", 1, probe=C_SERIAL, chip="0x4C013477"), True)
    same = _save(b"\x22", 2, chip="0x0BE12477")
    fake = JLink(monkeypatch)
    fake.board.sectors[ATOC_SECTOR] = bytearray(FF)

    def preflight(*_a, **k):
        k["facts"]["dpidr"] = "0x0BE12477"

    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", preflight)
    out = _flash(tmp_path, monkeypatch, real_preflight=True, probe_kwargs=ON_C)
    assert _jlink(out)["dpidr"] == "0x0BE12477" and _records()[0] == other  # not judged
    assert [r["path"] for r in _jlink(out)["openBackups"]["records"]] == [str(same.path)]


@pytest.mark.parametrize("erased", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_the_next_read_judges_a_good_write_that_was_never_compared(
        tmp_path, monkeypatch, erased, named):
    """The program slept after the write. Later it changed its own data, or data became 0xFF."""
    on = {"probe_kwargs": ON_C} if named else {}
    fake = JLink(monkeypatch, after=_asleep)
    assert _codes(_flash(tmp_path, monkeypatch, **on)) == ["flash.readback-fresh-unconfirmed"]
    (record,) = _records()
    fake.board.poke(ATOC_SECTOR + 0x20, b"\xff" * 64 if erased else b"\x80\x81")
    fake.after = None
    out = _flash(tmp_path, monkeypatch, **on)
    first = _records()[0]
    # tan never stops for a good write, and never deletes the only copy.
    assert out[0] == 0 and (first.path, first.state) == (record.path, "kept")
    assert _codes(out) == ["flash.backup-closed"] * erased
    if erased:  # the board keeps its data, and tan warns one time
        said = _issue(out, "flash.backup-closed").message
        assert str(record.path) in said and "tan kept what is on the board" in said
        assert _codes(_flash(tmp_path, monkeypatch, **on)) == []


def _slept(tmp_path, monkeypatch, **kw):
    """A good flash that tan could not compare: `(its record, the fake)`."""
    fake = JLink(monkeypatch, after=_asleep)
    assert _codes(_flash(tmp_path, monkeypatch, **kw)) == ["flash.readback-fresh-unconfirmed"]
    fake.after = None
    return _records()[-1], fake


@pytest.mark.parametrize("before, now", [("1-2", "3-4.5"), ("1-2", None), (None, "3-4.5")])
def test_erased_data_is_a_warning_on_every_usb_port(tmp_path, monkeypatch, before, now):
    def on(port):
        return {"probe_kwargs": _on(port) if port else ON_C}

    record, fake = _slept(tmp_path, monkeypatch, **on(before))
    fake.board.poke(ATOC_SECTOR + 0x20, b"\xff" * 64)
    out = _flash(tmp_path, monkeypatch, **on(now))
    assert out[0] == 0 and str(record.path) in _issue(out, "flash.backup-closed").message


def test_the_record_of_a_board_survives_another_board_on_the_same_probe(tmp_path, monkeypatch):
    a, fake = _slept(tmp_path, monkeypatch, probe_kwargs=ON_C)
    other = Board()
    other.poke(ATOC_SECTOR, b"\x42" * SECTOR)
    fake.board = other
    out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert out[0] == 0 and _codes(out) == []
    # tan cannot see that it is another board, but it never deletes the only copy.
    assert _records()[0].path == a.path and _records()[0].state == "kept"
    assert _jlink(out)["closedBackups"][0]["path"] == str(a.path)


@pytest.mark.parametrize("size, state", [(SECTOR * 3 + 64, "kept"), (SECTOR, "open")])
def test_only_the_written_sectors_are_read_and_closed(tmp_path, monkeypatch, size, state):
    """The larger program has the place of the old edge sector; the smaller one does not touch it."""
    record, fake = _slept(tmp_path, monkeypatch, probe_kwargs=ON_C)
    at = APP_AT + SECTOR
    n = len(fake.scripts)
    out = _flash(tmp_path, monkeypatch, app=b"\xa6" * size, probe_kwargs=ON_C)
    assert out[0] == 0 and _codes(out) == [] and f"0x{at:08X} 0x4000" not in fake.scripts[n]
    first = _records()[0]
    assert (first.path, {s.address: s.state for s in first.sectors}[at]) == (record.path, state)


def _no_files(_n, script, _board, _text):
    """The read-back in the write session got no data."""
    if "loadbin" in script:
        for name, path, _address, _size in parse(script):
            if name == "savebin":
                Path(path).unlink()


def _other(_n, script, board):
    if is_board_read(script):
        board.poke(APP_AT, b"\0")


@pytest.mark.parametrize("fake, readback", [
    ({"stop_at": lambda line: line.startswith("RSetType"), "after": _asleep}, False),
    ({"stop_at": lambda line: "loadbin" in line and "8057C000" in line}, False),
    ({"stop_at": lambda line: "loadbin" in line and "8057C000" in line, "stop_status": 255}, False),
    ({"before": _other}, False), ({"before": _other}, True), ({"after": _no_files}, True),
])
def test_every_failure_after_a_write_names_the_folder_of_this_flash(
        tmp_path, monkeypatch, fake, readback):
    old = _save(b"\x11", 1)
    JLink(monkeypatch, **fake)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"readback": readback})
    (new,) = [r for r in _records() if r.path != old.path]
    assert out[0] == 1 and new.state == "open"
    assert str(new.path) in _message(out) and str(old.path) not in _message(out)
    unread = fake.get("after") is _no_files  # J-Link's own checks of the write were good
    assert _jlink(out)["verification"] == ("cache-verified" if unread else "not-verified")


def test_a_good_write_whose_compare_did_not_end_is_closed_by_the_next_run(tmp_path, monkeypatch):
    def no_end(_n, script, _board, text):
        return text.replace(STOP, "") if is_board_read(script) else None

    fake = JLink(monkeypatch, after=no_end)
    assert _flash(tmp_path, monkeypatch)[0] == 0
    assert [(r.write_good, r.jlink_may_run) for r in _records()] == [(True, True)]
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    fake.after = None
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == []
    assert [r.state for r in _records()] == ["done", "done"]


def test_a_failed_write_is_never_marked_as_good(tmp_path, monkeypatch):
    JLink(monkeypatch, stop_at=lambda line: line.startswith("RSetType"), after=_asleep)
    assert _flash(tmp_path, monkeypatch)[0] == 1
    JLink(monkeypatch, before=lambda _n, s, b: is_board_read(s) and b.poke(APP_AT, b"\0"))
    assert _flash(tmp_path, monkeypatch)[0] == 1
    assert [r.write_good for r in _records()] == [False, False]


def test_a_record_that_kept_its_temporary_name_counts(tmp_path, monkeypatch):
    record = _save(b"\x11", 1)
    record.path.rename(record.path.with_name(".tmp-0123456789abcdef"))
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert _codes(out) == ["flash.backup-open"]
    assert not list(_store().glob(".tmp-*")) and _records()[0].sectors == record.sectors


def test_the_way_out_when_the_programs_can_never_be_listed(tmp_path, monkeypatch):
    record = _killed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: None)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert _codes(out) == ["flash.jlink-still-running"]
    assert "tan cannot list the programs of this PC" in _message(out)
    assert "`--old-data keep:" in _message(out) and str(record.path) in _message(out)
    keep = {"old_data": Says("keep")}
    assert _flash(tmp_path, monkeypatch, probe_kwargs=keep)[0] == 0
    assert _codes(_flash(tmp_path, monkeypatch)) == []  # one time only


def test_the_mark_of_an_unnamed_run_that_is_alive_stays(tmp_path, monkeypatch):
    """The other tan has saved its record, but its J-Link does not run yet."""
    record = _killed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    fake = JLink(monkeypatch)
    with backup.probe_lock(_store(), None, None) as held:
        assert held
        out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert _codes(out) == ["flash.probe-busy"] and fake.scripts == [] and _records() == [record]
    assert "without a name for its J-Link probe" in _message(out)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 0
    assert _records()[0].jlink_may_run is False


# ── what the board holds after the write ────────────────────────────────────


@pytest.mark.parametrize("image_too", [False, True])
def test_changed_neighbours_after_a_failed_write_are_reported(tmp_path, monkeypatch, image_too):
    def after(_n, script, board, _text):
        if "loadbin" in script:
            board.poke(ATOC_SECTOR + 0x20, b"\x80\x81")
            if image_too:
                board.poke(ATOC_AT, b"\0")

    JLink(monkeypatch, after=after, stop_at=lambda l: l.startswith("RSetType"))
    out = _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert out[0] == 1 and record.state == "open" and not record.jlink_may_run
    said = _issue(out, "flash.neighbour-changed")
    assert "2 bytes beside the new program" in said.message and "0x8057C020" in said.message
    assert str(record.path) in said.message and "is complete" not in said.message
    # The error says what to do; the warning must not say something else.
    assert ("run the same command again" in _message(out)) == image_too
    assert "support" not in said.message and "before you flash" not in said.message


def test_a_program_that_formats_its_storage_is_named_as_a_cause(tmp_path, monkeypatch):
    def before(_n, script, board):
        if is_board_read(script):
            board.poke(ATOC_SECTOR, b"\xff" * 0x1000)

    JLink(monkeypatch, before=before)
    out = _flash(tmp_path, monkeypatch)
    said = _message(out)
    assert "4096 bytes beside the new program are 0xFF" in said and "The write erased" not in said
    assert "J-Link may have erased them" in said and "formats its own storage" in said


def _after_the_write(monkeypatch, *pokes, stop="RSetType", **kw):
    def after(_n, script, board, _text):
        if "loadbin" in script:
            for address, data in pokes:
                board.poke(address, data)

    return JLink(
        monkeypatch, after=after, stop_at=stop and (lambda l: l.startswith(stop)), **kw)


@pytest.mark.parametrize("stop, start", [
    ("RSetType", "The write failed and tan read other data at 0x80010000"),
    (None, "J-Link reported a good write, but tan read other data at 0x80010000")])
def test_a_wrong_program_comes_before_the_erased_neighbours(tmp_path, monkeypatch, stop, start):
    _after_the_write(monkeypatch, (ATOC_SECTOR, b"\xff" * 64), (APP_AT, b"\0"), stop=stop)
    said = _message(out := _flash(tmp_path, monkeypatch))
    (record,) = _records()
    assert out[0] == 1 and start in said and "formats its own storage" not in said
    wanted = [start, "the program on the board is incomplete", "64 bytes beside the new program",
              str(record.path), "Any new access can make the probe restart and reset the board.",
              "Keep the board switched on and run the same command again: tan then asks whether",
              "tan cannot repair the board", "Alp Lab support"]
    assert [said.index(w) for w in wanted] == sorted(said.index(w) for w in wanted)


def test_erased_neighbours_after_a_failed_write_are_no_storage_of_a_program(tmp_path, monkeypatch):
    _after_the_write(monkeypatch, (ATOC_SECTOR, b"\xff" * 64))
    said = _message(_flash(tmp_path, monkeypatch))
    assert "The write failed. tan read the new program completely, but 64 bytes beside" in said
    assert "formats its own storage" not in said and "Keep the board switched on" in said


def test_the_second_entry_speaks_only_of_itself(tmp_path, monkeypatch):
    _two_slices(monkeypatch)

    def after(n, script, _board, _text):
        if n and is_halt_check(script):
            for _name, path, _address, _size in parse(script):
                Path(path).write_bytes(b"")

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "failed"]
    assert "wrote nothing for this entry" in _message(out, 1)

# ── another chip ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("manifest, sdk, warned", [
    ("alif:ensemble:e8", None, False), ("alif:ensemble:e7", "alif:ensemble:e8", True),
    (None, "alif:ensemble:e8", False), (None, "alif:ensemble:e7", True),
    (None, None, True)])  # a chip that is not known
def test_one_warning_when_the_sector_size_was_never_measured(
        tmp_path, monkeypatch, manifest, sdk, warned):
    _two_slices(monkeypatch)
    parse_manifest = flash_cmd.parse_system_manifest
    monkeypatch.setattr(flash_cmd, "parse_system_manifest", lambda *a, **k: dataclasses.replace(
        parse_manifest(*a, **k), silicon=manifest))
    monkeypatch.setattr(flash_sector_guard, "silicon_for", lambda _root, sku: sdk if sku else None)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0, out
    assert _codes(out) == (["flash.sector-size-unmeasured"] if warned else [])
    if warned:
        said = _issue(out, "flash.sector-size-unmeasured")
        assert said.severity == "warning" and "Ensemble E8" in said.message
        assert said.message.endswith(
            "Make a copy of data you need from these sectors before you flash.")


def test_the_folder_with_the_old_data_stays_named(tmp_path, monkeypatch):
    """Interrupted in the middle, then flashed three times without an answer."""
    record = _killed_run(tmp_path, monkeypatch)
    board = Board()
    board.sectors[ATOC_SECTOR] = bytearray(FF)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    for _ in range(3):
        fake = JLink(monkeypatch, board=board, after=_asleep)
        out = _flash(tmp_path, monkeypatch)
        assert out[0] == 1 and fake.kinds == ["read"]
        assert str(record.path) in _issue(out, "flash.old-data-missing").message
    assert [r.sectors for r in _records()] == [record.sectors]
