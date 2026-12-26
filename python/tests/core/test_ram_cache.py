# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1698: the caches are in their reset state before a `tan flash --ram` load."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tan.core import ram_cache, ram_load_check, ram_run, ram_start
from tests.core.ram_cache_transcripts import GEOMETRY, WRITES, ccr, with_caches
from tests.core.ram_start_transcripts import with_checks, with_halt

RECORDED = Path(__file__).parents[1] / "fixtures" / "jlink_transcripts"
IMAGE = ram_run.RamImage(0x0, 0x6ED8, 0x20009320, 0x6ED9, 64, None, reset_caches=True)


def recorded(version, name="flash-ram"):
    return (RECORDED / version / f"{name}.txt").read_text(encoding="utf-8")


#: A recorded load session with the lines that the script has today.
SESSION = with_caches(with_checks(recorded("V10.16"), 0x6ED8))


def script(image=IMAGE):
    return ram_run.load_script(["connect"], "/t/i.bin", image).splitlines()


# ── what is sent ────────────────────────────────────────────────────────────


def test_every_line_of_the_cache_once_directly_before_loadbin():
    lines = script()
    sent = re.findall(r"^J-Link>(.*)$", WRITES, re.M)
    at = lines.index("w4 0xE000ED14 0x201")
    assert lines[at:at + len(sent)] == sent and len(set(sent)) == len(sent) == 1026
    assert lines[at + len(sent)] == "mem32 0xE000ED14, 0x1"
    assert lines[at + len(sent) + 1].startswith("loadbin ")
    assert lines[at - 1] == "w4 0xE000ED94 0x0"  # behind the lines that were there before


def test_the_ccr_is_read_three_times():
    lines = script()
    where = [i for i, line in enumerate(lines) if line == ram_cache.CCR_LINE]
    assert [lines[i - 1] for i in where] == ["Regs", "w4 0xE000EF50 0x0", "Regs"]
    assert lines[where[2] + 1] == ram_run.DHCSR_LINE and lines[where[2] + 2] == "go"


def test_without_the_step_the_script_is_the_old_one():
    old = script(ram_run.RamImage(0x0, 0x6ED8, 0x20009320, 0x6ED9, 64, None))
    new = [ln for ln in script() if "0xE000ED14" not in ln and "0xE000EF" not in ln]
    assert old == new


# ── the size of the cache ───────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_the_recorded_cache_is_known(version):
    assert ram_cache.known(recorded(version, "connect"))


@pytest.mark.parametrize("text", [
    "", "Cache: L1 I/D-cache present\n",
    GEOMETRY.replace("256 Sets", "128 Sets"), GEOMETRY.replace("4-Way", "2-Way"),
    GEOMETRY.replace("32 Bytes", "64 Bytes"), GEOMETRY.replace("D-Cache", "I-Cache"),
    GEOMETRY + GEOMETRY.replace("256 Sets", "128 Sets"),
])
def test_another_or_no_cache_is_not_known(text):
    assert not ram_cache.known(text)
    # The update advice is only for a session without the line.
    assert ("Update the J-Link software" in ram_cache.not_reset(text)) == ("D-Cache L1" not in text)


@pytest.mark.parametrize("version,update", [("V9.74", False), ("V10.16", False), ("V9.50", True)])
def test_no_update_advice_when_jlink_is_new_enough(version, update):
    """A crashing program can hide the line from a J-Link that knows it (tan-cli#1749)."""
    text = ram_cache.not_reset(
        f"SEGGER J-Link Commander {version} (Compiled Jan  1 2026 00:00:00)\n")
    assert ("Update the J-Link software and try again" in text) == update
    assert ("Run the command again" in text) != update
    assert text.endswith("do not trust data that the image receives by DMA.")


def test_the_warning_names_every_size_once():
    other = "D-Cache L1: 16 KB, new wording\r\n"
    text = ram_cache.not_reset(GEOMETRY + other + other)
    assert "`32 KB, 256 Sets, 32 Bytes/Line, 4-Way` and `16 KB, new wording`, and tan" in text


# ── the answers ─────────────────────────────────────────────────────────────


def test_a_good_session():
    assert ram_load_check.load_problem(SESSION, IMAGE) is None
    assert ram_load_check.cache_state(SESSION) == {
        "ccrBefore": "0x000B0201", "ccrBeforeLoad": "0x00000201", "ccrBeforeStart": "0x00000201"}


LINE = "J-Link>w4 0xE000EF74 0x80000FE0\nWriting 80000FE0 -> E000EF74\n"


@pytest.mark.parametrize("answer", [
    "", LINE.splitlines()[0] + "\n", LINE.replace("Writing 80000FE0", "Writing 80000FC0"),
    LINE.replace("Writing 80000FE0 -> E000EF74", "Could not write memory."),
])
def test_a_missing_or_failed_write_in_the_middle_is_seen(answer):
    assert SESSION.count(LINE) == 1
    problem = ram_load_check.load_problem(SESSION.replace(LINE, answer), IMAGE)
    assert "`w4 0xE000EF74 0x80000FE0`" in problem


@pytest.mark.parametrize("kw,said", [
    ({"load": 0x000B0201}, "is 0x000B0201 and not 0x00000201 before the load"),
    ({"load": None}, "could not be read before the load"),
    ({"start": 0x00010201}, "is 0x00010201 and not 0x00000201 before the start"),
    ({"start": None}, "could not be read before the start"),
])
def test_a_ccr_that_does_not_read_back_as_reset(kw, said):
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), **kw)
    assert ram_load_check.load_problem(session, IMAGE) == (
        f"the caches were not reset: CCR (0xE000ED14) {said}. Run `tan reset`, then try again")


def test_an_unread_ccr_after_the_halt_is_only_told():
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), before=None)
    assert ram_load_check.load_problem(session, IMAGE) is None
    assert ram_load_check.cache_state(session)["ccrBefore"] is None


def test_a_session_that_stopped_early():
    """`-ExitOnError 1` ends J-Link at a write that failed: nothing behind it is missing."""
    cut = SESSION.partition(LINE)[0]
    assert ram_load_check.takeover_problem(cut, IMAGE, missing_is_problem=False) is None
    assert ram_load_check.cache_state(cut) == {
        "ccrBefore": "0x000B0201", "ccrBeforeLoad": None, "ccrBeforeStart": None}
    failed = cut + LINE.splitlines()[0] + "\nCould not write memory.\n"
    assert "`w4 0xE000EF74 0x80000FE0`: Could not write memory." in ram_load_check.takeover_problem(
        failed, IMAGE, missing_is_problem=False)


def test_the_transcript_is_split_once(monkeypatch):
    """Not once per line: there are over 1000 of them."""
    calls, split = [], ram_load_check._answers
    monkeypatch.setattr(ram_load_check, "_answers", lambda text: calls.append(1) or split(text))
    monkeypatch.setattr(ram_load_check, "_window", None)
    assert ram_load_check.takeover_problem(SESSION, IMAGE) is None and len(calls) == 1


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_a_recorded_load_with_the_cache_reset(version):
    out = with_halt(recorded(version, "ram-start-caches"))
    image = ram_run.RamImage(0x0, 0x1A2C, 0x20006718, 0x1A2D, 58372, None, reset_caches=True)
    assert ram_cache.known(out)
    assert ram_load_check.load_problem(out, image) is None
    assert ram_start.read_start(out) == ram_start.Start(None, "running")
    assert ram_load_check.cache_state(out) == {
        "ccrBefore": "0x00030611", "ccrBeforeLoad": "0x00000201", "ccrBeforeStart": "0x00000201"}
    # What was tested on the board is what tan sends today, but for the read of DHCSR after `halt`
    # (tan-cli#1743), and what the made-up sessions show.
    sent = re.findall(r"^J-Link>(.*?)\s*$", out, re.M)
    wanted = ram_run.load_script(["connect"], "image.bin", image).splitlines()
    assert sent[sent.index("connect"):] == wanted
    assert out.count(WRITES + ccr(0x201) + "J-Link>loadbin ") == 1
    lost = out.replace(LINE, "")
    assert lost != out and "`w4 0xE000EF74 0x80000FE0`" in ram_load_check.load_problem(lost, image)


def test_a_reading_belongs_to_its_place():
    """A value of another place never stands in for one that is missing."""
    lone = "J-Link>loadbin x 0x0, noreset\nO.K.\n" + ccr(0x201)
    assert ram_load_check.cache_state(lone) == {
        "ccrBefore": None, "ccrBeforeLoad": None, "ccrBeforeStart": "0x00000201"}
