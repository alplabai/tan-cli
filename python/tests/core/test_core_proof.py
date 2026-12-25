# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1756: the size of the DTCM says which M55 is halted. The two words are recorded with J-Link
V10.16 on an E1M-AEN803 (`jlink_transcripts/V10.16/core-size-*.txt`)."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.commands.flash_cmd import _Outcome
from tan.commands.flash_sessions import judge
from tan.commands.jlink_runner import Spawned
from tan.core import core_proof as cp
from tan.core import probe_plan as pp
from tan.core.jlink_session import Outcome

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"
HE, HP = "m55_he", "m55_hp"
BANKS = [("SRAM0", 4096.0), ("SRAM2_M55_HP_ITCM", 256.0), ("SRAM3_M55_HP_DTCM", 1024.0),
         ("SRAM4_M55_HE_ITCM", 256.0), ("SRAM5_M55_HE_DTCM", 256.0)]
SIZES = {HP: 1024.0, HE: 256.0}


def _read(name, version="V10.16"):
    return (RECORDED / version / f"{name}.txt").read_text(encoding="utf-8")


def halted(version, core):
    """The recorded halt check of `tan flash --ram`. Recorded with this read only for the HE and V10.16;
    the others are the older recording with the recorded answer of `core`."""
    if (version, core) == ("V10.16", "he"):
        return _read("core-proof-ram")
    answer = _read(f"core-size-{core}").splitlines()
    word = next(line for line in answer if line.startswith("E001E014 = "))
    return _read("halt-check", version).replace(
        "J-Link>exit", f"J-Link>{cp.READ_LINE}\n{word}\nJ-Link>exit")


def _word(value):
    return f"J-Link>{cp.READ_LINE}\nE001E014 = {value:08X} \n"


def test_the_recorded_words_are_the_two_measured_ones():
    for core, name in ((HE, "he"), (HP, "hp")):
        found = cp.proof(_read(f"core-size-{name}"), core, SIZES)
        assert found["dtcmcr"] == f"0x{pp.AEN_DTCMCR[core]:08X}" and found["state"] == "proven"
        assert cp.size_kb(pp.AEN_DTCMCR[core]) == SIZES[core]


@pytest.mark.parametrize("name", ["core-proof-flash", "core-proof-ram", "halt"])
def test_the_recorded_halts_with_the_read_prove_the_core(name):
    text = _read(name)
    assert "E000EDF0 = 00130003" in text
    found = cp.proof(text, HE, SIZES)
    assert (found["state"], found["core"], found["dtcmcr"]) == ("proven", HE, "0x00000049")


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_the_core_in_the_output_of_each_version(version):
    assert cp.proof(halted(version, "he"), HE, SIZES) == {
        "state": "proven", "core": HE, "expectedCore": HE, "dtcmcr": "0x00000049", "dtcmKb": 256}
    found = cp.proof(halted(version, "hp"), HE, SIZES)
    assert found == {
        "state": "other-core", "core": HP, "expectedCore": HE, "dtcmcr": "0x00000059",
        "dtcmKb": 1024}
    assert cp.other_core(found, SIZES) == (
        "the halted core is the M55-HP and not the M55-HE (its DTCM has 1024 KB, and that of the "
        "M55-HE has 256 KB)")


@pytest.mark.parametrize("word", [0x48, 0x49, 0xFFFFFF80 | 0x49])
def test_only_the_size_bits_count(word):
    """Bit 0 is the enable bit, which software can change."""
    assert cp.proof(_word(word), HE, SIZES)["state"] == "proven"


@pytest.mark.parametrize("text", [
    "", _word(0), _word(0xFFFFFFFF), _word(0x51),  # no answer, no TCM, all ones, 512 KB
    f"J-Link>{cp.READ_LINE}\nCould not read memory.\n",
    f"J-Link>{cp.READ_LINE}\nE001E014 = 0000004\n",  # cut
    _word(0x49) + _word(0x59),  # two starts of J-Link at two cores
])
def test_everything_else_proves_nothing(text):
    found = cp.proof(text, HE, SIZES)
    assert found["state"] == "not-proven" and cp.other_core(found, SIZES) is None


@pytest.mark.parametrize("expected, sizes", [
    (None, SIZES), (HE, {}), (HE, {HE: 256.0, HP: 256.0}), (HE, {HP: 1024.0}),
])
def test_without_two_different_known_sizes_nothing_is_said_against_a_core(expected, sizes):
    for word in (0x49, 0x59):
        assert cp.proof(_word(word), expected, sizes)["state"] == "not-proven"


def test_unknown_lines_change_nothing():
    text = _word(0x59).replace("\nE001E014", "\nSome new line: 0x12345678\nE001E014")
    assert cp.proof(text + "One more\n", HP, SIZES)["state"] == "proven"


def test_the_sizes_come_from_the_banks_of_the_variant():
    assert cp.sizes(BANKS) == SIZES and cp.sizes([]) == {}
    assert [cp.size_kb(n << 3) for n in range(5)] == [None, None, None, 4, 8]


@pytest.mark.parametrize("device, core", [
    ("AE822FA0E5597LS0_M55_HE", HE), ("AE722F80F55D5_HE", HE), ("AE822FA0E5597LS0_M55_HP", HP),
    ("Cortex-M55", None), ("PART", None), (None, None),
])
def test_the_core_of_a_flash_device(device, core):
    assert cp.of_device(device) == core


def test_the_read_stays_out_of_the_window_that_can_block_the_debug_port():
    assert pp.window_refusal(cp.DTCMCR, 1) is None and cp.READ_LINE == "mem32 0xE001E014, 0x1"


FAILED = f"J-Link>connect\nJ-Link>halt\nJ-Link>{cp.READ_LINE}\nCould not read memory.\n"
END = "\nScript processing completed.\n"


@pytest.mark.parametrize("text, status, only", [
    (FAILED + END, 1, True),
    (FAILED.replace("Could not read memory.", "ERROR: new words") + END, 1, True),
    (FAILED + "J-Link>exit\n" + END, 1, True),
    (FAILED + END, 0, False),  # nothing failed
    (FAILED, 1, False),  # no end
    (FAILED + END, 139, False),
    (FAILED + END, 7, False),  # a wrapper: every start crashed
    (FAILED + END, 3221225477, False),
    ("J-Link>connect\nJ-Link>halt\nERROR: Failed to halt core\n" + END, 1, False),
    (FAILED.replace("J-Link>connect\n", "J-Link>connect\nCannot connect to target.\n") + END, 1, False),
    (FAILED + "J-Link connection lost\n" + END, 1, False),
])
def test_only_the_last_read_may_fail(text, status, only):
    assert cp.only_this_failed(Spawned(stdout=text, returncode=status)) is only


NO_PROBE = "Connecting to J-Link via USB...FAILED\n"


def _ends(version):
    """`(output, accepted)`, all with exit status 1: from the recorded halt check of `version`."""
    good = halted(version, "he")
    word = next(line for line in good.splitlines() if line.startswith("E001E014 = "))
    unread = good.replace(word, "Could not read memory.").replace("J-Link>exit\n", "")
    first = good.partition("J-Link>si SWD")[0]
    return [
        (unread, True),
        (unread.replace("Could not read memory.", "Words of a new version"), True),
        (good, False),  # the value was read: something else failed
        (good.replace("J-Link>exit\n", ""), False),
        (good.replace(word, "E001E014 = 0000"), False),
        (unread.replace("Could not read memory.\n", ""), False),  # no word about it
        (unread.replace(f"J-Link>{cp.READ_LINE}", f"ERROR: any\nJ-Link>{cp.READ_LINE}"), False),
        (unread + NO_PROBE, False), (unread + first + NO_PROBE, False),  # a wrapper: a second start
        (good + first + NO_PROBE, False), (unread + unread, False), (good + unread, False),
        (unread + "TAN_JLINK_STARTS=1\n", True), (unread + "TAN_JLINK_STARTS=2\n", False),
    ]


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_only_a_proven_failure_of_this_read_is_excused(version):
    """Also where Flow D and `--raw` judge the session."""
    for n, (text, accepted) in enumerate(_ends(version)):
        assert cp.only_this_failed(Spawned(stdout=text, returncode=1)) is accepted, n
        for success in (True, False):
            found = judge(_Outcome(success=success, stdout=text, returncode=1))
            assert (found.outcome is Outcome.OK) is (accepted and success), n


def test_the_warning_before_a_write():
    found = cp.proof(_word(0x59), HE, SIZES)
    assert cp.other_core_warning(found) == (
        "In the halt check before the write, J-Link halted the M55-HP and not the M55-HE, which the flash "
        "device names (the halted core has 1024 KB of DTCM), so a program on the M55-HE may run while "
        "J-Link writes. Check that `som.sku` in board.yaml is the connected module; if it is not, correct "
        "it, then build and flash again.")
    for other in (None, cp.proof(_word(0x49), HE, SIZES), cp.proof("", HE, SIZES)):
        assert cp.other_core_warning(other) is None
