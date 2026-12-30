# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the M55 that a write does not halt, held through its own debug port.

READ is recorded with J-Link V10.16 (`jlink_transcripts/V10.16/other-core-read.txt`). HOLD, CHECK, RELEASE
and V9.74 are not recorded yet: their answers here come from `_Chip`, a small model of the debug port that
answers in the recorded form. It shows what the scripts do, not that the board does the same."""
from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest

from tan.core import ap_access as ap
from tan.core import core_proof
from tan.core import other_core as oc
from tan.core.other_core import State
from tan.core.probe_plan import AEN_DTCMCR
from tan.core.ram_run import HE_AP_ADDR, HP_AP_ADDR, M55_CPUID

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"
READ = (RECORDED / "V10.16" / "other-core-read.txt").read_text(encoding="utf-8")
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

def test_the_recorded_session_is_the_script_and_proves_the_core():
    sent = [block.splitlines()[0].removeprefix("J-Link>") for block in BLOCKS]
    assert ap.script(HEAD, oc.read_steps(HP)) == "\n".join(sent) + "\n"
    assert read(READ) == oc.Result(State.PROVEN, None, 0x03150000, None, 0x4C013477)
    assert read(READ, stderr="jlink-run: text of a wrapper\nTAN_JLINK_STARTS=1\n").state is State.PROVEN
    assert read(READ.replace("\n", "\r\n")).state is State.PROVEN


def test_the_recording_has_no_private_numbers():
    assert "S/N: 000000000\n" in READ and "0d 00h 00m 00s" in READ
    assert not re.search(r"/home|jlink-run|USB_PATH|603\d{6}", READ)


def test_v974_is_not_recorded_yet():
    """When it is, `test_the_recorded_session...` must run with it too."""
    assert not (RECORDED / "V9.74" / "other-core-read.txt").exists()


def test_unknown_lines_change_nothing():
    noisy = re.sub(r"(?m)^(J-Link>.*)$", r"\1\nNote: a line of a later version, 0x12345678", READ)
    assert read(noisy) == read(READ)
    other_words = READ.replace("Reading AP", "Got AP").replace(" (0 read repetitions needed)", ", 2 tries")
    assert read(other_words) == read(READ)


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

    def __init__(self, select=0, csw=0x43800042, tar=0, dead=(), status=0x03150000):
        self.select, self.dead = select, dead
        self.csw = {HP.address: csw, HE.address: csw}
        self.tar = {HP.address: tar, HE.address: tar}
        self.status = {HP.address: status, HE.address: status}
        self.buffer, self.error, self.read_ok, self.wrote = 0, 0, 0, []
        self.halts = True
        self.reset_in_sleep = False

    def _step(self, port):
        if self.csw[port] & 0x30:
            self.tar[port] += 4

    def ap(self, register, value=None):
        port, block = self.select & ~0xFFF, self.select & 0xFF0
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
            return read
        self.wrote.append((port, address, value))
        if address == oc.DHCSR and self.csw[port] & 7 == 2:
            held = 0x00030003 if self.halts else 0x00010003
            self.status[port] = 0x01100000 | (held if value & 2 else 0x00010000)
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


def test_the_model_answers_like_the_recording():
    model = _Chip().run(oc.read_steps(HP))
    assert ap.answers(oc.read_steps(HP), model).values == ap.answers(oc.read_steps(HP), READ).values


KINDS = {
    "hold": (oc.hold_steps, oc.judge_hold, State.HELD, [oc.HALT]),
    "check": (oc.check_steps, oc.judge_check, State.HELD, []),
    "release": (oc.release_steps, oc.judge_release, State.FREE, [oc.GO]),
}


def _chip(kind, **left):
    return _Chip(status=0x00130003 if kind != "hold" else 0x03150000, **left)


@pytest.mark.parametrize("port", [HP, HE], ids=["hp", "he"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_good_session(kind, port):
    steps, judge, state, keys = KINDS[kind]
    chip = _chip(kind)
    found = judge(port, chip.run(steps(port)), "", 0)
    assert (found.state, found.reason, found.dpidr) == (state, None, 0x4C013477)
    assert chip.wrote == [(port.address, oc.DHCSR, key) for key in keys]
    assert found.before == (0x03150000 if kind == "hold" else 0x00130003)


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
        held = chip.status[HP.address] & 0x20000 != 0
        if found.state is not State.NOT_PROVEN:
            assert (found.state is State.HELD) is held, (left, steps(HP)[skip])
        if says and re.match("(Read|Write).P", steps(HP)[skip].line):
            assert found.state is State.NOT_PROVEN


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
        held = chip.status[HP.address] & 0x20000 != 0
        assert verdict.state is not State.HELD or held and not wrong, (left, lost)
        assert verdict.state is not State.FREE or not held, (left, lost)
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


def test_the_one_wrong_verdict_needs_three_lines_that_j_link_calls_good():
    """The port is never selected, but J-Link reports success: the port of the session before counts, and
    the other core is halted. A CHECK in a session of its own sees that this core runs."""
    steps, chip = oc.hold_steps(HP), _Chip(select=HE.address | 0xD00)
    lost = {at for at, step in enumerate(steps) if step.line.startswith("WriteDP 2")}
    assert len(lost) == 3
    assert oc.judge_hold(HP, chip.run(steps, lost), "", 0).state is State.HELD
    assert chip.wrote == [(HE.address, oc.DHCSR, oc.HALT)]
    assert oc.judge_check(HP, chip.run(oc.check_steps(HP)), "", 0).state is not State.HELD


def test_the_scripts_are_the_lines_that_the_board_test_sends():
    """The file is printed from the board kit. Another line needs another board test."""
    text = (RECORDED.parent / "other_core_scripts.txt").read_text(encoding="utf-8")
    scripts = {"HOLD": oc.hold_steps, "CHECK": oc.check_steps, "RELEASE": oc.release_steps}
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
    assert found.state is State.NO_ANSWER and "0x00200000" in found.reason
    assert "not running" not in found.reason
    for silent in ("0x00000000", "0xFFFFFFFF"):
        dead = re.sub(r"(?<=[AD]P register 3 = )0x(411FD220|00000059|03150000)", silent, READ)
        assert read(dead).state is State.NO_ANSWER
    assert read(READ.replace("0x411FD220", "0x00000000")).state is State.NOT_PROVEN  # DTCMCR answered
    assert read(text, code=1).state is State.NOT_PROVEN


def test_a_core_that_does_not_halt_is_not_held_and_not_free():
    chip = _Chip()
    chip.halts = False
    found = oc.judge_hold(HP, chip.run(oc.hold_steps(HP)), "", 0)
    assert found.state is State.NOT_PROVEN and found.reason == "DHCSR is 0x01110003"


def test_a_reset_after_the_hold_is_seen():
    chip = _Chip()
    chip.reset_in_sleep = True
    found = oc.judge_hold(HP, chip.run(oc.hold_steps(HP)), "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "the core was reset")
    chip = _Chip(status=0x02130003)
    found = oc.judge_check(HP, chip.run(oc.check_steps(HP)), "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "the core was reset")


@pytest.mark.parametrize("status,state", [
    (0x00130003, State.HELD), (0x01150000, State.FREE), (0x00110001, State.FREE),
    (0x00110003, State.NOT_PROVEN), (0x00000000, State.NOT_PROVEN), (0xFFFFFFFF, State.NOT_PROVEN)])
def test_the_check_names_the_state_of_the_core(status, state):
    chip = _Chip(status=status)
    found = oc.judge_check(HP, chip.run(oc.check_steps(HP)), "", 0)
    assert found.state is state and (found.reason is None) is (state is State.HELD)


@pytest.mark.parametrize("kind", KINDS)
def test_another_address_in_tar_is_no_proof(kind):
    steps, judge, _state, _keys = KINDS[kind]
    text = _chip(kind).run(steps(HP))
    wrong = re.sub(r"(Reading .P register \d = )0xE000EDF0", r"\g<1>0xE000EDF4", text)
    found = judge(HP, wrong, "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "TAR is 0xE000EDF4")


@pytest.mark.parametrize("name", ["before", "at-once", "dhcsr"])
@pytest.mark.parametrize("said", ["0x00000000", "0xFFFFFFFF"])
def test_a_dhcsr_without_a_core_is_neither_free_nor_held(name, said):
    for steps, judge, _state, _keys in KINDS.values():
        names = [step.name for step in steps(HP)]
        blocks = re.split(r"(?m)^(?=J-Link>)", _Chip(status=0x00130003).run(steps(HP)))
        for at, known in enumerate(names, start=len(blocks) - len(names)):
            if known == name:
                blocks[at] = re.sub(r"= 0x[0-9A-F]{8}", f"= {said}", blocks[at])
        if name in names:
            assert judge(HP, "".join(blocks), "", 0).state is State.NOT_PROVEN


def test_the_buffer_after_a_failed_read_does_not_count():
    old = READ.replace("Reading AP register 3 = 0x411FD220 (0 read repetitions needed)", "Reading failed.")
    found = ap.answers(oc.read_steps(HP), old)
    assert found.values["cpuid"] == (None, None) and found.silent("cpuid")
    assert read(old).state is State.NOT_PROVEN  # DTCMCR has answered


@pytest.mark.parametrize("kind", KINDS)
def test_an_address_step_in_csw_is_no_proof(kind):
    steps, judge, _state, _keys = KINDS[kind]
    text = re.sub(r"(Reading .P register \d = )0x03800042", r"\g<1>0x038000D2", _chip(kind).run(steps(HP)))
    found = judge(HP, text, "", 0)
    assert (found.state, found.reason) == (State.NOT_PROVEN, "CSW is 0x038000D2")


def test_two_answers_that_differ_have_no_value():
    text = READ.replace("DP register 3 = 0x34770008", "DP register 3 = 0x00000012")
    found = ap.answers(oc.read_steps(HP), text)
    assert found.values["idr"] == (oc.IDR, 0x12) and found.value("idr") is None and not found.silent("idr")


def test_a_release_that_did_nothing_says_held():
    steps = oc.release_steps(HP)
    skip = [step.line for step in steps].index(f"WriteAP 3 0x{oc.GO:08X}")
    chip = _chip("release")
    assert oc.judge_release(HP, chip.run(steps, skip), "", 0).state is State.HELD
