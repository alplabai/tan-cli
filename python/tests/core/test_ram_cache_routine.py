# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1750: the routine that empties the caches, run word by word in a small interpreter.

It knows only the instructions of the routine and stops at every other one. The model of the cache
follows the Arm Cortex-M55 TRM: `DCCISW` empties one line, `DCADCRR` shows the tag that `DCADCLR`
names, and with MSCR.DCACTIVE = 0 both do nothing."""
from __future__ import annotations

import pytest

from tan.core import ram_cache
from tan.core import ram_cache_routine as routine

CCSIDR, MSCR = 0xF01FE019, 0x00003002
DCCISW, ICIALLU, CSSELR = 0xE000EF74, 0xE000EF50, 0xE000ED84
ALL = {way << 30 | index << 5 for way in range(4) for index in range(256)}


class Core:
    def __init__(self, valid=(), mscr=MSCR, ccsidr=CCSIDR):
        self.regs, self.pc = [0xDEAD0000 + n for n in range(16)], routine.ENTRY
        self.carry = self.negative = self.zero = False
        #: the word at `RESULT`, as the script wrote it
        self.word = 0
        self.valid, self.mscr, self.ccsidr, self.tag = set(valid), mscr, ccsidr, None
        #: every store and barrier, in order
        self.log: list[tuple] = []

    def half(self, at):
        return int.from_bytes(routine.IMAGE[at:at + 2], "little")

    def read(self, at):
        if at < len(routine.IMAGE):
            return int.from_bytes(routine.IMAGE[at:at + 4], "little")
        active = self.mscr & 0x1000
        return {0xE001E000: self.mscr, 0xE000ED80: self.ccsidr,
                0xE001E200: 0x00C12345 if active and self.tag in self.valid else 0x00812345 * bool(active),
                }[at]

    def write(self, at, value):
        self.log.append((at, value))
        if at == DCCISW and self.mscr & 0x1000:
            self.valid.discard(value)
        elif at == 0xE001E210:
            self.tag = value
        elif at == routine.RESULT:
            self.word = value
        else:
            assert at in (DCCISW, ICIALLU, CSSELR), hex(at)

    def compare(self, one, two):
        self.carry, value = one >= two, one - two & 0xFFFFFFFF
        self.negative, self.zero = bool(value >> 31), value == 0
        return value

    def step(self):
        r, one = self.regs, self.half(self.pc)
        two, here = self.half(self.pc + 2), self.pc
        self.pc += 4 if one >> 11 in (0x1D, 0x1E, 0x1F) else 2
        if one >> 11 == 0x09:  # ldr rt, [pc, #imm]
            r[one >> 8 & 7] = self.read((here + 4 & ~3) + (one & 0xFF) * 4)
        elif one >> 11 == 0x04:  # movs rd, #imm
            r[one >> 8 & 7] = one & 0xFF
        elif one >> 11 == 0x07:  # subs rd, #imm
            r[one >> 8 & 7] = self.compare(r[one >> 8 & 7], one & 0xFF)
        elif one >> 11 == 0x0C:  # str rt, [rn, #imm]
            self.write(r[one >> 3 & 7] + (one >> 6 & 0x1F) * 4, r[one & 7])
        elif one >> 11 == 0x14:  # adr rd, label
            r[one >> 8 & 7] = (here + 4 & ~3) + (one & 0xFF) * 4
        elif one >> 6 == 0x10A:  # cmp rn, rm
            self.compare(r[one & 7], r[one >> 3 & 7])
        elif one >> 8 == 0xB9:  # cbnz rn, label
            if r[one & 7]:
                self.pc = here + 4 + (one >> 3 & 0x1F) * 2
        elif one >> 8 == 0xD1:  # bne
            if not self.zero:
                self.pc = here + 4 + ((one & 0xFF ^ 0x80) - 0x80) * 2
        elif (one, two) == (0xF404, 0x310C):  # and r1, r4, #0x23000
            r[1] = r[4] & 0x23000
        elif (one, two) == (0xF5B1, 0x5F40):  # cmp r1, #0x3000
            self.compare(r[1], 0x3000)
        elif (one, two) == (0xF025, 0x4170):  # bic r1, r5, #0xF0000000
            r[1] = r[5] & 0x0FFFFFFF
        elif one >> 11 == 0x0D:  # ldr rt, [rn, #imm]
            r[one & 7] = self.read(r[one >> 3 & 7] + (one >> 6 & 0x1F) * 4)
        elif one >> 8 == 0x46:  # mov rd, rm
            r[one & 7 | one >> 4 & 8] = r[one >> 3 & 0xF]
        elif one >> 8 == 0x44:  # add rd, rm
            n = one & 7 | one >> 4 & 8
            r[n] = r[n] + r[one >> 3 & 0xF] & 0xFFFFFFFF
        elif one >> 8 in (0xD3, 0xD5):  # bcc, bpl
            if not (self.carry if one >> 8 == 0xD3 else self.negative):
                self.pc = here + 4 + ((one & 0xFF ^ 0x80) - 0x80) * 2
        elif one == 0x4770:  # bx lr
            self.pc = r[14] & ~1
        elif one == 0xF3BF:
            self.log.append(({0x8F4F: "dsb", 0x8F6F: "isb"}[two],))
        elif one >> 4 in (0xF8C, 0xF8D):  # str.w / ldr.w rt, [rn, #imm]
            at = r[one & 0xF] + (two & 0xFFF)
            if one >> 4 == 0xF8C:
                self.write(at, r[two >> 12])
            else:
                r[two >> 12] = self.read(at)
        elif one == 0xF641 and two >> 8 == 0x71:  # movw r1, #0x1Fxx
            r[1] = 0x1F00 | two & 0xFF
        elif (one, two) == (0xF111, 0x4180):  # adds r1, r1, #0x40000000
            total = r[1] + 0x40000000
            self.carry, r[1] = total >> 32 > 0, total & 0xFFFFFFFF
            self.negative = bool(r[1] >> 31)
        elif (one, two) == (0xF3C4, 0x5480):  # ubfx r4, r4, #22, #1
            r[4] = r[4] >> 22 & 1
        elif one == 0xF000 and two >> 11 == 0x1F:  # bl, forward and near
            r[14], self.pc = self.pc | 1, here + 4 + (two & 0x7FF) * 2
        else:
            raise AssertionError(f"0x{here:X}: {one:04X} {two:04X}")

    def run(self):
        for _ in range(100_000):
            if self.half(self.pc) >> 8 == 0xBE:  # bkpt
                return self
            self.step()
        raise AssertionError("the routine does not end")


def result(core):
    return {"PC": core.pc, **{f"R{n}": core.regs[n] for n in range(6)}}


@pytest.mark.parametrize("valid", [set(), {0}, {0xC0001FE0}, ALL])
def test_it_empties_every_line_and_proves_it(valid):
    core = Core(valid).run()
    assert not core.valid and core.pc == routine.END
    assert core.word == routine.DONE
    assert core.regs[:6] == [routine.DONE, core.regs[1], 0, len(valid), MSCR, CCSIDR]
    assert ram_cache._result_problem(result(core)) is None


def test_the_order_of_the_work():
    log = Core(ALL).run().log
    lines = [entry[1] for entry in log if entry[0] == DCCISW]
    assert len(lines) == 1024 and set(lines) == ALL
    first, last = log.index((DCCISW, lines[0])), log.index((DCCISW, lines[-1]))
    assert log[:3] == [(CSSELR, 0), ("dsb",), ("isb",)] and last - first == 1023
    assert log[last + 1:last + 5] == [("dsb",), (ICIALLU, 0), ("dsb",), ("isb",)]
    # Both counts look at every line, the first before the work and the second after it.
    for part in (log[3:first], log[last + 5:-2]):
        assert [entry[0] for entry in part] == [0xE001E210] * 1024
        assert {entry[1] for entry in part} == ALL
    assert log[-2:] == [(routine.RESULT, routine.DONE), ("dsb",)]  # J-Link reads it behind the barrier


def test_a_line_that_stays_is_counted():
    core = Core(ALL)
    core.write = lambda at, value, real=core.write: None if value == 0x40000020 and at == DCCISW else real(at, value)
    assert ram_cache._result_problem(result(core.run())) == (
        "the caches were not reset: 1 lines of the data cache still have data. Run `tan reset`, then "
        "try again")


@pytest.mark.parametrize("bad", [
    {"mscr": 0x2002}, {"mscr": 0x1002}, {"mscr": 0x23002}, {"ccsidr": 0xF00FE019}, {"ccsidr": 0}])
def test_the_word_stays_0_when_something_is_wrong(bad):
    """The gate before the load compares this word."""
    core = Core(ALL, **bad).run()
    assert core.word == 0 and core.regs[0] == routine.DONE and core.pc == routine.END
    assert ram_cache._result_problem(result(core)) is not None


def test_the_word_stays_0_when_a_line_stays():
    core = Core(ALL)
    core.write = lambda at, value, real=core.write: None if (at, value) == (DCCISW, 0x20) else real(at, value)
    assert core.run().regs[2] == 1 and core.word == 0


def test_a_routine_that_never_ended_has_written_nothing():
    core = Core(ALL)
    for _ in range(15_000):
        assert core.half(core.pc) >> 8 != 0xBE and core.word == 0
        core.step()


def test_a_cache_that_ignores_the_work_is_no_proof():
    """With MSCR.DCACTIVE = 0 the tags read as 0, which looks like an empty cache."""
    core = Core(ALL, mscr=0x2002).run()
    assert core.valid == ALL and core.regs[2] == 0 == core.word
    assert "they are not active (MSCR = 0x00002002)" in ram_cache._result_problem(result(core))


def test_every_exception_ends_in_the_trap():
    vectors = routine.WORDS[:16]
    assert vectors[:2] == (0, routine.ENTRY | 1) and set(vectors[2:]) == {routine.END + 2 | 1}
    trap = int.from_bytes(routine.IMAGE[routine.END + 2:routine.END + 4], "little")
    assert trap == 0xE7FE  # b .


def test_the_routine_is_as_long_as_the_image_says():
    assert len(routine.IMAGE) == 220 == routine.RESULT + 4 and routine.WORDS[-1] == 0 == routine.BASE
