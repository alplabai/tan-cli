# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the one reader of J-Link Commander's text. The same facts must come out of
the transcripts of every J-Link version."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tan.core import jlink_output as jo
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER, POST_TARGET_CRASH, PRE_TARGET_CRASH,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HALT = (FIXTURES / "jlink_halt_m55_he_v974.txt").read_text(encoding="utf-8")
#: The answer to the DP-level read, as recorded with V9.74 (tan-cli#1606).
DP_READ = ("J-Link>SWDSelect\nSelect SWD by sending SWD switching sequence.\n"
           "J-Link>SWDReadDP 0\nRead DP register 0 = 0x4C013477\n")


@pytest.mark.parametrize("before,after,arrived,failed", [
    ("", "Could not read memory.\n", True, True), ("", "", True, False),
    ("Could not read memory.\n", "", True, False),  # an earlier read
    ("Cannot connect to target.\n", "Could not read memory.\n", False, False),
    ("Could not find core in Coresight setup\n", "Could not read memory.\n", False, False),
    ("", "Could not read memory.\nJ-Link connection lost\n", True, False),
])
@pytest.mark.parametrize("end", ["\n", "\r\n", " \n"])
def test_a_command_that_was_reached_and_only_a_read_that_failed(before, after, arrived, failed, end):
    facts = jo.read(f"S/N: 600000000\n{before}J-Link>mem32 0x10, 0x1{end}{after}J-Link>exit\n")
    assert jo.reached(facts, "mem32 0x10, 0x1") is arrived
    assert jo.only_memory_failed(facts, "mem32 0x10, 0x1") is failed
    assert not jo.reached(facts, "mem32 0x1") and not jo.only_memory_failed(facts, "mem32 0x1")


# ── recorded transcripts ────────────────────────────────────────────────────

PROBE = {"version": (9, 74, ""), "serial": "600000000", "probe_opened": True,
         "firmware": "J-Link V13 compiled Aug 26 2026 13:07:02"}
NOTHING_FAILED = {"probe_error": False, "connect_error": None, "core_error": False,
                  "memory_error": False, "failed": False, "reset_fallback": None}
RECORDED = [
    ("V9.74 crash before the target", PRE_TARGET_CRASH, {
        **PROBE, **NOTHING_FAILED, "volts": None, "dpidr": None, "attached": None,
        "completed": False, "reached_target": False}),
    ("V9.74 crash after si SWD", POST_TARGET_CRASH, {
        **PROBE, **NOTHING_FAILED, "volts": 1.78, "dpidr": None, "completed": False,
        "reached_target": True}),
    ("V9.74 connect, cut", CONNECTED_BANNER, {
        **PROBE, **NOTHING_FAILED, "volts": 1.78, "dpidr": "0x4C013477", "attached": None,
        "completed": False, "reached_target": True}),
    ("V9.74 DP read", DP_READ, {**NOTHING_FAILED, "dpidr": "0x4C013477", "completed": False}),
    ("V9.74 halt", HALT, {
        **NOTHING_FAILED, "version": None, "dpidr": "0x4C013477", "completed": True,
        "reached_target": True}),
]
IDS = [name for name, _t, _f in RECORDED]
#: What a file in `fixtures/jlink_transcripts/<version>/<scenario>.txt` must prove.
_OPENED = {**NOTHING_FAILED, "serials": ("000000000",), "probe_opened": True, "starts": 1,
           "firmware": PROBE["firmware"], "probe_busy": False, "firmware_block_error": None}
_POWERED = {**_OPENED, "volts": 1.78, "completed": True}
SCENARIOS = {
    # None of the next four selects the probe, so J-Link prints `J-Link connection not
    # established yet but required for command.` in each of them.
    "open": {**_POWERED, "dpidr": None, "attached": None, "reached_target": False},
    "connect": {**_POWERED, "dpidr": "0x4C013477", "reached_target": True},
    "unknown-device": {**_POWERED, "dpidr": None, "attached": None, "reached_target": True},
    "connect-wrong-ap": {
        **_POWERED, "dpidr": "0x4C013477", "attached": None, "core_error": True,
        "connect_error": "Could not connect to the target",
        "reset_fallback": "Attach to CPU failed. Executing connect under reset."},
    **{name: {**_POWERED, "dpidr": "0x4C013477", "reached_target": True} for name in (
        "flash-ram", "ram-start", "ram-start-caches", "ram-start-core-pc", "ram-start-halted",
        "ram-start-locked-up", "ram-go-while-running", "ram-setpc-refused", "halt-check",
        "halt-release", "core-size-he", "core-size-hp", "core-proof-flash", "core-proof-ram",
        "watchdog-off", "watchdog-ctrl-set", "watchdog-load-other")},
    # Without the model of the probe.
    **{name: {**_POWERED, "dpidr": "0x4C013477", "reached_target": True,
              "firmware": "J-Link compiled Aug 26 2026 13:07:02"} for name in (
        "other-core-read", "other-core-read-held", "other-core-read-reset-mark", "other-core-hold",
        "other-core-release", "other-core-read-no-answer")},
    "hang-flash-ram": {**_OPENED, "volts": None, "completed": False, "reached_target": False},
    "crash-open": {**_OPENED, "volts": None, "completed": False, "reached_target": False},
    "crash-flash-ram": {**_OPENED, "volts": None, "completed": False, "reached_target": False},
    "identify": {**NOTHING_FAILED, "probe_opened": True, "dpidr": "0x4C013477", "completed": True},
    "attach": {**NOTHING_FAILED, "probe_opened": True, "dpidr": "0x4C013477", "completed": True},
    "halt": {**NOTHING_FAILED, "dpidr": "0x4C013477", "completed": True, "reached_target": True},
    "no-power": {**_OPENED, "volts": 0.0, "dpidr": None, "completed": True},
    "unknown-exec": {**_POWERED, "dpidr": None},
    "probe-busy": {"probe_busy": True, "probe_error": True, "probe_opened": False, "volts": None,
                   "completed": True, "firmware_block_error": None},
    "wrong-serial": {"probe_busy": False, "probe_error": True, "probe_opened": False,
                     "volts": None, "completed": True, "firmware_block_error": None},
}


def facts_of(text, expected):
    found = jo.read(text)
    return {name: getattr(found, name) for name in expected}


@pytest.mark.parametrize("text,expected", [r[1:] for r in RECORDED], ids=IDS)
def test_the_facts_in_a_recorded_transcript(text, expected):
    assert facts_of(text, expected) == expected


def test_every_recorded_version_proves_the_same_facts():
    """Files dropped into `jlink_transcripts/`, see its README."""
    for path in sorted((FIXTURES / "jlink_transcripts").glob("*/*.txt")):
        expected = SCENARIOS[path.stem]
        text = path.read_text(encoding="utf-8")
        assert facts_of(text, expected) == expected, path.name
        major, minor = re.fullmatch(r"V(\d+)\.(\d+)[a-z]?", path.parent.name).groups()
        assert jo.read(text).version[:2] == (int(major), int(minor)), path.parent.name


def test_the_recorded_halt_names_the_core_and_its_memory():
    facts = jo.read(HALT)
    assert facts.attached["apAddr"] == "0x00300000" and facts.attached["apAddrSource"] == "pinned"
    assert facts.attached["cpuid"] == "0x411FD220"
    assert facts.words(0xE000ED04, 2) == (0x00400000, 0) and facts.words(0xE000ED04, 9) is None
    assert jo.parse_dump(facts.text).core["PC"] == 0x00005EC8


# ── wording that changes between versions ───────────────────────────────────


def newer_wording(text):
    """SYNTHETIC, not a recording: a V9.74 transcript with the changes known from newer
    versions put in. V9.88 and later print a result line after `exec`, V10.16 prints
    `Sleep(1500 ms)`; and one line no version prints yet."""
    text = re.sub(r"^(J-Link>exec .*\n)", r"\1OK (returned: 0)\n", text, flags=re.M)
    text = re.sub(r"^(J-Link>si SWD\n)", r"\1Sleep(1500 ms)\nSome new line: 0x12345678\n", text,
                  flags=re.M)
    return text


@pytest.mark.parametrize("text,expected", [r[1:] for r in RECORDED], ids=IDS)
def test_unknown_extra_lines_change_no_fact(text, expected):
    changed = newer_wording(text)
    assert facts_of(changed, expected) == expected
    assert jo.session_problem(jo.read(changed)) == jo.session_problem(jo.read(text))


def test_the_new_wording_changes_neither_the_core_nor_the_registers():
    old, new = jo.read(HALT), jo.read(newer_wording(HALT))
    assert newer_wording(HALT) != HALT
    assert new.attached == old.attached and new.memory == old.memory
    assert jo.parse_dump(new.text) == jo.parse_dump(old.text)


@pytest.mark.parametrize("answer,error", [
    ("", None), ("OK (returned: 0)\n", None), ("Some new line\n", None),
    ("Connecting to J-Link ...FAILED\n", None),  # not the answer to the exec
    ("OK (returned: -1)\n", "OK (returned: -1)"), ("FAILED (returned: 1)\n", "FAILED (returned: 1)"),
    ("Unknown command.\n", "Unknown command."),
    ("\n\r\n  FAILED (returned: -1)\n", "FAILED (returned: -1)"),
    ("Some new line\nFAILED\n", "FAILED"),
    ("OK (returned: 1)\n", None),  # a doubt, see below
    ("Note: updates are not checked, no error.\n", None), ("The update failed before.\n", None),
])
def test_a_refused_firmware_block_is_seen(answer, error):
    """SYNTHETIC. Recorded are the empty answer (V9.74), `OK (returned: 0)` (V10.16) and, for
    another command, `ERROR: ...`."""
    text = f"J-Link>exec DisableAutoUpdateFW\n{answer}J-Link>si SWD\n"
    assert jo.read(text).firmware_block_error == error


@pytest.mark.parametrize("answer,doubt", [
    ("OK (returned: 1)\n", "OK (returned: 1)"), ("  OK (returned: 7)\r\n", "OK (returned: 7)"),
    ("ERROR (returned: 1)\n", "ERROR (returned: 1)"), ("Ok (Returned: -1)\n", "Ok (Returned: -1)"),
    ("Some new line\nOK (returned 10)\n", "OK (returned 10)"),
    ("", None), ("OK (returned: 0)\n", None), ("Some new line\n", None),
    ("OK (returned: -1)\n", None), ("FAILED (returned: 1)\n", None),  # refusals
    ("Error: unknown exec string\n", None),
])
def test_an_unknown_answer_to_the_firmware_block_is_a_doubt(answer, doubt):
    """SYNTHETIC. Only the answer to this `exec` counts, not that of a later one."""
    text = f"J-Link>exec DisableAutoUpdateFW\n{answer}J-Link>exec Other\nOK (returned: 5)\n"
    assert jo.read(text).firmware_block_doubt == doubt


@pytest.mark.parametrize("line,error", [
    ("Cannot connect to target.", "Cannot connect to target"),
    ("Error occurred: Could not connect to the target device.", "Could not connect to the target"),
    ("Failed to power up DAP", "Failed to power up DAP"),
    ("J-Link>loadbin /x/Cannot connect to target.bin 0x0", None),
    ("Downloading file [/x/Could not connect to target.bin]...", None),
    ("Could not connect to the update server.", None),
])
def test_only_a_message_about_the_target_is_a_connect_error(line, error):
    assert jo.read(line + "\n").connect_error == error


def test_a_probe_that_opened_is_never_a_probe_error():
    """`J-Link connection not established yet` is in every healthy session without
    `SelectEmuBySN` (the recordings above); other words count only without an open probe."""
    refusal = "Cannot connect to J-Link.\n"
    assert jo.read(refusal).probe_error and not jo.read("S/N: 1\n" + refusal).probe_error
    assert jo.session_problem(jo.read(f"S/N: 1\n{refusal}"))
    assert not jo.read("J-Link connection not established yet but required.\n").probe_error


@pytest.mark.parametrize("line", ["Could not open J-Link.", "Cannot connect to J-Link."])
def test_a_first_try_to_open_the_probe_may_fail(line):
    """SYNTHETIC: J-Link opened the probe after all, and the script ran to its end."""
    done = jo.read(f"{line}\nS/N: 1\nScript processing completed.\n")
    assert jo.session_problem(done) is None and done.probe_refusal is None and not done.failed
    lost = jo.read("S/N: 1\nJ-Link connection lost\nScript processing completed.\n")
    assert jo.session_problem(lost)


def test_no_core_is_a_problem():  # SYNTHETIC: the second one, connect under reset found it
    missing = "Could not find core in Coresight setup\nScript processing completed.\n"
    assert jo.session_problem(jo.read(missing)) == "J-Link found no core"
    assert jo.session_problem(jo.read(missing + "AP[0]: Core found\n")) is None


def test_a_busy_probe():
    line = "Connecting to J-Link ...FAILED: Cannot connect to the probe/programmer.\n"
    assert jo.read(line).probe_busy and not jo.read("S/N: 1\n" + line).probe_busy
    assert not jo.read("Connecting to J-Link ...FAILED\n").probe_busy


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
@pytest.mark.parametrize("command", [
    "TanNoSuchCommand", "TanNoSuchCommand = 1", "CORESIGHT_SetIndexAHBAPToUse = notanumber",
    "CORESIGHT_AddAP = Index=0 Type=NO-SUCH-AP Addr=xyz"])
def test_a_recorded_refusal_counts_only_below_the_firmware_block(version, command):
    """The recordings accept `DisableAutoUpdateFW` and reject four later commands. With the name
    of a rejected one replaced by it, the line below is its answer."""
    text = (FIXTURES / "jlink_transcripts" / version / "unknown-exec.txt").read_text(
        encoding="utf-8")
    assert jo.read(text).firmware_block_error is None
    error = jo.read(text.replace(f"exec {command}\n", "exec DisableAutoUpdateFW\n"))
    assert error.firmware_block_error.startswith("ERROR: ") and error.firmware_block_doubt is None


@pytest.mark.parametrize("more", [
    "", "ERROR: Failed to halt core(s): 'Connect' was not previously called on specified core(s)\n"])
def test_a_recorded_core_that_cannot_be_halted(more):
    """V9.74 and, with one more line, V10.16. The recorded script sent `h`, tan sends `halt`."""
    stars = "**************************\n"
    text = f"J-Link>halt\n\n{stars}WARNING: CPU could not be halted\n{stars}\n{more}"
    assert jo.halt_failure(text + "J-Link>mem32 0xE000EDF0 1\nE000EDF0 = 00110003 \n")
    assert not more or jo.halt_failure(f"J-Link>halt\n{more}")


def test_only_the_result_line_of_an_exec_is_ignored():
    """`exec` of a setting this J-Link does not know may fail without harm; the same words
    below another command count."""
    line = "FAILED (returned: -1)\n"
    assert jo.read("J-Link>exec Something\n" + line).failed is False
    assert jo.read("J-Link>r0\n" + line).failed is True


# ── a missing line proves nothing ───────────────────────────────────────────


def test_an_empty_transcript_proves_nothing():
    facts = jo.read("")
    assert not facts.completed and not facts.probe_opened and not facts.reached_target
    assert facts.dpidr is None and facts.attached is None and facts.volts is None
    assert jo.session_problem(facts)


@pytest.mark.parametrize("cut,fact,missing", [
    ("Script processing completed", "completed", False),
    ("AP map detection skipped", "attached", None),
    ("Found SW-DP with ID|DPIDR:", "dpidr", None),
])
def test_a_missing_line_is_not_proven(cut, fact, missing):
    text = "".join(ln for ln in HALT.splitlines(True) if not re.search(cut, ln))
    found = getattr(jo.read(text), fact)
    # without the "map accepted" line the address tan sent is no evidence of the core
    assert (found["apAddr"] if fact == "attached" else found) == missing


@pytest.mark.parametrize("value", ["0x00000000", "0xFFFFFFFF"])
def test_no_sw_dp_answered(value):
    assert jo.read(DP_READ.replace("0x4C013477", value)).dpidr is None


@pytest.mark.parametrize("line,fact", [
    ("Cannot connect to J-Link.", "probe_error"),
    ("Cannot connect to target.", "connect_error"),
    ("Could not find core in Coresight setup", "core_error"),
    ("Could not read memory.", "memory_error"),
    ("FAILED: something", "failed"),
    ("Attach to CPU failed. Executing connect under reset.", "reset_fallback"),
])
def test_the_failure_lines(line, fact):  # synthetic, one line each
    assert getattr(jo.read(f"J-Link>connect\n{line}\n"), fact)


# ── versions ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("version,known", [
    ("V9.40a", "J-Link V9.40a is older than the versions that Alp Lab recommends, so install V9.46 or "
               "newer"),
    ("V9.74", "J-Link V9.74 crashes now and then when it opens the probe, so install a newer one"),
    ("V9.46", None), ("V9.75", None), ("V10.16", None), ("V11.02", None),
])
def test_only_a_listed_version_gets_advice_and_a_newer_one_none(version, known):
    facts = jo.read(f"SEGGER J-Link Commander {version} (Compiled x)\n")
    assert jo.version_advice(facts.version) == known


@pytest.mark.parametrize("text,version", [
    ("SEGGER J-Link Commander V9.68a (Compiled x)\nDLL version V9.68a, compiled y\n", (9, 68, "a")),
    ("DLL version V10.16, compiled y\n", (10, 16, "")), ("OK (returned: 0)\n", None),
])
def test_doctor_and_the_sessions_read_the_version_in_one_place(text, version):
    from tan.commands.doctor_jlink import banner_version

    facts = jo.read(text)
    assert facts.version == version and facts.starts == 1
    assert banner_version(text) == (version and version[:2])


def test_the_minimum_is_the_one_doctor_uses():
    from tan.commands.doctor_cmd import JLINK_MIN_DLL

    assert jo.KNOWN_BAD_VERSIONS[0][1] == JLINK_MIN_DLL
    assert jo.version_advice(None) is None


# ── savebin (tan-cli#1755) ──────────────────────────────────────────────────

SAVEBIN = ("J-Link>savebin old-80038000.bin 0x80038000 0x4000\n"
           "Opening binary file for writing... [old-80038000.bin]\n"
           "Reading 16384 bytes from addr 0x80038000 into file...O.K.\n"
           "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 00130003 \n")


def test_a_savebin_that_j_link_confirms():
    """The words of V9.50, V9.74 and V10.16, from a recording of the last one."""
    path = FIXTURES / "jlink_transcripts" / "V10.16" / "core-proof-flash.txt"
    assert SAVEBIN[: SAVEBIN.index("J-Link>mem32")] in path.read_text(encoding="utf-8")
    for text in (SAVEBIN, SAVEBIN.replace("\n", "\r\n")):
        assert jo.savebin_done(text, 0x80038000, 0x4000)


@pytest.mark.parametrize("old,new", [
    ("O.K.", "Could not read memory."),  # recorded with V10.16
    ("O.K.", "A new error."), ("O.K.", ""), ("O.K.", "O.K. but not all"), ("16384 bytes", "8192 bytes"),
    ("addr 0x80038000", "addr 0x80034000"), ("J-Link>savebin", "J-Link>verifybin"),
    ("Reading 16384 bytes from addr 0x80038000 into file...O.K.\n", ""),
])
def test_a_savebin_that_is_not_confirmed(old, new):
    assert not jo.savebin_done(SAVEBIN.replace(old, new), 0x80038000, 0x4000)


def test_the_word_of_another_command_or_of_two_savebins_does_not_count():
    head, line = SAVEBIN.split("Reading")
    assert not jo.savebin_done(f"{head}J-Link>exit\nReading{line}", 0x80038000, 0x4000)
    assert not jo.savebin_done(SAVEBIN * 2, 0x80038000, 0x4000)
    assert not jo.savebin_done("", 0x80038000, 0x4000)
