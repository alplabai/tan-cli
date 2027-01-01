# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: an ordinary `tan flash` changes no byte beside its images, and a stopped run
never loses the old ones. The real command runs against a simulated J-Link (`Board.run`)."""
from __future__ import annotations

import errno
import os
import re
import shutil
from pathlib import Path

import pytest

from tan.commands import flash_cmd, jlink_running
from tan.commands.flash_options import OldDataAnswer
from tan.core import flash_backup as backup
from tan.core.flow_d_messages import NEW_ACCESS
from tan.core.sector_pad import Region
from tests.commands import jlink_double
from tests.commands.fake_board import SECTOR, Board, parse
from tests.commands.flow_d_transcripts import is_board_read, is_halt_check, is_halted_read
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_probe_selection import A, C, SHARED, _probes
from tests.commands.test_flash_write_guard import _two_slices

APP_AT, ATOC_AT = 0x80010000, 0x8057F5B0
APP_SECTOR, ATOC_SECTOR = APP_AT, 0x8057C000
#: One and a half sectors, and a package in the middle of one sector.
APP, ATOC = b"\xa5" * (SECTOR + 0x1234), b"\x5a" * 0xA50
ARGS = (
    '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000", atoc: pkg.bin, '
    'atoc_address: "0x8057F5B0", confirm: true, atoc_unqueryable: true}')
SPAN = 0x80000000, 0x600000
C_SERIAL = "000999000001"


class Killed(BaseException):
    """tan itself is killed: nothing after this line runs."""


class JLink:
    """`before(n, script, board)` runs before session `n`, `after(...)` after it. `stop_at` makes
    J-Link crash in the write session."""

    def __init__(self, monkeypatch, *, board=None, before=None, after=None, stop_at=None,
                 stop_status=139, emulators=(C_SERIAL,)):
        self.board, self.stop_status = board or Board(), stop_status
        self.before, self.after, self.stop_at = before, after, stop_at
        self.emulators = emulators
        self.scripts: list[str] = []
        jlink_double.put(monkeypatch, self._spawn)

    def _spawn(self, _argv, script, *_a, **_k):
        if "ShowEmuList" in script:
            return flash_cmd._Outcome(success=True, returncode=0, stdout="\n".join(
                f"J-Link[{i}]: Connection: USB, Serial number: {sn}, ProductName: J-Link"
                for i, sn in enumerate(self.emulators)))
        n = len(self.scripts)
        self.scripts.append(script)
        if self.before:
            self.before(n, script, self.board)
        text, status = self.board.run(
            script, stop_at=self.stop_at if "loadbin" in script else None)
        status = self.stop_status if status == 139 else status
        if self.after:
            text = self.after(n, script, self.board, text) or text
        return flash_cmd._Outcome(success=status == 0, stdout=text, returncode=status)

    @property
    def kinds(self):
        return [_kind(s) for s in self.scripts]


def _kind(script):
    if "loadbin" in script:
        return "write"
    if is_halted_read(script):
        return "halted compare"
    if is_board_read(script):
        return "read" if is_halt_check(script) else "compare"
    return "read" if is_halt_check(script) else "boot"


def _flash(tmp_path, monkeypatch, *, app=APP, atoc=ATOC, **kw):
    (tmp_path / "build").mkdir(exist_ok=True)
    (tmp_path / "build" / "app.bin").write_bytes(app)
    (tmp_path / "build" / "pkg.bin").write_bytes(atoc)
    kw.setdefault("flash_args", ARGS)
    return _flow_d_run(tmp_path, monkeypatch, output_artefact="app.bin", **kw)


def _store():
    return backup.default_store(os.environ)


def _records():
    records, damaged = backup.read_store(_store())
    assert damaged == []
    return records


class Says(OldDataAnswer):
    """`--old-data` with the word `word` and the right ID for every question."""

    def __init__(self, word):
        super().__init__((word,))
        self.word, self.asked = word, []

    def get(self, question):
        self.asked.append(question)
        self.options = (f"{self.word}:{question.id}",)
        return super().get(question)


def _codes(out):
    """Without the advice to set `expect_dpidr`, which every run of this file gets."""
    return [i.code for i in out[2] if i.code != "flash.dpidr-preflight-unarmed"]


def _issue(out, code):
    (found,) = [i for i in out[2] if i.code == code]
    return found


def _jlink(out, n=0):
    return out[1]["entries"][n]["jlink"]


def _message(out, n=0):
    return out[1]["entries"][n]["message"]


def _expected(before, *images):
    out = bytearray(before)
    for address, data in images:
        out[address - SPAN[0] : address - SPAN[0] + len(data)] = data
    return bytes(out)


# ── a normal run ────────────────────────────────────────────────────────────


def test_a_flash_changes_no_byte_beside_the_images(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    before = fake.board.read(*SPAN)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0, out
    assert fake.board.read(*SPAN) == _expected(before, (APP_AT, APP), (ATOC_AT, ATOC))
    assert fake.kinds == ["read", "write", "boot", "compare"]
    assert out[1]["entries"][0]["status"] == "ok" and _codes(out) == []  # nothing for the user to do
    jlink = _jlink(out)
    assert jlink["verification"] == "readback-verified"
    assert jlink["freshReadback"]["state"] == "verified"
    (record,) = _records()
    assert record.state == backup.DONE and record.jlink_may_run is False
    assert jlink["backup"] == {
        "path": str(record.path), "state": "done", "jlinkMayRun": False, "writeGood": False,
        "sectors": ["0x80014000", "0x8057C000"]}


def test_the_exact_scripts(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    assert _flash(tmp_path, monkeypatch)[0] == 0
    scripts = [re.sub(r"\S*tan-sectors-\w+[\\/]", "", s) for s in fake.scripts]
    dhcsr = "mem32 0xE000EDF0, 0x1"
    connect = ["si SWD", "speed 4000", "device PART_PROFILE", "connect"]
    assert scripts[0].splitlines() == [
        *connect, "h", dhcsr,
        "savebin old-80014000.bin 0x80014000 0x4000",
        "savebin old-8057C000.bin 0x8057C000 0x4000",
        dhcsr, "mem32 0xE001E014, 0x1", "exit"]
    assert scripts[1].splitlines() == [
        *connect, "exec SetSkipProgOnCRCMatch = 0", "h", dhcsr,
        "verifybin old-80014000.bin 0x80014000",
        "verifybin old-8057C000.bin 0x8057C000",
        "loadbin new-80010000.bin 0x80010000, noreset",
        "loadbin new-8057C000.bin 0x8057C000, noreset",
        "verifybin new-80010000.bin 0x80010000",
        "verifybin new-8057C000.bin 0x8057C000",
        "RSetType 2", "r", "g", "exit"]
    assert not {"h", "r", "g"} & set(scripts[2].splitlines()) and "bin" not in scripts[2]
    assert scripts[3].splitlines() == [
        *connect, dhcsr,
        "savebin now-80010000.bin 0x80010000 0x8000",
        "savebin now-8057C000.bin 0x8057C000 0x4000",
        dhcsr, "exit"]


@pytest.mark.parametrize("readback", [False, True])
def test_the_old_data_is_never_read_and_checked_in_one_process(tmp_path, monkeypatch, readback):
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"readback": readback})
    assert out[0] == 0, out
    for script in fake.scripts:
        names = [c[0] for c in parse(script)]
        if _kind(script) == "boot":
            assert names == []
            continue
        if "loadbin" in names:
            assert set(names[: names.index("loadbin")]) == {"verifybin"}  # the first access
        else:
            assert set(names) == {"savebin"}
    assert fake.kinds == ["read", "write", "boot", "compare"]


def test_two_cores_keep_their_neighbours(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch)
    before = fake.board.read(*SPAN)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0, out
    assert fake.board.read(*SPAN) == _expected(
        before, (APP_AT, APP), (ATOC_AT, ATOC), (0x80200000, APP), (0x80300000, ATOC))
    assert fake.kinds == ["read", "write", "boot", "compare"] * 2
    assert [r.state for r in _records()] == ["done", "done"]


def test_an_image_that_ends_on_a_sector_border_needs_no_old_data(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    before = fake.board.read(*SPAN)
    app = b"\xa5" * SECTOR
    out = _flash(tmp_path, monkeypatch, app=app)
    assert out[0] == 0, out
    assert fake.board.read(*SPAN) == _expected(before, (APP_AT, app), (ATOC_AT, ATOC))
    assert [c[2] for c in parse(fake.scripts[0])] == [ATOC_SECTOR]


def test_a_write_without_edge_sectors_still_leaves_a_record(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, app=b"\xa5" * SECTOR, atoc=b"\x5a" * SECTOR,
                 flash_args=ARGS.replace("0x8057F5B0", "0x8057C000"))
    assert out[0] == 0, out
    assert parse(fake.scripts[0]) == [] and [s.sectors for s in _records()] == [()]


def test_a_dry_run_shows_the_sectors_and_touches_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, dry_run=True)
    assert out[0] == 0 and fake.scripts == [] and not _store().exists()
    plan = out[1]["entries"][0]["plan"]
    assert plan["wholeSectors"] == [
        {"name": "app","first": "0x80010000", "end": "0x80018000",
         "keptBytes": 0x8000 - len(APP)},
        {"name": "atoc","first": "0x8057C000", "end": "0x80580000",
         "keptBytes": SECTOR - len(ATOC)}]
    assert sum(l.startswith("verifybin") for l in plan["jlinkScript"]) == 4


# ── the old data changes, or cannot be read ─────────────────────────────────


def _change_before(*sessions):
    def before(n, _script, board):
        if n in sessions:
            board.poke(ATOC_SECTOR + 0x10, bytes([0x80 + n]))
    return before


def test_a_failed_check_writes_nothing_and_reads_again(tmp_path, monkeypatch):
    loads = []

    def after(_n, script, _board, text):
        if "loadbin" in script:
            loads.append("J-Link>loadbin" in text)

    fake = JLink(monkeypatch, before=_change_before(1), after=after)
    before = fake.board.read(*SPAN)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0, out
    assert fake.kinds == ["read", "write", "read", "write", "boot", "compare"]
    assert loads == [False, True]
    # The new value of the other program is kept, not the one of the first read.
    assert fake.board.read(*SPAN) == _expected(
        before, (APP_AT, APP), (ATOC_AT, ATOC), (ATOC_SECTOR + 0x10, b"\x81"))
    assert _codes(out) == [] and Path(_jlink(out)["oldDataRetry"]["transcriptPath"]).is_file()
    assert [(r.state, r.jlink_may_run) for r in _records()] == [("done", False)] * 2


def test_the_second_failed_check_stops_the_run(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, before=_change_before(1, 3))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"] * 2
    assert _codes(out) == ["flash.old-data-changed"]
    assert "wrote nothing" not in _message(out) and "also when tan tried again" in _message(out)
    assert "Keep the board switched on" in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert "Stop Linux, or (on an Ensemble E8)" in _message(out) and (
        "with `tan flash --ram --allow-incomplete-flash`, and then run the same command again at once. That option "
        "is right here, because J-Link reported that nothing was written.") in _message(out)
    assert "incomplete program" not in _message(out)
    board = Board()
    board.poke(ATOC_SECTOR + 0x10, b"\x83")
    assert fake.board.read(ATOC_SECTOR, SECTOR) == board.read(ATOC_SECTOR, SECTOR)
    # That nothing was written is only what J-Link says, so the last record stays.
    assert [(r.state, r.jlink_may_run) for r in _records()] == [("done", False), ("open", False)]


def test_the_second_failed_check_over_an_earlier_open_flash_offers_no_ram(tmp_path, monkeypatch):
    """That one can have left an incomplete program, so the option would be wrong."""
    made = backup.save_record(
        _store(), "m55_he", [(Region("atoc", ATOC_AT, 16), b"\1" * 16)], {ATOC_SECTOR: Board().read(ATOC_SECTOR, SECTOR)},
        probe_serial=C_SERIAL, usb_path="9-9")
    backup.set_jlink_may_run(made, False)
    JLink(monkeypatch, before=_change_before(1, 3))
    out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert _codes(out)[0] == "flash.old-data-changed"
    assert "Stop Linux, and then run the same command again at once. If it fails again" in _message(out)
    assert "--ram" not in _message(out)


def test_after_the_second_failed_check_no_other_entry_starts(tmp_path, monkeypatch):
    """Whether J-Link wrote is not known, and the boot step of the next entry resets the board."""
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, before=lambda n, _s, board: n in (1, 3) and board.poke(
        0x80301000, bytes([0x80 + n])))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"] * 2
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert out[1]["entries"][1]["status"] == "skipped"
    assert "the board may hold an incomplete program after m55_he" in _message(out, 1)


def test_a_sector_that_cannot_be_read_completely_is_never_guessed(tmp_path, monkeypatch):
    def after(_n, script, _board, _text):
        for name, path, _address, _size in parse(script):
            if name == "savebin":
                Path(path).write_bytes(Path(path).read_bytes()[:-4])

    fake = JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"] and _records() == []
    assert _codes(out) == ["flash.sector-read-failed"]
    assert _jlink(out)["haltCheck"]["unreadSectors"] == ["0x80014000", "0x8057C000"]


@pytest.mark.parametrize("second", ["E000EDF0 = 01010001", ""])  # it runs, or no answer
def test_a_core_that_may_run_again_during_the_read_stops_the_run(tmp_path, monkeypatch, second):
    def after(_n, script, _board, text):
        head, _, tail = text.rpartition("E000EDF0 = 00130003")
        return f"{head}{second}{tail}" if is_halt_check(script) else None

    fake = JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"] * (3 if second else 1) and _records() == []


def test_a_write_without_the_answers_of_the_check_is_not_good(tmp_path, monkeypatch):
    """J-Link ran `loadbin` but its output lacks one `Verify successful.` of the old data."""
    def after(_n, script, _board, text):
        if "loadbin" in script:
            return text.replace("Verify successful.\n", "", 1)

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and out[1]["entries"][0]["status"] == "failed"
    assert "did not confirm the data beside it before the write" in _message(out)


# ── the compare ─────────────────────────────────────────────────────────────


def _before_compare(address, data):
    def before(_n, script, board):
        if is_board_read(script):
            board.poke(address, data)
    return before


def test_a_changed_neighbour_is_a_warning(tmp_path, monkeypatch):
    JLink(monkeypatch, before=_before_compare(ATOC_SECTOR + 0x20, b"\x80\x81"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == ["flash.neighbour-changed"]
    said = _issue(out, "flash.neighbour-changed")
    assert said.severity == "warning"
    assert "2 bytes beside the new program" in said.message and "0x8057C020" in said.message
    (record,) = _records()
    assert (record.state, record.changed) == ("done", ())
    assert f"The data from before is in {record.path}" in said.message


@pytest.mark.parametrize("address, data", [
    (ATOC_SECTOR + 0x20, b"\xff" * 16),  # beside the package
    (ATOC_AT + 4, b"\x00"),  # in the package
    (APP_AT + SECTOR + 0x100, b"\x00"),  # in the program
])
def test_erased_neighbours_and_a_wrong_image_are_failures(tmp_path, monkeypatch, address, data):
    JLink(monkeypatch, before=_before_compare(address, data))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _codes(out) == ["flash.readback-mismatch"], out
    (record,) = _records()
    assert record.state == "open" and record.jlink_may_run is False
    assert NEW_ACCESS in _message(out) and str(record.path) in _message(out)
    assert _jlink(out)["verification"] == "not-verified"
    if data[0] == 0xFF:
        assert "16 bytes beside" in _message(out)
        assert "tan then asks whether to put the old data back" in _message(out)
    else:
        assert "run the same command again" in _message(out)


def test_a_sleeping_program_leaves_the_record_open_and_is_no_failure(tmp_path, monkeypatch):
    def after(_n, script, _board, text):
        if is_board_read(script):
            return text.replace("01010001", "FFFFFFFF")

    fake = JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == ["flash.readback-fresh-unconfirmed"]
    (record,) = _records()
    assert record.state == "open" and record.jlink_may_run is False
    assert record.write_good and _jlink(out)["backup"]["writeGood"] is True
    # The next flash reads the same sectors in a new session: that is the missing compare.
    fake.after = None
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == [] and "openBackups" not in _jlink(out)
    assert [r.state for r in _records()] == ["done", "done"]


# ── J-Link crashes, or tan is killed ────────────────────────────────────────


def _write_lines(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    assert _flash(tmp_path, monkeypatch)[0] == 0
    lines = fake.scripts[1].splitlines()
    shutil.rmtree(_store())
    return lines


@pytest.mark.parametrize("status", [
    139,  # J-Link itself crashed, so it has ended
    255,  # a lost connection of a wrapper: J-Link may still run
])
def test_jlink_stops_at_any_line_of_the_write(tmp_path, monkeypatch, status):
    lines = _write_lines(tmp_path, monkeypatch)
    first_load = next(i for i, l in enumerate(lines) if l.startswith("loadbin"))
    for n in range(len(lines)):
        left = iter(range(len(lines)))
        fake = JLink(
            monkeypatch, stop_at=lambda _line, left=left, n=n: next(left) == n, stop_status=status)
        before = fake.board.read(*SPAN)
        out = _flash(tmp_path, monkeypatch)
        assert out[0] == 1 and out[1]["entries"][0]["status"] == "failed", lines[n]
        (record,) = _records()
        for sector in record.sectors:
            at = sector.address - SPAN[0]
            assert sector.old == before[at : at + SECTOR], lines[n]
        now = fake.board.read(*SPAN)
        if status == 255:  # the mark stays, and no other session starts
            assert record.jlink_may_run and record.state == "open", lines[n]
            assert fake.kinds == ["read", "write"], lines[n]
        else:
            assert not record.jlink_may_run, lines[n]
            if record.state == "done":
                assert now in (before, _expected(before, (APP_AT, APP), (ATOC_AT, ATOC))), lines[n]
        if n <= first_load:
            assert now == before, lines[n]
        else:  # whatever is written is complete with its old neighbours
            changed = {a // SECTOR for a in range(0, SPAN[1], 64) if now[a:a+64] != before[a:a+64]}
            wanted = _expected(before, (APP_AT, APP), (ATOC_AT, ATOC))
            for s in changed:
                assert now[s * SECTOR : (s + 1) * SECTOR] == wanted[s * SECTOR : (s + 1) * SECTOR]
        shutil.rmtree(_store())


def _killed_run(tmp_path, monkeypatch, **kw):
    """tan is killed at the start of the write session."""
    def before(_n, script, _board):
        if "loadbin" in script:
            raise Killed

    fake = JLink(monkeypatch, before=before)
    old = fake.board.read(ATOC_SECTOR, SECTOR)
    with pytest.raises(Killed):
        _flash(tmp_path, monkeypatch, **kw)
    (record,) = _records()
    assert record.jlink_may_run and record.state == "open"
    assert record.sectors[-1].old == old
    return record


@pytest.mark.parametrize("runs", [True, None])
def test_a_jlink_of_a_killed_run_stops_the_next_flash(tmp_path, monkeypatch, runs):
    record = _killed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: runs)
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.scripts == [] and _codes(out) == ["flash.jlink-still-running"]
    assert str(record.path) in _message(out) and "wrote nothing" in _message(out)
    assert _records() == [record]


def test_when_that_jlink_has_ended_the_next_flash_goes_on(tmp_path, monkeypatch):
    record = _killed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == ["flash.backup-open"]
    assert str(record.path) in _issue(out, "flash.backup-open").message
    old, new = _records()
    assert (old.path, old.state, old.jlink_may_run) == (record.path, "open", False)
    assert old.sectors == record.sectors and new.state == "done"


# ── the store ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("where", ["prepare", "save", "space"])
def test_a_full_disk_stops_before_the_write(tmp_path, monkeypatch, where):
    real = backup._write_file

    def write_file(path, data):
        if where == "prepare" or (where == "save" and path.name != backup.MANIFEST and data != b"tan"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, data)

    monkeypatch.setattr(backup, "_write_file", write_file)
    if where == "space":
        monkeypatch.setattr(backup.shutil, "disk_usage", lambda _p: type("U", (), {"free": 10})())
    fake = JLink(monkeypatch)
    before = fake.board.read(*SPAN)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _codes(out) == ["flash.backup-store-unusable"]
    assert fake.kinds == (["read"] if where == "save" else [])
    assert fake.board.read(*SPAN) == before and "wrote nothing" in _message(out)


def test_a_damaged_record_stops_the_run(tmp_path, monkeypatch):
    record = _killed_run(tmp_path, monkeypatch)
    (record.path / backup.MANIFEST).write_text("{", encoding="utf-8")
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.scripts == [] and _codes(out) == ["flash.backup-damaged"]
    assert str(record.path) in _message(out) and record.path.is_dir()


# ── several probes ──────────────────────────────────────────────────────────

ON_C = {**_probes(A, C), "probe_serial": C_SERIAL}
ON_A = {**_probes(A), "probe_serial": SHARED}


def test_the_record_names_the_probe(tmp_path, monkeypatch):
    JLink(monkeypatch)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 0
    (record,) = _records()
    assert record.probe_serial == C_SERIAL


def test_the_same_probe_twice_is_refused(tmp_path, monkeypatch):
    JLink(monkeypatch)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 0
    (record,) = _records()
    fake = JLink(monkeypatch)
    with backup.probe_lock(_store(), record.probe_serial, record.usb_path) as held:
        assert held
        out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert out[0] == 1 and _codes(out) == ["flash.probe-busy"] and fake.scripts == []
    assert "wrote nothing" in _message(out)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 0  # the lock is free again


def test_two_probes_are_flashed_in_parallel(tmp_path, monkeypatch):
    """The other probe is in the middle of its write: its lock is held, its record has the mark,
    and its J-Link runs."""
    record = _killed_run(tmp_path, monkeypatch, probe_kwargs=ON_C)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: pytest.fail("not asked"))
    JLink(monkeypatch, emulators=(SHARED,))
    with backup.probe_lock(_store(), record.probe_serial, record.usb_path) as held:
        assert held
        out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_A)
    assert out[0] == 0 and "flash.backup-open" not in _codes(out), out
    assert _records()[0] == record


def test_a_record_without_a_probe_counts_for_every_probe(tmp_path, monkeypatch):
    record = _killed_run(tmp_path, monkeypatch)
    assert record.probe_serial is None and record.usb_path is None
    monkeypatch.setattr(jlink_running, "running", lambda _exe: True)
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert out[0] == 1 and _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []


def test_a_run_without_a_probe_never_clears_the_mark_of_a_known_one(tmp_path, monkeypatch):
    record = _killed_run(tmp_path, monkeypatch, probe_kwargs=ON_C)
    seen = []
    monkeypatch.setattr(jlink_running, "running", lambda _exe: bool(seen.append(1)))
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and seen and _records()[0] == record
