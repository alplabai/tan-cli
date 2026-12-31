# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the M55 that a write does not halt, held through its own debug port.

READ, HOLD and RELEASE on the M55-HP, and its port without an answer, are recorded with J-Link V10.16
(`jlink_transcripts/V10.16/other-core-*.txt`). What no board has shown yet comes from `_Chip`, a small model of the
debug port that answers in the recorded form: other kinds of silence, lines without effect, the M55-HE, a reset. It
shows what the scripts do, not that the board does the same. V9.74 is not recorded."""
from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest

from tan.core import ap_access as ap
from tan.core import core_proof, dhcsr
from tan.core import other_core as oc
from tan.core.other_core import State
from tan.core.probe_plan import AEN_DTCMCR
from tan.core.ram_run import HE_AP_ADDR, HP_AP_ADDR, M55_CPUID

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"
FILES = {name: (RECORDED / "V10.16" / f"other-core-{name}.txt").read_text(encoding="utf-8")
         for name in ("read", "read-held", "hold", "release", "read-reset-mark", "read-no-answer")}
#: From one round, in this order: READ, HOLD, READ, RELEASE.
READ, HOLD, READ_HELD, RELEASE = (FILES[name] for name in ("read", "hold", "read-held", "release"))
#: The last read of TAR in READ.
TAR_AGAIN = ("J-Link>ReadAP 1\nReading AP register 1 = 0xE000EDF0 (0 read repetitions needed)\n"
             "J-Link>ReadDP 3\nReading DP register 3 = 0xE000EDF0 (0 read repetitions needed)\n")
HP = oc.Port("m55_hp", HP_AP_ADDR, 1024.0)
HE = oc.Port("m55_he", HE_AP_ADDR, 256.0)
HEAD = ("exec DisableAutoUpdateFW", "si SWD", "speed 1000")
SIZE = {"m55_hp": "DTCMCR of the M55-HP", "m55_he": "DTCMCR of the M55-HE"}


def _blocks():
    """`(what is before the first command, [each command with its answer])`"""
    first, *rest = re.split(r"(?m)^(?=J-Link>)", READ)
    return first, rest


BLOCKS = _blocks()[1]
#: The commands of `read_steps`, without the lines in front of them.
BODY = range(len(HEAD), len(BLOCKS))


def _with(at, block):
    first, rest = _blocks()
    rest[at] = block
    return first + "".join(rest)


def read(text, port=HP, code=0, stderr=""):
    return oc.judge_read(port, text, stderr, code)


# ── the recorded READ ───────────────────────────────────────────────────────

@pytest.mark.parametrize("text, steps", [
    (READ, oc.read_steps), (READ_HELD, oc.read_steps), (HOLD, oc.hold_steps), (RELEASE, oc.release_steps)],
    ids=["read", "read-held", "hold", "release"])
def test_a_recording_is_the_whole_script(text, steps):
    sent = [line.removeprefix("J-Link>") for line in text.splitlines() if line.startswith("J-Link>")]
    assert ap.script(HEAD, steps(HP)) == "\n".join(sent) + "\n"


@pytest.mark.parametrize("text, judge, state, before, after", [
    (READ, oc.judge_read, State.PROVEN, None, 0x00150000), (READ, oc.judge_held, State.FREE, None, 0x00150000),
    (HOLD, oc.judge_hold, State.HALT_TAKEN, 0x00150000, 0x00130003),
    (READ_HELD, oc.judge_read, State.PROVEN, None, 0x00130003),
    (READ_HELD, oc.judge_held, State.HELD, None, 0x00130003),
    (RELEASE, oc.judge_release, State.FREE, 0x00130003, 0x05150000)],
    ids=["read", "read free", "hold", "read-held", "read-held held", "release"])
def test_the_verdict_on_each_recording(text, judge, state, before, after):
    found = judge(HP, text, "", 0)
    assert (found.state, found.before, found.dhcsr, found.dpidr) == (state, before, after, 0x4C013477)
    assert judge(HE, text, "", 0).state is State.NOT_PROVEN  # it asked the other port
    assert judge(HP, text, "", 1).state is State.NOT_PROVEN


def test_a_recorded_read_in_other_forms():
    assert read(READ) == oc.Result(State.PROVEN, None, 0x00150000, None, 0x4C013477)
    assert read(READ, stderr="jlink-run: text of a wrapper\nTAN_JLINK_STARTS=1\n").state is State.PROVEN
    assert read(READ.replace("\n", "\r\n")).state is State.PROVEN


@pytest.mark.parametrize("name", FILES)
def test_a_recording_has_no_private_numbers(name):
    text = FILES[name]
    assert "S/N: 000000000\n" in text and "0d 00h 00m 00s" in text
    assert "Firmware: J-Link compiled" in text and "Hardware version: V0.00\n" in text
    assert not re.search(r"/home|jlink-run|USB_PATH|603\d{6}", text)


def test_the_recorded_mark_of_a_reset():
    """The first READ after a reset by J-Link of a board whose M55-HP was held. That core runs again."""
    marked = FILES["read-reset-mark"]
    assert read(marked) == oc.Result(State.PROVEN, None, 0x03150000, None, 0x4C013477)
    now = oc.judge_end(HP, marked, "", 0)
    assert now.was_reset and now.state is State.FREE
    assert read(marked.replace(TAR_AGAIN, "")).state is State.NOT_PROVEN  # not every line of the script
    found = oc.judge_held(HP, marked, "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "the core was reset")


def test_the_recorded_port_without_an_answer():
    """A board whose boot list starts no program on the M55-HP. Three looks were the same but for the uptime."""
    silent = FILES["read-no-answer"]
    sent = [line.removeprefix("J-Link>") for line in silent.splitlines() if line.startswith("J-Link>")]
    assert ap.script(HEAD, oc.read_steps(HP)) == "\n".join(sent) + "\n"
    look = read(silent)
    assert read(silent, stderr="jlink-run: text of a wrapper\nTAN_JLINK_STARTS=1\n") == look
    assert look == oc.Result(
        State.SILENT_ONCE, "nothing answered at 0x00200000", dpidr=0x4C013477, silence="failed")
    assert oc.settle([look] * 2) is None
    settled = oc.settle([look] * 3)
    assert (settled.state, settled.found) == (State.NO_ANSWER, oc.Found.SILENT)
    after = oc.judge_end(HP, silent, "", 0)
    assert not after.was_reset and oc.settle_end([after]) is None
    assert oc.settle_end([after] * 3).state is State.NO_ANSWER
    assert oc.judge_held(HP, silent, "", 0).state is State.NOT_PROVEN
    # The model fails the writes, too, and keeps the error. The verdict is the same.
    assert read(_Chip(dead=(HP.address,)).run(oc.read_steps(HP))) == look


def test_v9_74_is_still_not_recorded():
    """When it is, `FILES` must have both versions."""
    assert not list((RECORDED / "V9.74").glob("other-core-*"))


def test_unknown_lines_change_nothing():
    noisy = re.sub(r"(?m)^(J-Link>.*)$", r"\1\nNote: a line of a later version, 0x12345678", READ)
    assert read(noisy) == read(READ)
    other_words = READ.replace("Reading AP", "Got AP").replace(" (0 read repetitions needed)", ", 2 tries")
    assert read(other_words) == read(READ)
    # The words of a failure count only as J-Link's own line.
    assert read(READ.replace("J-Link>ReadAP 2\n", "J-Link>ReadAP 2\nNote: 0 errors, no line failed\n")) == read(READ)


@pytest.mark.parametrize("at", BODY, ids=lambda at: BLOCKS[at].splitlines()[0][7:])
def test_every_line_of_the_recording_counts(at):
    echo = BLOCKS[at].splitlines()[0]
    assert read(_with(at, "")).state is State.NOT_PROVEN  # not sent
    assert read(_with(at, BLOCKS[at] * 2)).state is State.NOT_PROVEN  # sent twice
    if re.search("(Read|Write)[AD]P", echo):
        word = "Reading" if "Read" in echo else "Writing"
        for said in (f"{word} failed.\n", "", BLOCKS[at].partition("\n")[2][:22] + "\n"):
            found = read(_with(at, f"{echo}\n{said}"))
            assert found.state is State.NOT_PROVEN and found.reason
        both = read(_with(at, f"{BLOCKS[at]}{word} failed.\n"))
        assert both.state is State.NOT_PROVEN


NAMES = [step.name for step in oc.read_steps(HP)]


@pytest.mark.parametrize("at", [
    at for at in BODY if re.match(r"J-Link>(Read|Write)[AD]P", BLOCKS[at])
    and not str(NAMES[at - len(HEAD)]).startswith("power")], ids=lambda at: BLOCKS[at].splitlines()[0][7:])
def test_another_number_in_one_answer_is_no_proof(at):
    """A read has two answers, which must be equal; a write must show the number that was sent."""
    wrong = re.sub(r"= 0x[0-9A-F]{8}", "= 0x00000012", BLOCKS[at])
    assert read(_with(at, wrong)).state is State.NOT_PROVEN


@pytest.mark.parametrize("status", [0x50000000, 0xF0000020, 0xF0000080, 0xF0000002, 0])
@pytest.mark.parametrize("nth", [1, 2])
def test_no_power_or_an_error_of_the_debug_port(status, nth):
    at = [i for i, block in enumerate(BLOCKS) if block.startswith("J-Link>ReadDP 1\n")][nth]
    assert read(_with(at, re.sub(r"0x[0-9A-F]{8}", f"0x{status:08X}", BLOCKS[at]))).state is State.NOT_PROVEN


def test_a_cut_output_is_no_proof_wherever_it_ends():
    ends = [n for n in range(len(READ)) if READ[:n].count("Script processing completed.") == 0]
    assert all(read(READ[:n]).state is State.NOT_PROVEN for n in ends[::7])


@pytest.mark.parametrize("text,code,stderr", [
    (READ, 1, ""), (READ, 139, ""), (READ, -9, ""), ("", 0, ""), (READ + READ, 0, ""),
    (READ + READ, 0, "TAN_JLINK_STARTS=2\n"),
    (READ, 0, "TAN_JLINK_STARTS=2\n"), (READ, 0, "TAN_JLINK_STARTS=0\n"),
    (READ.replace("J-Link>SWDSelect\n", "J-Link>SWDSelect\nExecuting connect under reset.\n"), 0, ""),
])
def test_a_session_that_did_not_run_once_to_its_end(text, code, stderr):
    assert read(text, code=code, stderr=stderr).state is State.NOT_PROVEN


def test_the_port_of_the_other_core():
    """IDR, BASE and CPUID are the same there: only DTCMCR tells."""
    he = READ.replace("0x00000059", f"0x{AEN_DTCMCR['m55_he']:08X}")
    assert read(he).state is State.NOT_PROVEN and SIZE["m55_hp"] in read(he).reason
    # The recording asked the port of the HP, so it is no proof for the HE.
    assert read(he, HE).state is State.NOT_PROVEN
    assert read(he.replace("0x00200", "0x00300"), HE).state is State.PROVEN
    assert read(READ.replace("0x00200", "0x00300"), HE).state is State.NOT_PROVEN


def test_the_sizes_come_from_the_metadata():
    for port in (HP, HE):
        assert core_proof.size_kb(AEN_DTCMCR[port.core]) == port.dtcm_kb


# ── a model of the debug port ───────────────────────────────────────────────

RESET = 1 << 25


class _Chip:
    """Two M55s behind two ports. `skip`: this line of the script has no effect at all, and J-Link's
    answer is a good one, or `Reading failed.` with `says=True`."""

    def __init__(self, select=0, csw=0x03800042, tar=0, dead=(), status=0x00150000):
        self.select, self.dead = select, dead
        self.csw = {HP.address: csw, HE.address: csw}
        self.tar = {HP.address: tar, HE.address: tar}
        self.status = {HP.address: status, HE.address: status}
        self.buffer, self.error, self.read_ok, self.wrote = 0, 0, 0x40, []
        self.halts = True
        self.reset_in_sleep = False
        #: This access to a port fails (the first one is 1), and with it all later ones.
        self.fault_at, self.accesses = None, 0
        #: DRW gives back the word that was written to it.
        self.echoes, self.written = False, None

    def _step(self, port):
        if self.csw[port] & 0x30:
            self.tar[port] += 4

    def ap(self, register, value=None):
        port, block = self.select & ~0xFFF, self.select & 0xFF0
        self.accesses += 1
        if self.accesses == self.fault_at:
            self.error = 0x20
        if self.error:
            return None  # until ABORT
        if port in self.dead or port not in self.csw:
            if port:
                self.error = 0x20
                return None
            if value is not None and register == 3:
                self.wrote.append((0, block + 4 * register, value))
            return 0  # the ROM table
        at = block + 4 * register
        if at == 0xDFC:
            return oc.IDR
        if at == 0xDF8:
            return 0xE00FF003
        if at == 0xD00:
            if value is not None:
                self.csw[port] = value & 0xFFFFFF3F | 0x00800040
            return self.csw[port]
        if at == 0xD04:
            if value is not None:
                self.tar[port] = value
            return self.tar[port]
        if at != 0xD0C:
            return 0
        address = self.tar[port]
        if value is None:
            read = {oc.CPUID: M55_CPUID, core_proof.DTCMCR: 0x59 if port == HP.address else 0x49,
                    oc.DHCSR: self.status[port]}.get(address, 0)
            if address == oc.DHCSR:
                self.status[port] &= ~RESET
            self._step(port)
            return self.written if self.echoes and self.written is not None else read
        self.wrote.append((port, address, value))
        self.written = value
        if address == oc.DHCSR and self.csw[port] & 7 == 2:
            held = 0x00130003 if self.halts else 0x01110003
            self.status[port] = held if value & 2 else 0x05150000
        self._step(port)
        return value

    def line(self, line):
        verb, *numbers = line.split()
        if verb == "Sleep":
            if self.reset_in_sleep:
                self.status[HP.address] |= RESET
            return f"Sleep({numbers[0]} ms)\n"
        if verb not in ("ReadAP", "WriteAP", "ReadDP", "WriteDP", "SWDReadDP"):
            return "\nScript processing completed.\n\n" if verb == "exit" else ""
        register, value = int(numbers[0]), int(numbers[1], 16) if len(numbers) > 1 else None
        if verb == "SWDReadDP":
            return "Read DP register 0 = 0x4C013477\n"
        if verb.endswith("AP"):
            got = self.ap(register, value)
            self.read_ok = 0x40 if value is None and got is not None else self.read_ok
            self.buffer = got if value is None and got is not None else self.buffer
        elif value is None:
            status = 0 if self.select & 0xF else 0xF0000000 | self.read_ok | self.error
            got = self.buffer if register == 3 else status
        else:
            got = value
            if register == 0:
                self.error = 0
            if register == 2:
                self.select = value
        word, what = ("Reading", "read") if value is None else ("Writing", "write")
        if got is None:
            return f"{word} failed.\n"
        shown = got if value is None else value
        return f"{word} {verb[-2:]} register {register} = 0x{shown:08X} (0 {what} repetitions needed)\n"

    def run(self, steps, skip=None, says=False):
        out = ["SEGGER J-Link Commander V10.16 (Compiled Dec 22 2026 14:34:55)\n",
               *(f"J-Link>{line}\n" for line in HEAD)]
        lost = skip if isinstance(skip, set) else {skip}
        for at, step in enumerate(steps):
            if at not in lost:
                said = self.line(step.line)
            elif says:
                said = f"{'Reading' if 'Read' in step.line else 'Writing'} failed.\n"
            else:
                sent = re.fullmatch(r"Write(.P) (\d) (\S+)", step.line)
                said = f"Writing {sent[1]} register {sent[2]} = {sent[3]}\n" if sent else ""
            out.append(f"J-Link>{step.line}\n{said}")
        return "".join(out)


def test_the_model_answers_like_the_recordings():
    """One board after the other session, as recorded."""
    chip = _Chip()
    for text, steps in ((READ, oc.read_steps), (HOLD, oc.hold_steps), (READ_HELD, oc.read_steps),
                        (RELEASE, oc.release_steps)):
        assert ap.answers(steps(HP), chip.run(steps(HP))).values == ap.answers(steps(HP), text).values


KINDS = {
    "hold": (oc.hold_steps, oc.judge_hold, State.HALT_TAKEN, [oc.HALT]),
    "release": (oc.release_steps, oc.judge_release, State.FREE, [oc.GO]),
}
RECORDING = {"hold": HOLD, "release": RELEASE}


def _chip(kind, **left):
    return _Chip(status=0x00130003 if kind != "hold" else 0x00150000, **left)


def _held(chip, port=HP):
    """What the READ after it says."""
    return oc.judge_held(port, chip.run(oc.read_steps(port)), "", 0)


def _is_halted(chip, port=HP):
    return chip.status[port.address] & 0x20000 != 0


@pytest.mark.parametrize("before", [0x01110000, 0x03150000], ids=["running", "reset before the HOLD"])
def test_a_hold_does_not_ask_what_was_before(before):
    """A reset between READ and HOLD is allowed: the READ after HOLD decides."""
    chip = _Chip(status=before)
    result = oc.judge_hold(HP, chip.run(oc.hold_steps(HP)), "", 0)
    assert (result.state, result.reason, result.before) == (State.HALT_TAKEN, None, before)
    assert _held(chip).state is State.HELD


@pytest.mark.parametrize("port", [HP, HE], ids=["hp", "he"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_good_session(kind, port):
    steps, judge, state, keys = KINDS[kind]
    chip = _chip(kind)
    found = judge(port, chip.run(steps(port)), "", 0)
    assert (found.state, found.reason, found.dpidr) == (state, None, 0x4C013477)
    assert chip.wrote == [(port.address, oc.DHCSR, key) for key in keys]
    assert found.before == (0x00150000 if kind == "hold" else 0x00130003)
    assert _held(chip, port).state is (State.HELD if kind == "hold" else State.FREE)


@pytest.mark.parametrize("kind", KINDS)
def test_the_scripts_that_write_name_no_other_register(kind):
    lines = [step.line for step in KINDS[kind][0](HP)]
    assert {line for line in lines if line.startswith("WriteAP 1")} == {"WriteAP 1 0xE000EDF0"}
    assert {line for line in lines if line.startswith("WriteDP 2")} == {
        "WriteDP 2 0x00000000", "WriteDP 2 0x00200D00"}
    assert [line for line in lines if line.startswith("WriteAP 3")] == [
        f"WriteAP 3 0x{key:08X}" for key in KINDS[kind][3]]
    reads = [step.line for step in oc.read_steps(HP)]
    assert not [line for line in reads if line.startswith("WriteAP 3")]
    allowed = re.compile(
        r"SWDSelect|SWDReadDP 0|Read[AD]P [0-3]|Write[AD]P [0-3] 0x[0-9A-F]{8}|Sleep \d+|exit")
    assert all(allowed.fullmatch(line) for line in lines + reads)


#: What a session before can have left: the port of the other core, an address step (`savebin`), bytes,
#: another block of the port, a bank of the debug port, another address.
def _left(selects, csws, tars):
    return [dict(select=s, csw=c, tar=t) for s, c, t in itertools.product(selects, csws, tars)]


LEFT = _left(
    (0, HP.address | 0xD00, HE.address | 0xD00, HE.address | 0xDF0, HP.address | 0xD10, HP.address | 0xD05),
    (0x43800042, 0x038000D2, 0x23000052, 0x23000040),
    (0, oc.CPUID, core_proof.DTCMCR, oc.DHCSR, oc.DHCSR + 4))


@pytest.mark.parametrize("says", [False, True], ids=["silent", "failed"])
@pytest.mark.parametrize("kind", KINDS)
def test_any_single_line_without_effect_writes_no_other_register(kind, says):
    steps, judge, state, keys = KINDS[kind]
    good = [(HP.address, oc.DHCSR, key) for key in keys]
    for left, skip in itertools.product(LEFT, range(len(steps(HP)))):
        chip = _chip(kind, **left)
        chip.tar[HE.address] = oc.DHCSR  # the halt check has just used that port
        text = chip.run(steps(HP), skip, says)
        assert chip.wrote in (good, []), (left, steps(HP)[skip])
        found = judge(HP, text, "", 0)
        if found.state is not State.NOT_PROVEN:
            assert found.state is state and _is_halted(chip) is (kind == "hold"), (left, steps(HP)[skip])
        if says and re.match("(Read|Write).P", steps(HP)[skip].line):
            assert found.state is State.NOT_PROVEN
        assert _held(chip).state is (State.HELD if _is_halted(chip) else State.FREE)


#: The board kit's own model has the same starts.
WORST = _left((HP.address | 0xD00, HE.address | 0xD00, 0), (0x03800042, 0x038000D2),
              (oc.DHCSR, core_proof.DTCMCR, 0))


def _elsewhere(steps, lost, says=False):
    """Where the key goes, other than to DHCSR of the HP, when the lines `lost` have no effect."""
    found = set()
    for left in WORST:
        chip = _Chip(**left)
        chip.tar[HE.address] = oc.DHCSR
        verdict = oc.judge_hold(HP, chip.run(steps, lost, says), "", 0)
        wrong = {(port, address) for port, address, _key in chip.wrote} - {(HP.address, oc.DHCSR)}
        assert verdict.state is State.NOT_PROVEN or _is_halted(chip) and not wrong, (left, lost)
        assert (_held(chip).state is State.HELD) is _is_halted(chip), (left, lost)
        found |= wrong
    return found


def test_what_two_lines_without_effect_can_do():
    """Only when both lines that select the port are lost does the key go elsewhere: to the ROM table."""
    steps = oc.hold_steps(HP)
    access = [at for at, step in enumerate(steps) if re.match("(Read|Write)[AD]P", step.line)]
    bad = {(steps[a].line, steps[b].line): places for a, b in itertools.combinations(access, 2)
           if (places := _elsewhere(steps, {a, b}))}
    assert bad == {("WriteDP 2 0x00200D00",) * 2: {(0, 0xC)}}


def test_what_three_lines_without_effect_can_do():
    """Of the lines that set something up, when J-Link says that they failed."""
    steps = oc.hold_steps(HP)
    setup = [at for at, step in enumerate(steps) if re.match("Write(DP 2|AP [01])", step.line)]
    bad = {tuple(steps[at].line for at in lost): places for lost in itertools.combinations(setup, 3)
           if (places := _elsewhere(steps, set(lost), says=True))}
    port, tar = "WriteDP 2 0x00200D00", "WriteAP 1 0xE000EDF0"
    assert bad.pop(("WriteDP 2 0x00000000", port, port)) == {(0, 0xC), (HE.address, oc.DHCSR)}
    assert bad.pop((tar,) * 3) == {(HP.address, core_proof.DTCMCR), (HP.address, 0)}
    assert bad and all(lost.count(port) == 2 and places == {(0, 0xC)} for lost, places in bad.items())


def test_a_hold_of_the_wrong_core_is_never_held():
    """Three lost lines that J-Link calls good: the port is never selected, the one of the session before
    counts, and the other core is halted. HOLD cannot see that. The READ after it does."""
    steps, chip = oc.hold_steps(HP), _Chip(status=0x01150000)  # a READ before has cleared the mark
    chip.select = HE.address | 0xD00
    lost = {at for at, step in enumerate(steps) if step.line.startswith("WriteDP 2")}
    assert len(lost) == 3
    assert oc.judge_hold(HP, chip.run(steps, lost), "", 0).state is State.HALT_TAKEN
    assert chip.wrote == [(HE.address, oc.DHCSR, oc.HALT)]
    assert _held(chip).state is State.FREE
    # The same three lines lost in the READ too: it meets the halted core, whose DTCMCR is another one.
    lost = {at for at, step in enumerate(oc.read_steps(HP)) if step.line.startswith("WriteDP 2")}
    chip.select = HE.address | 0xD00
    assert oc.judge_held(HP, chip.run(oc.read_steps(HP), lost), "", 0).state is State.NOT_PROVEN


def test_the_scripts_are_the_lines_that_the_board_test_sends():
    """The file is printed from the board kit. Another line needs another board test."""
    text = (RECORDED.parent / "other_core_scripts.txt").read_text(encoding="utf-8")
    scripts = {"READ": oc.read_steps, "HOLD": oc.hold_steps, "RELEASE": oc.release_steps}
    assert "".join(f"# {name}\n{ap.script(HEAD, steps(HP))}" for name, steps in scripts.items()) == text


def test_one_line_without_effect_in_a_read_is_never_a_proof_of_another_core():
    for left, skip in itertools.product(LEFT, range(len(oc.read_steps(HP)))):
        chip = _Chip(**left)
        chip.csw[HE.address], chip.dead = 0x43800042, (HP.address,)
        assert oc.judge_read(HP, chip.run(oc.read_steps(HP), skip), "", 0).state is not State.PROVEN
        assert chip.wrote == []


def test_a_port_without_an_answer_is_told_from_a_doubt():
    """The form of these answers is not measured yet, only `Reading failed.`."""
    text = _Chip(dead=(HP.address,)).run(oc.read_steps(HP))
    found = read(text)
    assert found.state is State.SILENT_ONCE and "0x00200000" in found.reason
    assert "not running" not in found.reason
    for silent in ("0x00000000", "0xFFFFFFFF"):
        dead = re.sub(r"(?<=[AD]P register 3 = )0x(411FD220|00000059|00150000)", silent, READ)
        assert read(dead).state is State.SILENT_ONCE
        for line in ("ReadAP 0", "WriteAP 1 0xE000ED00", "ReadDP 1"):  # one of them fails too
            assert read(_failing(dead, line)).state is State.NOT_PROVEN
        assert read(dead.replace("0xF0000040", "0xF0000060")).state is State.NOT_PROVEN
        assert read(re.sub(r"0x03800042", silent, dead)).state is State.NOT_PROVEN  # CSW, but a good IDR
    words = ("0x411FD220", "0x00000059", "0x00150000")
    for word in words:
        assert read(READ.replace(word, "0x00000000")).state is State.NOT_PROVEN
        others = "|".join(set(words) - {word})
        assert read(re.sub(others, "0x00000000", READ)).state is State.NOT_PROVEN  # only `word` answered
    assert read(text, code=1).state is State.NOT_PROVEN
    for line in ("WriteDP 2 0x00200DF0", "WriteDP 2 0x00200D00"):  # the port was not selected
        assert read(_failing(text, line)).state is State.NOT_PROVEN


def _failing(text, line):
    """`text` with a failure as the answer to every `line`."""
    word = "Reading" if line.startswith("Read") else "Writing"
    changed = re.sub(rf"(?m)^J-Link>{line}\n.*$", f"J-Link>{line}\n{word} failed.", text)
    assert changed != text
    return changed


def test_failed_reads_of_a_core_that_answers_are_not_silence():
    only_two = re.sub(r"Reading AP register 3 = 0x(411FD220|00000059) .*", "Reading failed.", READ)
    assert only_two.count("Reading failed.") == 2 and "0x00150000" in only_two
    assert read(only_two).state is State.NOT_PROVEN


def test_one_failed_access_that_blocks_the_later_ones_is_not_silence():
    """Except when it is the very first one: then one session cannot tell, and `settle` asks for more."""
    total = _Chip()
    total.run(oc.read_steps(HP))
    states = []
    for at in range(1, total.accesses + 1):
        chip = _Chip()
        chip.fault_at = at
        text = chip.run(oc.read_steps(HP))
        assert "Reading DP register 1 = 0xF0000060" in text or "= 0xF0000020" in text
        states.append(read(text).state)
    assert states[0] is State.SILENT_ONCE and set(states[1:]) == {State.NOT_PROVEN}


def test_an_answer_in_other_words_is_not_silence():
    """The debug port's buffer still shows the CPUID."""
    dead = _Chip(dead=(HP.address,)).run(oc.read_steps(HP))
    assert read(dead.replace("Reading failed.", "No luck.")).state is State.NOT_PROVEN
    assert read(dead.replace("Writing failed.", "No luck.", 1)).state is State.NOT_PROVEN
    other = re.sub(r"Reading AP register (\d) = 0x(\w+).*", r"AP\1 -> \2", READ)
    assert "DP register 3 = 0x411FD220" in other
    assert read(other).state is State.NOT_PROVEN


def test_a_port_that_is_never_selected():
    """The ROM table answers with 0. When J-Link calls the lost lines good, one session cannot tell."""
    select = {at for at, step in enumerate(oc.read_steps(HP)) if step.line.startswith("WriteDP 2 0x002")}
    assert len(select) == 2
    for says, state in ((True, State.NOT_PROVEN), (False, State.SILENT_ONCE)):
        assert read(_Chip().run(oc.read_steps(HP), select, says)).state is state


def _look(state, dpidr=0x4C013477):
    return oc.Result(state, f"because {state}", dpidr=dpidr, silence="failed")


def _silent_look(kind):
    if kind == "failed":
        return read(_Chip(dead=(HP.address,)).run(oc.read_steps(HP)))
    return read(re.sub(r"(?<=[AD]P register 3 = )0x(411FD220|00000059|00150000)", kind, READ))


@pytest.mark.parametrize("kinds", list(itertools.product(("failed", "0x00000000", "0xFFFFFFFF"), repeat=3)))
def test_three_looks_must_show_the_same_kind_of_silence(kinds):
    looks = [_silent_look(kind) for kind in kinds]
    assert [(look.state, look.silence) for look in looks] == [(State.SILENT_ONCE, kind) for kind in kinds]
    same = len(set(kinds)) == 1
    assert oc.settle(looks).state is (State.NO_ANSWER if same else State.NOT_PROVEN)


def test_two_kinds_of_silence_in_one_look_are_not_silence():
    mixed = READ.replace("0x411FD220", "0x00000000").replace("0x00000059", "0x00000000")
    assert read(mixed.replace("0x00150000", "0xFFFFFFFF")).state is State.NOT_PROVEN


@pytest.mark.parametrize("name", ["tar", "tar-dhcsr"])
def test_silence_at_another_address_is_not_silence(name):
    silent = re.sub(r"(?<=[AD]P register 3 = )0x(411FD220|00000059|00150000)", "0x00000000", READ)
    good = {"tar": "0xE000ED00", "tar-dhcsr": "0xE000EDF0"}[name]
    wrong = re.sub(rf"(Reading .P register \d = ){good}", r"\g<1>0xE000EDF4", silent)
    assert wrong != silent and read(silent).state is State.SILENT_ONCE
    assert read(wrong).state is State.NOT_PROVEN


@pytest.mark.parametrize("states,settled", [
    ("", None), ("s", None), ("n", None), ("ss", None), ("sn", None),
    ("p", State.PROVEN), ("sp", State.PROVEN), ("nnp", State.PROVEN), ("ssp", State.PROVEN),
    ("sss", State.NO_ANSWER), ("nss", State.NOT_PROVEN), ("ssn", State.NOT_PROVEN),
    ("nnn", State.NOT_PROVEN), ("nsss", State.NOT_PROVEN), ("pss", State.NOT_PROVEN)])
def test_silence_counts_when_three_looks_agree(states, settled):
    kinds = {"s": State.SILENT_ONCE, "n": State.NOT_PROVEN, "p": State.PROVEN}
    found = oc.settle([_look(kinds[one]) for one in states])
    assert (found and found.state) == settled
    if settled is State.NOT_PROVEN:
        assert found.reason in ("because not-proven", "the looks at the port do not agree")


def test_three_looks_at_different_chips_do_not_agree():
    looks = [_look(State.SILENT_ONCE), _look(State.SILENT_ONCE, 0x0BE12477), _look(State.SILENT_ONCE)]
    assert oc.settle(looks).state is State.NOT_PROVEN


def test_no_single_look_gives_a_final_state():
    for chip in (_Chip(), _Chip(dead=(HP.address,))):
        assert read(chip.run(oc.read_steps(HP))).state is not State.NO_ANSWER
    for kind, (steps, judge, _state, _keys) in KINDS.items():
        assert judge(HP, _chip(kind).run(steps(HP)), "", 0).state is not State.HELD


def test_a_core_that_does_not_halt_is_not_held_and_not_free():
    chip = _Chip()
    chip.halts = False
    found = oc.judge_hold(HP, chip.run(oc.hold_steps(HP)), "", 0)
    assert found.state is State.NOT_PROVEN and "0x01110003" in found.reason
    assert _held(chip).state is State.NOT_PROVEN


@pytest.mark.parametrize("kind", KINDS)
def test_the_written_word_is_no_answer_of_the_core(kind):
    """0xA05F0003 has the bits of a halted core."""
    steps, judge, _state, keys = KINDS[kind]
    chip = _chip(kind)
    chip.echoes = True
    assert dhcsr.proves_halt(oc.HALT)
    found = judge(HP, chip.run(steps(HP)), "", 0)
    assert found.state is State.NOT_PROVEN and f"0x{keys[0]:08X}" in found.reason


def test_a_core_that_was_halted_only_at_the_end_is_no_good_hold():
    at = [step.name for step in oc.hold_steps(HP)].index("at-once")
    blocks = re.split(r"(?m)^(?=J-Link>)", HOLD)
    for i in (at, at + 1):
        blocks[i - len(oc.hold_steps(HP))] = blocks[i - len(oc.hold_steps(HP))].replace("0x00130003", "0x01110003")
    assert "".join(blocks).count("0x01110003") == 2 and "".join(blocks).count("0x00130003") == 2
    assert oc.judge_hold(HP, "".join(blocks), "", 0).state is State.NOT_PROVEN


def test_only_bits_that_dhcsr_has():
    """Every value in tan's recordings passes, but for the two that no core gives."""
    assert not any(map(dhcsr.is_real, (None, 0, 0xFFFFFFFF, 0xDDFFFFFF, oc.HALT, oc.GO, 0x00130013, 0x08130003)))
    for bit in (*range(16, 27), 6, 5, 3, 2, 1, 0):
        assert dhcsr.is_real(1 << bit)
    texts = [path.read_text(encoding="utf-8") for path in RECORDED.parent.rglob("*.txt")]
    words = {word for text in texts for word in dhcsr.samples(text)}
    assert 0x00130003 in words and 0x04190001 in words and len(words) > 10
    assert {word for word in words if not dhcsr.is_real(word)} <= {0, 0xFFFFFFFF}
    for word in (0x03150000, 0x01130003, 0x01110000, 0x00150000):  # read through the port, or with OpenOCD
        assert dhcsr.is_real(word)


def test_the_word_of_dtcmcr_is_no_dhcsr():
    he = READ.replace("0x00200", "0x00300").replace("0x00000059", "0x00000049")
    assert dhcsr.is_real(0x49)
    assert read(he, HE).state is State.PROVEN
    assert read(he.replace("0x00150000", "0x00000049"), HE).state is State.NOT_PROVEN


def test_a_reset_after_the_hold_is_seen():
    chip = _Chip()
    chip.reset_in_sleep = True
    found = oc.judge_hold(HP, chip.run(oc.hold_steps(HP)), "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "the core was reset")
    for status in (0x02130003, 0x03150000):  # held or not
        chip = _Chip(status=status)
        assert (_held(chip).state, _held(_Chip(status=status)).reason) == (
            State.NOT_PROVEN, "the core was reset")
        assert _held(chip).state is not State.NOT_PROVEN  # the read has cleared the mark: never repeat it


@pytest.mark.parametrize("status,state", [
    (0x00130003, State.HELD), (0x01150000, State.FREE), (0x00110001, State.FREE),
    (0x00110003, State.NOT_PROVEN), (0x00000000, State.NOT_PROVEN), (0xFFFFFFFF, State.NOT_PROVEN)])
def test_the_read_after_a_hold_names_the_state_of_the_core(status, state):
    found = _held(_Chip(status=status))
    assert found.state is state and (found.reason is None) is (state is State.HELD)


def test_a_port_that_does_not_answer_after_a_hold_stops_the_write():
    chip = _Chip(dead=(HP.address,), status=0x00130003)
    assert _held(chip).state is State.NOT_PROVEN and "nothing answered" in _held(chip).reason
    held = _Chip(status=0x00130003).run(oc.read_steps(HP))
    assert oc.judge_held(HP, held, "", 1).state is State.NOT_PROVEN
    assert oc.judge_held(HE, held, "", 0).state is State.NOT_PROVEN


@pytest.mark.parametrize("before,after,state", [
    (0x00130003, 0x01110000, State.FREE), (0x00130003, 0x01110001, State.NOT_PROVEN),
    (0x00130003, 0x00130003, State.NOT_PROVEN), (0x01110000, 0x01110000, State.NOT_PROVEN),
    (0x01110001, 0x01110000, State.NOT_PROVEN)])
def test_a_release_needs_a_held_core_and_no_debug_after_it(before, after, state):
    assert RELEASE.count("= 0x00130003") == RELEASE.count("= 0x05150000") == 2
    text = RELEASE.replace("= 0x00130003", f"= 0x{before:08X}").replace("= 0x05150000", f"= 0x{after:08X}")
    found = oc.judge_release(HP, text, "", 0)
    if before == after == 0x01110000:
        assert "not held before" in found.reason
    assert found.state is state


def test_another_last_address_in_a_read_is_no_proof():
    wrong = READ.replace(TAR_AGAIN, TAR_AGAIN.replace("0xE000EDF0", "0xE000EDF4"))
    assert read(wrong).state is State.NOT_PROVEN and "TAR is 0xE000EDF4" in read(wrong).reason


@pytest.mark.parametrize("kind", KINDS)
def test_another_address_in_tar_is_no_proof(kind):
    _steps, judge, _state, _keys = KINDS[kind]
    wrong = re.sub(r"(Reading .P register \d = )0xE000EDF0", r"\g<1>0xE000EDF4", RECORDING[kind])
    found = judge(HP, wrong, "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "TAR is 0xE000EDF4")


@pytest.mark.parametrize("name", ["before", "at-once", "dhcsr"])
@pytest.mark.parametrize("said", ["0x00000000", "0xFFFFFFFF"])
def test_a_dhcsr_without_a_core_is_neither_free_nor_held(name, said):
    for kind, (steps, judge, _state, _keys) in KINDS.items():
        names = [step.name for step in steps(HP)]
        blocks = re.split(r"(?m)^(?=J-Link>)", RECORDING[kind])
        for at, known in enumerate(names, start=len(blocks) - len(names)):
            if known == name:
                blocks[at] = re.sub(r"= 0x[0-9A-F]{8}", f"= {said}", blocks[at])
        if name in names:
            assert judge(HP, "".join(blocks), "", 0).state is State.NOT_PROVEN


def test_the_buffer_after_a_failed_read_does_not_count():
    old = READ.replace("Reading AP register 3 = 0x411FD220 (0 read repetitions needed)", "Reading failed.")
    found = ap.answers(oc.read_steps(HP), old)
    assert found.values["cpuid"] == (None, None) and found.failed == ("cpuid",)
    assert not found.silent("cpuid") and not found.unreadable
    assert read(old).state is State.NOT_PROVEN  # DTCMCR has answered


@pytest.mark.parametrize("kind", KINDS)
def test_an_address_step_in_csw_is_no_proof(kind):
    _steps, judge, _state, _keys = KINDS[kind]
    text = re.sub(r"(Reading .P register \d = )0x03800042", r"\g<1>0x038000D2", RECORDING[kind])
    found = judge(HP, text, "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "CSW is 0x038000D2")


def test_two_answers_that_differ_have_no_value():
    text = READ.replace("DP register 3 = 0x34770008", "DP register 3 = 0x00000012")
    found = ap.answers(oc.read_steps(HP), text)
    assert found.values["idr"] == (oc.IDR, 0x12) and found.value("idr") is None and not found.silent("idr")


def test_a_release_that_did_nothing_is_not_free():
    steps = oc.release_steps(HP)
    skip = [step.line for step in steps].index(f"WriteAP 3 0x{oc.GO:08X}")
    chip = _chip("release")
    assert oc.judge_release(HP, chip.run(steps, skip), "", 0).state is State.NOT_PROVEN
    assert _held(chip).state is State.HELD
