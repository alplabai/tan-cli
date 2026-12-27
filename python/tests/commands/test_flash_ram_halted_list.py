# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash --ram` reads the boot list while the core runs, and while its program crashes all
the time single words of such a read can be 0. When that list is not good, tan reads it once more behind the
proven halt, and only this answer counts. The board is the one of `test_flash_ram_a32.py`; here the read of
the running core (`live`) can differ from the memory."""
from __future__ import annotations

import random
import struct
from dataclasses import replace

import pytest

from tan.commands import jlink_process, jlink_runner
from tan.commands.jlink_process import Spawned
from tests.commands import jlink_double
from tests.commands.test_flash_ram import DONE, SERIAL, _codes, _connect_banner
from tests.commands.test_flash_ram_a32 import (
    ATTACHED, BOOTLOAD, GOOD, HALT_PROOF, KERNEL, OUTSIDE, PIN, SESSIONS, STOP, STOPPED, TWO_LISTS, UNKNOWN,
    WARNED, Board, mram, run, setup, warning,
)
from tests.core.atoc_bytes import ALP_HE, DEVICE, REGION, Prog, package
from tests.core.jlink_pin import honour_pin

FOUR = (DEVICE, ALP_HE, BOOTLOAD, KERNEL, replace(BOOTLOAD, name=b"A32_TWO"),
        replace(KERNEL, name=b"A32_NEXT"))
WITH_A32 = {"one": (DEVICE, ALP_HE, BOOTLOAD), "four": FOUR}
RELEASED = " The core is no longer halted."
STILL = " The program on the board may still be halted, and `tan reset` starts it again."
REFUSED = [*TWO_LISTS[:-1], "release"]
FAILED = "ram_run[m55_he]: Nothing was loaded: the session that reads the boot list of the board failed"


class Live(Board):
    """`wrong`: the addresses of the words that a read of the running core gets as 0."""

    def __init__(self, monkeypatch, mram_bytes, wrong=(), *, both=False, **kw):
        super().__init__(monkeypatch, mram_bytes, **kw)
        bad = bytearray(mram_bytes)
        for at in wrong:
            struct.pack_into("<I", bad, at - REGION.mram_start, 0)
        self.right, self.bad, self.both = mram_bytes, bytes(bad), both

    def _spawn(self, argv, script, *a, **kw):
        halted = self.kind(script) == "bootListHalted"
        self.mram = self.right if halted and not self.both else self.bad
        return super()._spawn(argv, script, *a, **kw)


def _list(progs):
    """`(the address of its header, its bytes from there to the end)`."""
    data = package(*progs)[0]
    header, = struct.unpack_from("<I", data, len(data) - 12)
    return header, data[header - REGION.end :]


def _words(progs):
    header, data = _list(progs)
    return [header + n for n in range(0, len(data), 4) if data[n : n + 4] != bytes(4)]


def _go(tmp_path, monkeypatch, progs, wrong, name="one", **kw):
    folder = tmp_path / name
    folder.mkdir()
    setup(folder, monkeypatch)
    board = Live(monkeypatch, mram(*progs), wrong, **kw)
    return board, *run(folder)


def _refused(board, rc, entry, issues, names="BOOTLOAD"):
    assert rc == 1 and board.sessions() == REFUSED, entry["message"]
    assert [i.code for i in issues if i.severity == "error"] == [STOP] and UNKNOWN not in _codes(issues)
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"], shared["reason"]) == ("in-list", "ok", None)
    assert "loaded" not in entry["ram"] and entry["message"].endswith(RELEASED)
    assert f"({names}, normally Linux)" in entry["message"]


# ── the words that hide an A32 program ──────────────────────────────────────


#: From the header: the two words of the signature, and the type of the only A32 entry.
@pytest.mark.parametrize("progs, offsets", [
    ("one", [0x0]), ("one", [0x4]), ("one", [0x68]), ("one", [0x0, 0x68]), ("four", [0x0]), ("four", [0x4]),
    ("four", [0x0, 0x4])])
def test_a_wrong_word_does_not_hide_an_a32_program(tmp_path, monkeypatch, progs, offsets):
    progs = WITH_A32[progs]
    header, _data = _list(progs)
    board, rc, entry, issues, _l, data = _go(
        tmp_path, monkeypatch, progs, [header + n for n in offsets])
    names = ", ".join(p.name.rstrip(b"\0").decode() for p in progs[2:])
    _refused(board, rc, entry, issues, names)
    if len(progs) == 3:
        assert entry["message"] == STOPPED + RELEASED
    own = [a["session"] for a in data["connection"]["attempts"] if "before" not in a["session"]]
    assert own == ["preflight", "coreCheck", "trailer", "bootList", "haltCheck", "bootListHalted", "release"]


def test_no_wrong_word_of_the_list_leads_to_a_load(tmp_path, monkeypatch):
    """Every word on its own, and sets of them. Most still show the program, so the live read refuses."""
    progs, chance = WITH_A32["one"], random.Random(1)
    words = _words(progs)
    sets = [[at] for at in words] + [chance.sample(words, chance.randint(2, 12)) for _ in range(40)]
    again = 0
    for n, wrong in enumerate([*sets, words]):
        board, rc, entry, issues, _l, _d = _go(tmp_path, monkeypatch, progs, wrong, str(n))
        assert rc == 1 and "load" not in board.sessions() and STOP in _codes(issues), list(map(hex, wrong))
        assert board.sessions() in (SESSIONS[:-2], REFUSED)
        again += "bootListHalted" in board.sessions()
    assert again > 10


def test_a_word_that_is_0_in_both_reads_stays_a_warning(tmp_path, monkeypatch):
    progs = WITH_A32["one"]
    board, rc, entry, issues, _l, _d = _go(tmp_path, monkeypatch, progs, [_list(progs)[0]], both=True)
    assert rc == 0 and board.sessions() == TWO_LISTS and entry["ram"]["loaded"]
    assert warning(issues) == WARNED.format(  # one time, not one for each read
        OUTSIDE, "the boot list of the board is damaged")
    assert entry["ram"]["sharedMemory"]["a32"] == "unknown"


def test_a_trailer_that_does_not_fit_the_list_is_a_warning(tmp_path, monkeypatch):
    """The two reads of the trailer in the halted session differ, so its list proves nothing."""
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, GOOD, [_list((DEVICE, ALP_HE))[0]])
    spawn, crc = board._spawn, f"{REGION.end - 16:08X} = "

    def other(argv, script, *a, **kw):
        out = spawn(argv, script, *a, **kw)
        if board.kind(script) != "bootListHalted":
            return out
        head, _, tail = out.stdout.partition(crc)
        return replace(out, stdout=f"{head}{crc}00000000{tail[8:]}")

    monkeypatch.setattr(jlink_runner, "spawn", other)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == TWO_LISTS
    assert warning(issues) == WARNED.format(OUTSIDE, "the boot list of the board could not be read")
    assert entry["ram"]["sharedMemory"]["bootListState"] == "unreadable"


def test_a_clean_board_is_loaded_with_one_more_session(tmp_path, monkeypatch):
    progs = (DEVICE, ALP_HE)
    board, rc, entry, issues, _l, _d = _go(tmp_path, monkeypatch, progs, [_list(progs)[0], REGION.end - 16])
    assert rc == 0 and board.sessions() == TWO_LISTS and entry["ram"]["loaded"]
    assert not {STOP, UNKNOWN} & set(_codes(issues))  # nothing of the first answer stays
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"], shared["reason"]) == ("not-in-list", "ok", None)


def test_a_package_that_starts_below_the_row_takes_two_sessions(tmp_path, monkeypatch):
    big = Prog(b"ALP-HE", 0x43, image=b"m55 image " * 4000)
    progs = (DEVICE, big, BOOTLOAD)
    assert len(package(*progs)[0]) > REGION.end - REGION.atoc_start
    board, rc, entry, issues, _l, _d = _go(tmp_path, monkeypatch, progs, [_list(progs)[0]])
    assert rc == 1 and STOP in _codes(issues) and entry["message"].endswith(RELEASED)
    assert board.sessions() == [*TWO_LISTS[:-1], "bootListHalted", "release"]


# ── the session ─────────────────────────────────────────────────────────────


def test_the_session_halts_reads_and_leaves_the_core_halted(tmp_path, monkeypatch):
    progs = (DEVICE, ALP_HE)
    board, rc, *_ = _go(tmp_path, monkeypatch, progs, [_list(progs)[0]])
    assert rc == 0
    halt, again, load = (s.splitlines() for s in board.scripts[-3:])
    at = again.index("connect")
    assert again[: at + 1] == halt[: at + 1]  # the same probe, device and access port
    size = REGION.end - REGION.atoc_start
    assert [w.split()[0] if w.startswith("savebin") else w for w in again[at + 1 :]] == [
        "halt", "mem32 0xE000EDF0, 0x1", "exec SetRestartOnClose = 0", "savebin",
        f"mem32 0x{REGION.end - 16:X}, 0x4", "mem32 0xE000EDF0, 0x1", "exit"]
    assert again[at + 4].endswith(f" 0x{REGION.atoc_start:X} 0x{size:X}")
    # The load proves the halt itself, before its first write.
    at = load.index("halt")
    assert load[at + 1] == "mem32 0xE000EDF0, 0x1" and not any(
        ln.startswith(("w4", "WReg", "loadbin")) for ln in load[: at + 2])


def test_nothing_that_changes_the_board_can_run_in_its_place(tmp_path, monkeypatch):
    """`jlink_process` starts only what halts the core and reads, as long as this session runs."""
    header, _data = _list((DEVICE, ALP_HE))
    setup(tmp_path, monkeypatch)
    board, seen = Live(monkeypatch, GOOD, [header]), []

    def spawn(argv, script, *a, **kw):
        kind = board.kind(script)
        seen.append((kind, *(jlink_process.refused_here(other) is None for other in (
            script, script.replace("exit\n", "r\nexit\n"), None))))
        return board._spawn(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    assert run(tmp_path)[0] == 0
    assert [s[1:] for s in seen if s[0] == "bootListHalted"] == [(True, False, False)]
    assert [s[1:] for s in seen if s[0] == "load"] == [(True, True, True)]


@pytest.mark.parametrize("progs, last", [((DEVICE, ALP_HE), "ram-load"), (WITH_A32["one"], "release")])
def test_with_the_access_port_of_an_e8_and_the_real_check_of_each_script(tmp_path, monkeypatch, progs, last):
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, mram(*progs), [_list(progs)[0]])
    jlink_double.as_a_process(monkeypatch, board._spawn)
    rc, entry, _i, _l, data = run(tmp_path)
    assert rc == (0 if last == "ram-load" else 1), entry["message"]
    own = [a["session"] for a in data["connection"]["attempts"] if "before" not in a["session"]]
    assert own == ["preflight", "coreCheck", "trailer", "bootList", "haltCheck", "bootListHalted", last]
    [again] = [s for s in board.scripts if board.kind(s) == "bootListHalted"]
    lines = again.splitlines()
    assert {PIN, "exec InhibitConnectRetries = 1", "exec SetRestartOnClose = 0"} <= set(lines)
    assert any(line.startswith("savebin ") for line in lines)


HEAD = f"{honour_pin(PIN, ATTACHED)}J-Link>halt\nOK\n"
KEEP = "J-Link>exec SetRestartOnClose = 0\nOK (returned: 1)\n"


def _word(value):
    return f"J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = {value:08X}\n"


@pytest.mark.parametrize("answer, said, released", [
    (Spawned(HEAD, returncode=139), "The J-Link program crashed", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP}Could not read memory.\n", returncode=1), "", True),
    (Spawned(f"{HEAD}{_word(0x01010001)}{KEEP}{_word(0x00130003)}{DONE}", returncode=0),
     "the core was not proven halted after `halt`", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP}{_word(0x01010001)}{DONE}", returncode=0),
     "the core was not proven halted after the read (DHCSR reads 0x01010001: C_HALT, S_HALT clear)", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP}{_word(0)}{DONE}", returncode=0),
     "the core was not proven halted after the read", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP}{_word(0xFFFFFFFF)}{DONE}", returncode=0),
     "debug access did not answer", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP}{DONE}", returncode=0), "its DHCSR could not be read", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP}{_word(0x02130003)}{DONE}", returncode=0),
     "the core was reset during the read", True),
    (Spawned(f"{HEAD}{HALT_PROOF}{KEEP.replace('OK (returned: 1)', 'ERROR: Unknown command.')}"
             f"{HALT_PROOF}{DONE}", returncode=0), "J-Link answered `ERROR: Unknown command.` to", True),
    (Spawned(f"{honour_pin(PIN, ATTACHED)}Using fallback: Reset pin\nJ-Link>halt\nOK\n{HALT_PROOF}{KEEP}"
             f"{HALT_PROOF}{DONE}", returncode=0), "J-Link may have reset the board", True),
    (Spawned(f"S/N: {SERIAL.lstrip('0')}\nCould not find core in Coresight setup\n{DONE}", returncode=0),
     "it cannot connect to the core", True),
    (Spawned(f"S/N: {SERIAL.lstrip('0')}\n{_connect_banner('0x00200000')}{DONE}", returncode=0),
     "J-Link attached to the M55-HP core", False),
    (Spawned(f"S/N: {SERIAL.lstrip('0')}\nFound SW-DP with ID 0x0BE12477\n{DONE}", returncode=0), "", False),
    (Spawned(f"{ATTACHED}J-Link>halt\nOK\n{HALT_PROOF}{KEEP}{HALT_PROOF}{DONE}", returncode=0),
     "J-Link did not report that it used the access port that tan gave it", True),
], ids=["crash", "read-failed", "not-halted", "runs-after", "0-after", "no-answer-after", "cut", "core-reset",
        "keep-refused", "reset-pin", "no-core", "hp-core", "other-chip", "no-port"])
def test_a_second_read_without_proof_loads_nothing(tmp_path, monkeypatch, answer, said, released):
    setup(tmp_path, monkeypatch)
    header, _data = _list((DEVICE, ALP_HE))
    board = Live(monkeypatch, GOOD, [header])
    board.tricks["bootListHalted"] = answer
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and "load" not in board.sessions() and said in entry["message"], entry["message"]
    assert UNKNOWN not in _codes(issues) and STOP not in _codes(issues)
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", "unreadable")
    assert (board.sessions()[-1] == "release") == released, entry["message"]
    assert entry["message"].endswith(RELEASED) == released
    assert ("may still be halted" in entry["message"]) != released


@pytest.mark.parametrize("id_word, banner, ending", [
    ("", _connect_banner("0x00200000"), STILL.replace("the board", "the M55-HP core")),
    ("Found SW-DP with ID 0x0BE12477\n", "", " The program on the other board may still be halted. "
     "Switch that board off and on to start it again.")])
def test_a_second_read_on_another_core_or_board_names_both(tmp_path, monkeypatch, id_word, banner, ending):
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, GOOD, [_list((DEVICE, ALP_HE))[0]])
    board.tricks["bootListHalted"] = Spawned(
        f"S/N: {SERIAL.lstrip('0')}\n{id_word}{banner}J-Link>halt\nOK\n{HALT_PROOF}{KEEP}{HALT_PROOF}{DONE}", returncode=0)
    _rc, entry, _i, _l, _d = run(tmp_path)
    first = STILL.replace("the board", "the core that tan checked")
    assert entry["message"].endswith(first + ending), entry["message"]


def test_a_core_that_cannot_be_released_is_told(tmp_path, monkeypatch):
    progs = WITH_A32["one"]
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, mram(*progs), [_list(progs)[0]])
    board.tricks["release"] = Spawned(f"{HEAD}J-Link>go\n{HALT_PROOF}{DONE}", returncode=0)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and STOP in _codes(issues) and entry["message"] == STOPPED + STILL


def test_a_jlink_that_may_still_run_is_no_proof(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, GOOD, [_list((DEVICE, ALP_HE))[0]])
    spawn = board._spawn

    def alive(argv, script, *a, **kw):
        out = spawn(argv, script, *a, **kw)
        return replace(out, stopped=False) if board.kind(script) == "bootListHalted" else out

    monkeypatch.setattr(jlink_runner, "spawn", alive)
    rc, entry, _i, _l, _d = run(tmp_path)
    assert rc == 1 and "load" not in board.sessions()
    assert entry["message"].startswith(f"{FAILED}: A J-Link program of this command could not be stopped")
    assert entry["message"].endswith(
        STILL.replace("the board", "the core that tan checked"))


def test_ctrl_c_in_the_second_read_tells_the_state(tmp_path, monkeypatch, capsys):
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, GOOD, [_list((DEVICE, ALP_HE))[0]])
    spawn = board._spawn

    def stop(argv, script, *a, **kw):
        if board.kind(script) == "bootListHalted":
            raise KeyboardInterrupt
        return spawn(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", stop)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path)
    assert STILL.strip() in capsys.readouterr().err


def test_a_failed_halt_check_reads_no_list(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    board = Live(monkeypatch, GOOD, [_list((DEVICE, ALP_HE))[0]])
    board.tricks["halt"] = Spawned(f"{HEAD}{_word(0x01010001)}{KEEP}{DONE}", returncode=0)
    rc, _e, issues, _l, _d = run(tmp_path)
    assert rc == 1 and "bootListHalted" not in board.sessions() and UNKNOWN not in _codes(issues)
