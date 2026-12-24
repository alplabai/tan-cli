# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: `tan flash` reads the board's boot list in its halt check, decides, and reports it.
The result of the flash stays the same. The real command runs against the simulated J-Link of
`test_flash_sector_guard.py`, on a board with a made-up boot list (`atoc_bytes`)."""
from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_boot_list, flash_cmd, flash_sector_guard
from tan.commands.flash_old_records import Refused
from tan.core import flash_boot_list as core
from tan.core.atoc_decision import AtocDecision
from tan.core.atoc_table import AtocTable
from tests.commands.fake_board import SECTOR, Board, parse
from tests.commands.flow_d_transcripts import NOT_HALTED, DONE, STOPPED_AT_HALT
from tests.commands.test_flash_read_session import CRASHED
from tests.commands.test_flash_sector_guard import (
    JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)
from tests.core.atoc_bytes import DEVICE, HE, HP, REGION, Prog, memory, package, updated

M55_HE = Prog(b"m55_he", 0x43, address=HE)
M55_HP = Prog(b"m55_hp", 0x42, b"program two " * 50, address=HP)
NEW_HP = updated(M55_HP)
LOADER = Prog(b"MCUBOOT-", 0x43, b"a boot loader " * 60, address=REGION.mram_start)
ROW = [REGION.atoc_start, REGION.atoc_start + SECTOR]
FULL = ["read", "write", "boot", "compare"]


def _metadata(tmp_path):
    folder = tmp_path / "sdk" / "metadata" / "e1m_modules"
    folder.mkdir(parents=True, exist_ok=True)
    rows = [("he_slot0", HE, 64, "m55_he"), ("hp_slot0", HP, 64, "m55_hp"),
            ("atoc", REGION.atoc_start, 32, None), ("mram_main", REGION.mram_start, 256, None)]
    (folder / "S.yaml").write_text(
        "schema_version: 2\nsilicon: alif:ensemble:e8\nmemory_map:\n" + "".join(
            f"  - {{ name: {name}, base: 0x{base:x}, size_kib: {kib}"
            + (f", accessible_from: [{core_id}]" if core_id else "") + " }\n"
            for name, base, kib, core_id in rows), encoding="utf-8")


def _board(*progs, image=None):
    """A board that holds these programs and their list; everything else is 0x00."""
    data = memory(package(*progs)[0], *progs) if image is None else image
    board = Board()
    for at in range(0, len(data), SECTOR):
        board.sectors[REGION.mram_start + at] = bytearray(data[at : at + SECTOR])
    return board


def _map_text(report):
    names = "".join(f"0x0 0x20 32 APP TOC entry for {n} obj_address {a}\n" for n, a in report.entries)
    return f"{names} - APP Package total size: {report.package_size} bytes\n"


def _run(tmp_path, monkeypatch, then, *, metadata=True, map_text=None, app=NEW_HP, **kw):
    """Flash `app` with a supplied package that names `then`."""
    data, said = package(*then)
    if metadata:
        _metadata(tmp_path)
    (tmp_path / "build").mkdir(exist_ok=True)
    text = _map_text(said) if map_text is None else map_text
    if text:
        (tmp_path / "build" / "app-package-map.txt").write_text(text, encoding="latin-1")
    kw.setdefault("flash_args", (
        f'{{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x{app.address:x}", '
        f'atoc: pkg.bin, atoc_address: "0x{REGION.end - len(data):x}", '
        "confirm: true, atoc_unqueryable: true}"))
    return _flash(tmp_path, monkeypatch, app=app.image, atoc=data, **kw)


def _kinds(fake):
    return ["list" if re.search(r"list-\w{8}-", s) else _kind(s) for s in fake.scripts]


def _block(out):
    return out[1]["entries"][0]["bootList"]


def _decision(out):
    return _block(out)["decision"]


def _reads(script):
    return [(address, size) for name, _path, address, size in parse(script) if name == "savebin"]


def _change(address, value, *sessions):
    """`after` for `JLink`: J-Link read `value` at `address` in these of the sessions that read the
    list, counted from 0."""
    seen = []

    def after(_n, script, _board, _text):
        if _kind(script) != "read":
            return None
        seen.append(1)
        for name, path, low, size in parse(script):
            if name == "savebin" and low <= address < low + size and len(seen) - 1 in sessions:
                data = bytearray(Path(path).read_bytes())
                data[address - low : address - low + len(value)] = value
                Path(path).write_bytes(data)
        return None

    return after


ZERO = bytes(4)
CRC = REGION.end - 16
NOW, THEN = (DEVICE, M55_HE, M55_HP), (DEVICE, M55_HE, NEW_HP)


# ── a normal flash ──────────────────────────────────────────────────────────


def test_a_good_list_costs_no_session_and_says_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0, out
    assert _kinds(fake) == FULL and _codes(out) == [] and "sessionRetries" not in _jlink(out)
    block = _block(out)
    assert (block["state"], block["reason"]) == ("ok", None)
    assert block["region"] == {"address": "0x80038000", "end": "0x80040000"}
    assert [e["name"] for e in block["entries"]] == ["DEVICE", "m55_he", "m55_hp"]
    assert _decision(out) == {
        "verdict": "nothing-lost", "because": None, "lost": [], "overwritten": [], "replaced": [],
        "notJudged": [], "unnamed": [],
        "sentence": "Every program the board starts now is also in the new boot list."}
    assert not any("boot list" in line or "another program" in line for line in out[3])


def test_on_a_chip_whose_sector_size_was_not_measured_tan_asks(tmp_path, monkeypatch):
    monkeypatch.setattr(flash_sector_guard, "E8_SILICON", "another chip")
    JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN)
    assert _block(out)["state"] == "ok" and _decision(out)["because"] == "not-judged"
    assert any("another program" in line for line in out[3])


def test_the_list_is_read_with_the_core_halted_and_after_the_chip_id(tmp_path, monkeypatch):
    from tan.commands import flash_write_guard

    fake = JLink(monkeypatch, board=_board(*NOW))
    order, spawn = [], fake._spawn
    monkeypatch.setattr(
        flash_write_guard, "check_id", lambda *_a, **_k: order.append("chip ID"))
    monkeypatch.setattr(flash_cmd, "_spawn_jlink", lambda argv, script, *a, **k: (
        "ShowEmuList" in script or order.append(_kind(script)), spawn(argv, script, *a, **k))[1])
    assert _run(tmp_path, monkeypatch, THEN)[0] == 0
    assert order == ["chip ID", *FULL]
    lines = [re.sub(r"\S*tan-sectors-\w+[\\/]", "", s) for s in fake.scripts[0].splitlines()]
    dhcsr = "mem32 0xE000EDF0, 0x1"
    assert lines[lines.index("connect"):] == [
        "connect", "h", dhcsr,
        "savebin old-80020000.bin 0x80020000 0x4000",
        "savebin old-8003C000.bin 0x8003C000 0x4000",
        dhcsr,
        "savebin list-80038000.bin 0x80038000 0x4000", dhcsr,  # the only new lines
        "exit"]


@pytest.mark.parametrize("now", [NOW, (), (*NOW, replace(LOADER, name=b"OTHER"))])
def test_the_write_session_is_the_same_as_without_the_list(tmp_path, monkeypatch, now):
    """Good, empty and with a loss: the scripts from the write on, the data and the result."""
    seen = []
    for metadata in (True, False):
        folder = tmp_path / str(metadata)
        folder.mkdir()
        fake = JLink(monkeypatch, board=_board(*now) if now else _board(image=bytes(0x40000)))
        out = _run(folder, monkeypatch, THEN, metadata=metadata)
        first = next(i for i, s in enumerate(fake.scripts) if "loadbin" in s)
        seen.append((
            [re.sub(r"\S*tan-sectors-\w+[\\/]", "", s) for s in fake.scripts[first:]],
            fake.board.sectors, out[0], out[1]["entries"][0]["status"],
            [c for c in _codes(out) if c not in ("flash.session-retried", "flash.backup-open")]))
    assert seen[0] == seen[1] and seen[0][2:4] == (0, "ok")


def test_a_dry_run_and_an_unconfirmed_run_start_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN, dry_run=True)
    assert out[0] == 0 and fake.scripts == [] and "A later version" not in _message(out)
    block = _block(out)
    assert (block["state"], block["decision"], block["entries"]) == ("not-read", None, [])
    assert block["reason"] == core.NOT_READ_WHY and block["region"]["address"] == "0x80038000"
    size = len(package(*THEN)[0])
    out = _run(tmp_path, monkeypatch, THEN, flash_args=(
        '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80020000", atoc: pkg.bin, '
        f'atoc_address: "0x{REGION.end - size:x}"}}'))
    assert out[0] == 1 and fake.scripts == [] and _block(out)["state"] == "not-read"
    assert _issue(out, "flash.confirm-required").message.endswith(
        " A later version of tan writes without `--confirm`; use `--dry-run` for a preview.")


# ── something is lost ───────────────────────────────────────────────────────


def test_a_lost_program_is_named_and_the_flash_goes_on(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, (DEVICE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == FULL and _codes(out) == []
    decision = _decision(out)
    assert (decision["verdict"], decision["because"], decision["lost"]) == ("ask", "lost", ["m55_he"])
    assert [line for line in out[3] if "boot list" in line] == [
        "m55_hp: The new boot list does not start these programs as before: m55_he."]


def test_an_overwritten_program_is_named(tmp_path, monkeypatch):
    stored = Prog(b"A32_DTB", 0x00, b"device tree" * 9, address=HP + 0x100)
    fake = JLink(monkeypatch, board=_board(DEVICE, stored))
    out = _run(tmp_path, monkeypatch, (DEVICE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == FULL
    assert _decision(out)["overwritten"] == ["A32_DTB"]
    assert any("covers the stored program of A32_DTB, which must then be flashed again." in line
               for line in out[3])


def test_a_program_that_stays_in_the_list_but_is_overwritten_is_named():
    decision = AtocDecision("ask", "", because="lost", overwritten=("A32_DTB",))
    (line,) = core.text_line("e", core.report(AtocTable("ok"), None, decision))
    assert line == ("e: The write covers the stored program of A32_DTB, which must then be flashed "
                    "again.")


def test_a_new_name_for_the_same_slot_is_a_normal_flash(tmp_path, monkeypatch):
    JLink(monkeypatch, board=_board(DEVICE, replace(M55_HP, name=b"ALP-HP")))
    out = _run(tmp_path, monkeypatch, (DEVICE, NEW_HP))
    assert _decision(out)["verdict"] == "nothing-lost"
    assert _decision(out)["replaced"] == [{"old": "ALP-HP", "new": "m55_hp"}]


def test_without_the_map_of_a_supplied_package_nothing_is_proven(tmp_path, monkeypatch):
    JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN, map_text="")
    decision = _decision(out)
    assert (decision["verdict"], decision["because"]) == ("ask", "not-judged")
    assert "flash_args.atoc_map" in decision["sentence"]
    assert any("tan cannot tell if another program" in line and "bootList.decision" in line
               for line in out[3])


def test_the_map_is_the_last_block_of_the_file_that_the_manifest_names(tmp_path, monkeypatch):
    JLink(monkeypatch, board=_board(*NOW))
    data, said = package(*THEN)
    end = "* * * END of APP Package * * *\n"
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "signed.txt").write_text(
        _map_text(package(DEVICE, M55_HE)[1]) + end + _map_text(said) + end, encoding="latin-1")
    out = _run(tmp_path, monkeypatch, THEN, map_text="another package", flash_args=(
        '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80020000", atoc: pkg.bin, '
        f'atoc_map: signed.txt, atoc_address: "0x{REGION.end - len(data):x}", confirm: true, '
        "atoc_unqueryable: true}"))
    assert _decision(out)["verdict"] == "nothing-lost"


@pytest.mark.parametrize("size, verdict", [(0, "nothing-lost"), (1, "ask")])
def test_a_package_that_tan_signs_is_compared_with_its_own_map(tmp_path, monkeypatch, size, verdict):
    data, said = package(*THEN)

    def sign(flash_args, _shape, _ctx, _entry_id, _confirm, *, report, **_k):
        folder = tmp_path / "signed"
        folder.mkdir()
        (folder / "AppTocPackage.bin").write_bytes(data)
        text = _map_text(replace(said, package_size=said.package_size + size))
        (folder / "app-package-map.txt").write_text(text, encoding="latin-1")
        address = f"0x{REGION.end - len(data):x}"
        report["atoc"] = {"address": address, "size": len(data), "entries": [
            {"name": n, "objAddress": a} for n, a in said.entries]}
        return {**flash_args, "atoc": str(folder / "AppTocPackage.bin"),
                "atoc_address": address}, "signed"

    monkeypatch.setattr(flash_cmd, "_resolve_flow_d_atoc_via_setools", sign)
    JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN, map_text="", flash_args=(
        '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80020000", confirm: true, '
        "atoc_unqueryable: true}"))
    assert out[0] == 0 and _decision(out)["verdict"] == verdict
    assert set(out[1]["entries"][0]["atoc"]) == {"address", "size", "entries"}


# ── bad reads ───────────────────────────────────────────────────────────────


def _retries(out):
    return [(r["session"], r.get("reason")) for r in _jlink(out).get("sessionRetries", ())]


LIST_AGAIN = [("boot list read", core.NO_GOOD_LIST)]
#: The packages fill the last sector, so the write needs no old data from it, and a wrong read of it
#: concerns only the list.
MIDDLE = Prog(b"m55_he", 0x63, b"runs from the ITCM " * 700, load=0x98000000)
NOW_2, THEN_2 = (DEVICE, MIDDLE, M55_HP), (DEVICE, MIDDLE, NEW_HP)


def test_a_wrong_word_in_a_sector_that_the_write_keeps(tmp_path, monkeypatch):
    """The list is read again, and then the old data too, so the wrong word is gone. Without the
    list, the write session finds it, writes nothing, and the second round is good."""
    fake = JLink(monkeypatch, board=_board(*NOW), after=_change(CRC, ZERO, 0))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    assert _decision(out)["verdict"] == "nothing-lost" and "oldDataRetry" not in _jlink(out)
    assert _reads(fake.scripts[2]) == [(HP, SECTOR), (ROW[1], SECTOR)]  # without the list


def test_one_wrong_word_in_the_first_read_is_read_again(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_change(CRC, ZERO, 0))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    assert _reads(fake.scripts[1]) == [(REGION.atoc_start, 2 * SECTOR)]
    assert _block(out)["state"] == "ok" and _decision(out)["verdict"] == "nothing-lost"
    # A hidden repeat, with its own words: the halt did not fail.
    assert _retries(out) == LIST_AGAIN and _codes(out) == ["flash.session-retried"]
    assert _issue(out, "flash.session-retried").message == (
        "m55_hp: tan read the boot list on the board a second time to be sure, because the first "
        "read showed no good list. Nothing was written by that.")
    assert len({r["transcript"] for r in _jlink(out)["bootListReads"]}) == 1


@pytest.mark.parametrize("second, state, reason", [
    (ZERO, "damaged", "the checksum of the list is wrong"),
    (b"\x01\0\0\0", "unreadable", "two reads of it gave different bytes"),
])
def test_two_bad_reads(tmp_path, monkeypatch, second, state, reason):
    one, two = _change(CRC, ZERO, 0), _change(CRC, second, 1)
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=lambda *a: one(*a) or two(*a))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    assert (_block(out)["state"], _block(out)["reason"]) == (state, reason)
    assert (_decision(out)["verdict"], _decision(out)["because"]) == ("ask", "not-readable")
    assert any(f"boot list on the board is not readable ({reason})" in line for line in out[3])


@pytest.mark.parametrize("fill", [b"\x00", b"\xff"])
def test_an_empty_list(tmp_path, monkeypatch, fill):
    fake = JLink(monkeypatch, board=_board(image=fill * 0x40000))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    assert _block(out)["state"] == "empty" and _decision(out)["because"] == "not-readable"
    assert any("the boot list on the board reads as blank." in line for line in out[3])


def test_a_damaged_list(tmp_path, monkeypatch):
    board = _board(*NOW)
    board.poke(CRC, b"\x01\x02\x03\x04")
    fake = JLink(monkeypatch, board=board)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _block(out)["state"] == "damaged" and _kinds(fake).count("list") == 1


def test_a_damaged_certificate_is_found(tmp_path, monkeypatch):
    """The checksum of the list does not cover it."""
    board = _board(*NOW)
    start = REGION.end - len(package(*NOW)[0])
    board.poke(start + 0x30, bytes(b ^ 0xFF for b in board.read(start + 0x30, 1)))
    JLink(monkeypatch, board=board)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _block(out)["state"] == "damaged"


# ── a package that starts below the row ─────────────────────────────────────

INSIDE = Prog(b"m55_he", 0x63, b"runs from the ITCM " * 1500, load=0x98000000)
LONG = (DEVICE, INSIDE, M55_HP)
LONG_START = REGION.end - len(package(*LONG)[0])


def test_a_long_package_costs_one_more_read(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*LONG))
    out = _run(tmp_path, monkeypatch, (DEVICE, INSIDE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    low = LONG_START - LONG_START % SECTOR
    assert low < REGION.atoc_start and _reads(fake.scripts[1]) == [(low, REGION.atoc_start - low)]
    assert _block(out)["packageAddress"] == f"0x{LONG_START:08X}"
    assert _decision(out)["verdict"] == "nothing-lost"
    assert _codes(out) == [] and _retries(out) == []  # no repeat of a failed read


def test_a_long_package_with_a_bad_first_read(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*LONG), after=_change(LONG_START + 0x30, b"\xff" * 4, 1))
    out = _run(tmp_path, monkeypatch, (DEVICE, INSIDE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == ["read", "list", "list", *FULL]
    low = LONG_START - LONG_START % SECTOR
    assert _reads(fake.scripts[2]) == [(low, REGION.end - low)]  # the whole package again
    assert _decision(out)["verdict"] == "nothing-lost" and _retries(out) == LIST_AGAIN


@pytest.mark.parametrize("speed, kinds, size", [
    (100, ["read", "list", *FULL], 3 * SECTOR),  # 1.3 s, but the repeat would take 3.9 s more
    (10, FULL, 2 * SECTOR)])  # 13 s
def test_the_extra_reads_have_one_limit_in_time(tmp_path, monkeypatch, speed, kinds, size):
    """The speed is the one of the write. A repeat that did not run is not reported as one."""
    fake = JLink(monkeypatch, board=_board(*LONG), after=_change(LONG_START + 0x30, b"\xff" * 4, 1))
    pkg = package(DEVICE, INSIDE, NEW_HP)[0]
    out = _run(tmp_path, monkeypatch, (DEVICE, INSIDE, NEW_HP), flash_args=(
        f'{{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x{HP:x}", jlink_speed: {speed}, '
        f'atoc: pkg.bin, atoc_address: "0x{REGION.end - len(pkg):x}", '
        "confirm: true, atoc_unqueryable: true}"))
    assert out[0] == 0 and _kinds(fake) == kinds and _retries(out) == []
    assert (_block(out)["state"], _block(out)["reason"]) == ("unreadable", core.too_long(size, speed))


# ── no metadata ─────────────────────────────────────────────────────────────


def test_without_metadata_nothing_is_read(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN, metadata=False)
    assert out[0] == 0 and _kinds(fake) == FULL and "list-" not in fake.scripts[0]
    block = _block(out)
    assert block["state"] == "unreadable" and block["region"] is None
    assert "no usable alp-sdk metadata for the module S" in block["reason"]
    assert block["decision"]["because"] == "not-readable"


@pytest.mark.parametrize("old, new", [("name: atoc", "name: other"), ("size_kib: 256", "size_kib: 255")])
def test_metadata_without_a_place_for_the_list(tmp_path, monkeypatch, old, new):
    _metadata(tmp_path)
    file = tmp_path / "sdk" / "metadata" / "e1m_modules" / "S.yaml"
    file.write_text(file.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN, metadata=False)
    assert out[0] == 0 and _kinds(fake) == FULL and _block(out)["region"] is None


# ── J-Link fails ────────────────────────────────────────────────────────────


def _spawns(monkeypatch, fake, answer):
    """`answer(kind, n, script)` can replace the outcome of a session; `n` counts its kind."""
    spawn, seen = fake._spawn, []

    def run(argv, script, *a, **k):
        if "ShowEmuList" in script:
            return spawn(argv, script, *a, **k)
        fake_kind = "list" if re.search(r"list-\w{8}-", script) else _kind(script)
        seen.append(fake_kind)
        out = answer(fake_kind, seen.count(fake_kind) - 1, script)
        if out is None:
            return spawn(argv, script, *a, **k)
        fake.scripts.append(script)
        return out

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", run)
    return seen


def _broken_at_the_list(fake, script, returncode):
    """J-Link halted the core and read what the write needs, and then failed."""
    text, _status = fake.board.run(script, stop_at=lambda line: "list-" in line)
    end = "" if returncode == 139 else "\nCould not read memory.\n\nScript processing completed.\n"
    return flash_cmd._Outcome(success=False, stdout=text + end, returncode=returncode)


def test_jlink_crashes_two_times_in_the_read(tmp_path, monkeypatch):
    """Without the list, the same check is good, so the flash goes on. No third try at the list."""
    fake = JLink(monkeypatch, board=_board(*NOW))
    seen = _spawns(monkeypatch, fake, lambda _kind, _n, script: (
        _broken_at_the_list(fake, script, 139) if "list-" in script else None))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and seen == ["read", "read", *FULL]
    assert "list-" in fake.scripts[1] and "list-" not in fake.scripts[2]
    assert _retries(out) == [("halt check", None), ("halt check", core.READ_FAILED)]
    assert _jlink(out)["sessionRetries"][1]["exitStatus"] == "139"
    assert _block(out)["state"] == "unreadable" and _decision(out)["verdict"] == "ask"
    assert _records()[0].state == "done"
    said = _issue(out, "flash.session-retried").message
    assert "J-Link crashed in the halt check" in said and core.RETRIES[core.READ_FAILED] in said
    assert "did not halt" not in said and "a second time" not in said


def test_files_of_a_crashed_check_do_not_count(tmp_path, monkeypatch):
    """J-Link read all of the list and crashed before the last proof of the halt."""
    fake = JLink(monkeypatch, board=_board(*NOW))

    def answer(_kind, _n, script):
        if "list-" not in script:
            return None
        values = []

        def last_proof(line):
            values.extend([1] if line.startswith("mem32") else [])
            return len(values) == 3

        text, _status = fake.board.run(script, stop_at=last_proof)
        assert all(Path(p).stat().st_size == SECTOR for name, p, _a, _s in parse(script)
                   if name == "savebin")
        return flash_cmd._Outcome(success=False, stdout=text, returncode=139)

    seen = _spawns(monkeypatch, fake, answer)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and seen == ["read", "read", *FULL]
    assert _block(out)["state"] == "unreadable" and _decision(out)["verdict"] == "ask"


@pytest.mark.parametrize("value", ["E000EDF0 = 01010001", "E000EDF0 = FFFFFFFF", ""])
def test_a_core_that_runs_on_while_the_list_is_read(tmp_path, monkeypatch, value):
    """The write needs nothing of that read, so the check runs without it, as before the list."""
    def after(_n, script, _board, text):
        if "list-" in script:
            head, _, tail = text.rpartition("E000EDF0 = 00130003")
            return head + value + tail

    fake = JLink(monkeypatch, board=_board(*NOW), after=after)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _kinds(fake) == ["read", "read", "list", *FULL]
    assert "list-" not in fake.scripts[1]
    assert (_block(out)["state"], _block(out)["reason"]) == (
        "unreadable", "the core was not proven to be halted")
    assert _retries(out) == [("halt check", core.READ_FAILED), *LIST_AGAIN]

def test_one_crash_in_the_read(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    seen = _spawns(monkeypatch, fake, lambda kind, n, script: (
        _broken_at_the_list(fake, script, 139) if kind == "read" and n == 0 else None))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and seen == ["read", *FULL] and _decision(out)["verdict"] == "nothing-lost"
    assert _retries(out) == [("halt check", None)]


def test_jlink_cannot_read_the_list(tmp_path, monkeypatch):
    """J-Link stops with an error: the check runs without the list, and then the list again."""
    fake = JLink(monkeypatch, board=_board(*NOW))
    seen = _spawns(monkeypatch, fake, lambda kind, n, script: (
        _broken_at_the_list(fake, script, 1) if kind == "read" and n == 0 else None))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and seen == ["read", "read", "list", *FULL]
    assert _decision(out)["verdict"] == "nothing-lost"
    assert _retries(out) == [("halt check", core.READ_FAILED), *LIST_AGAIN]


def test_a_missing_file_of_the_list_does_not_stop_the_flash(tmp_path, monkeypatch):
    """J-Link V9.74 goes on after an error and exits with 0."""
    def after(_n, script, _board, _text):
        for name, path, _address, _size in parse(script):
            if name == "savebin" and "list-" in path:
                Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*NOW), after=after)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    assert (_block(out)["state"], _block(out)["reason"]) == (
        "unreadable", "J-Link did not read all of it")


def test_when_the_check_may_run_again_without_the_list(tmp_path, monkeypatch):
    from tan.commands.flash_write_guard import _only_extra_failed

    fake = JLink(monkeypatch, board=_board(*NOW))
    script = ("h\nmem32 0xE000EDF0, 0x1\nmem32 0xE000EDF0, 0x1\n"
              "savebin list-80038000.bin 0x80038000 0x4000\nexit\n")
    crash, going = _broken_at_the_list(fake, script, 139), SimpleNamespace(stopped_by=[], ctrl_c_in=[])
    file = tmp_path / "old.bin"
    file.write_bytes(bytes(SECTOR))
    sectors = [(HP, str(file))]
    assert _only_extra_failed(crash, going, sectors, 2, 3)
    for stop in ({"stopped_by": [("e", "x")], "ctrl_c_in": []}, {"stopped_by": [], "ctrl_c_in": ["x"]}):
        assert not _only_extra_failed(crash, SimpleNamespace(**stop), sectors, 2, 3)
    # No proof that J-Link has ended: another session would be a second J-Link.
    assert not _only_extra_failed(replace(crash, returncode=255), going, sectors, 2, 3)
    # The core left the halt while J-Link read what the write needs.
    for values in ("00130003", "00130003 E000EDF0 = 01010001"):
        text = crash.stdout.replace("00130003", "").replace("E000EDF0 =", f"E000EDF0 = {values}", 1)
        assert not _only_extra_failed(replace(crash, stdout=text), going, sectors, 2, 3)
    file.write_bytes(bytes(SECTOR - 1))
    assert not _only_extra_failed(crash, going, sectors, 2, 3)


CHIP = "0x4C013477"


@pytest.mark.parametrize("case, why", [
    ("good", None), ("told to end", "the run was told to end"),
    ("ran on", "the core was not proven to be halted"),
    ("no second value", "the core was not proven to be halted"), ("other probe", Refused)])
def test_one_session_for_the_list(tmp_path, monkeypatch, case, why):
    board, ran = _board(*NOW), []

    def execute(_plan, script, *_a, **_k):
        ran.append(script)
        text, status = board.run(script)
        if case in ("ran on", "no second value"):  # after the read
            head, _, tail = text.rpartition("E000EDF0 = 00130003")
            text = f"{head}{'E000EDF0 = 01010001' if case == 'ran on' else ''}{tail}"
        return flash_cmd._Outcome(
            success=True, stdout=f"Found SW-DP with ID {CHIP}\n{text}", returncode=status)

    monkeypatch.setattr(flash_boot_list.read_session, "execute", execute)
    monkeypatch.setattr(flash_cmd, "_save_session_log", lambda *_a, **_k: {})
    ctx = SimpleNamespace(stopped_by=[], ctrl_c_in=["x"] if case == "told to end" else [],
                          sdk_root=None, sku=None)
    it = flash_boot_list.BootList(ctx, {}, {})
    it._guard = SimpleNamespace(entry_id="e", jlink_exe=None, probe=SimpleNamespace(
        tripped="another probe" if case == "other probe" else None))
    it._plan = SimpleNamespace(jlink_script="si SWD\nspeed 4000\nconnect\nh\nexit\n")
    it._folder, it._report = str(tmp_path), {"jlink": {"idCheck": {"dpidr": CHIP}}}
    if why is Refused:
        with pytest.raises(Refused, match="another probe"):
            it._read(ROW)
        return
    data, said = it._read(ROW)
    assert said == why and set(data) == (set() if why else set(ROW))
    assert len(ran) == (0 if case == "told to end" else 1)


@pytest.mark.parametrize("seen, code", [(CHIP, 0), ("0x0BE12477", 1)])
def test_another_chip_stops_the_flash(tmp_path, monkeypatch, seen, code):
    """The chip is checked before every write. It can be swapped after that check."""
    from tan.commands import flash_write_guard

    def check_id(_inputs, _ctx, _guard, _exe, _facts, report, *_a, **_k):
        report.setdefault("jlink", {})["idCheck"] = {"dpidr": CHIP}

    monkeypatch.setattr(flash_write_guard, "check_id", check_id)
    spoil = _change(CRC, ZERO, 0)
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=lambda n, script, board, text: (
        spoil(n, script, board, text) or (
            f"DPIDR: {seen}\n{text}" if re.search(r"list-\w{8}-", script) else None)))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == code
    if code:
        assert _kinds(fake) == ["read", "list"] and _records() == []
        assert _codes(out) == ["flash.session-retried", "flash.entry-failed"] or _codes(out) == [
            "flash.entry-failed"]
        assert ("Nothing was written for this entry: the connected chip reports the ID 0x0BE12477, "
                f"but this build is for {CHIP}. Check that the project is for this board"
                ) in _message(out)


def test_a_sector_that_the_write_needs_still_stops_the_flash(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW), after=lambda _n, script, _b, _t: [
        Path(path).unlink() for name, path, address, _s in parse(script)
        if name == "savebin" and address == HP] and None)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 1 and _kinds(fake) == ["read"] and _records() == []
    assert _codes(out) == ["flash.sector-read-failed"] and _block(out)["state"] == "not-read"


@pytest.mark.parametrize("text", [STOPPED_AT_HALT, NOT_HALTED + DONE])
def test_a_failed_halt_refuses_as_before(tmp_path, monkeypatch, text):
    fake = JLink(monkeypatch, board=_board(*NOW), after=lambda _n, script, _b, _t: (
        text if _kind(script) == "read" else None))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 1 and _kinds(fake) == ["read"] * 3 and _records() == []
    assert "The core did not halt in 3 tries" in _message(out)
    assert all("list-" in s for s in fake.scripts) and _block(out)["state"] == "not-read"


def test_a_core_that_runs_after_the_reads_refuses_as_before(tmp_path, monkeypatch):
    """The last value of every check. The first one could be the list, so there is one check more."""
    def after(_n, script, _board, text):
        head, _, tail = text.rpartition("E000EDF0 = 00130003")
        return f"{head}E000EDF0 = 01010001{tail}" if _kind(script) == "read" else None

    fake = JLink(monkeypatch, board=_board(*NOW), after=after)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 1 and _kinds(fake) == ["read"] * 4 and _records() == []
    assert ["list-" in s for s in fake.scripts] == [True, False, False, False]
    assert "The core did not halt in 3 tries" in _message(out)


def test_a_core_that_runs_after_the_old_data_refuses_as_before(tmp_path, monkeypatch):
    def after(_n, script, _board, text):
        head, first, tail = text.partition("E000EDF0 = 00130003")
        return head + first + tail.replace("00130003", "01010001") if _kind(script) == "read" else None

    fake = JLink(monkeypatch, board=_board(*NOW), after=after)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 1 and _kinds(fake) == ["read"] * 3 and all("list-" in s for s in fake.scripts)


@pytest.mark.parametrize("answer, reason", [
    (CRASHED, "J-Link crashed two times"),
    (flash_cmd._Outcome(success=True, stdout=NOT_HALTED + DONE, returncode=0),
     "the core was not proven to be halted"),
])
def test_a_second_read_that_fails_does_not_stop_the_flash(tmp_path, monkeypatch, answer, reason):
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_change(CRC, ZERO, 0))
    seen = _spawns(monkeypatch, fake, lambda kind, _n, _s: answer if kind == "list" else None)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and seen[-3:] == FULL[1:] and _records()[0].state == "done"
    assert (_block(out)["state"], _block(out)["reason"]) == ("unreadable", reason)


def test_a_second_read_that_may_still_run_stops_the_flash(tmp_path, monkeypatch):
    """Then a write would be a second J-Link on the same probe."""
    fake = JLink(monkeypatch, board=_board(*NOW), after=_change(CRC, ZERO, 0))
    seen = _spawns(monkeypatch, fake, lambda kind, _n, _s: flash_cmd._Outcome(
        success=False, stdout="S/N: 1\n", returncode=255) if kind == "list" else None)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 1 and seen == ["read", "list"] and _records() == []
    assert "The boot list read did not finish, so tan wrote nothing" in _message(out)


def test_an_error_in_tan_itself_does_not_stop_the_flash(tmp_path, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("broken")

    monkeypatch.setattr(flash_boot_list.core, "decode", broken)
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _kinds(fake) == FULL and _block(out)["state"] == "unreadable"
    assert "RuntimeError: broken" in _block(out)["reason"]


# ── the second round ────────────────────────────────────────────────────────


def test_a_list_that_changes_before_the_write_is_decided_again(tmp_path, monkeypatch):
    """The check of the old data in the write session fails, because the new list lies in one of the
    sectors that the write keeps. The second round reads the list again."""
    other = _board(DEVICE, M55_HP)

    def before(n, _script, board):
        if n == 1:
            for base in ROW:
                board.sectors[base] = bytearray(other.sectors[base])

    fake = JLink(monkeypatch, board=_board(*NOW), before=before)
    out = _run(tmp_path, monkeypatch, (DEVICE, M55_HE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == ["read", "write", *FULL]
    assert [e["name"] for e in _block(out)["entries"]] == ["DEVICE", "m55_hp"]


BESIDE = HP + 0x3000  # in the sector of the new program, which the write keeps


@pytest.mark.parametrize("bad, kinds", [
    ((), ["read", "write", *FULL]), ((0, 3), ["read", "list", "read", "write", *FULL])])
def test_the_second_round_has_no_session_for_the_list(tmp_path, monkeypatch, bad, kinds):
    """`bad`: the reads with a wrong word in the list. Another program changes its data one time,
    right before the first write session."""
    wrote = []

    def before(_n, script, board):
        if "loadbin" in script and not wrote:
            wrote.append(1)
            board.poke(BESIDE, b"log")

    fake = JLink(monkeypatch, board=_board(*NOW_2), before=before, after=_change(CRC, ZERO, *bad))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == kinds and _retries(out) == (LIST_AGAIN if bad else [])
    assert fake.board.read(BESIDE, 3) == b"log"
    assert (_block(out)["state"], _decision(out)["verdict"]) == ("ok", "nothing-lost")
    said = [line for line in out[3] if "right before the write" in line]
    if bad:
        assert "the checksum of the list is wrong" in _block(out)["secondRead"]
        assert "the read before that" in said[0]
    else:
        assert "secondRead" not in _block(out) and said == []


def test_a_program_that_writes_beside_the_new_one_during_the_extra_session(tmp_path, monkeypatch):
    """The old data is read after the sessions for the list, so its change is no failure."""
    def before(_n, script, board):
        if re.search(r"list-\w{8}-", script):
            board.poke(BESIDE, b"log")

    fake = JLink(monkeypatch, board=_board(*NOW_2), before=before, after=_change(CRC, ZERO, 0))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL] and "oldDataRetry" not in _jlink(out)
    assert fake.board.read(BESIDE, 3) == b"log"


def test_a_long_list_that_did_not_change_keeps_its_result(tmp_path, monkeypatch):
    wrote = []

    def before(_n, script, board):
        if "loadbin" in script and not wrote:
            wrote.append(1)
            board.poke(BESIDE, b"log")

    fake = JLink(monkeypatch, board=_board(*LONG), before=before)
    out = _run(tmp_path, monkeypatch, (DEVICE, INSIDE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == ["read", "list", "read", "write", *FULL]
    assert _decision(out)["verdict"] == "nothing-lost" and "secondRead" not in _block(out)
