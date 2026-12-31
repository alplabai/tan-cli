# SPDX-License-Identifier: Apache-2.0
"""`python/scripts/board_repeat_judge.py`, the part that decides whether a run was good
(tan-cli#1693)."""
from __future__ import annotations

import copy

import pytest

from tests.scripts.test_board_repeat_test import NOT_ON_MACOS, _bench, _clean, _flash_case, _run, brt  # noqa: F401


def _row(kind="identify", **change) -> dict:
    return {"session": kind, "kind": kind, "attempt": 1, "outcome": "ok", "returncode": 0, **change}


BAD = {"outcome": "crashed-before-target", "returncode": -11}
#: The sessions of a flash, with the names that `tan flash` gives them.
CHIP_ID, HALT, BACK = (_row("read", session=name) for name in ("chip ID check", "halt check", "read-back"))
WRITE = _row("mram-write", session="MRAM write")
#: Those at the port of the other Cortex-M55, and all of them in the order of a good flash.
CHECK, HOLD, FREE = (_row("read", session=f"other core {name}") for name in ("check", "halt", "release"))
GOOD = [CHECK, HOLD, HALT, CHECK, WRITE, BACK, CHECK]


@pytest.mark.parametrize("kind, attempts, expected", [
    ("connections", [_row()], 0),
    ("connections", [_row(**BAD), _row(attempt=2, **BAD), _row(attempt=3)], 2),
    # a session that the run does not need, and a probe check, may end badly; they count
    ("connections", [_row(), _row("attach", **BAD)], 1),
    ("connections", [_row(session="probe check before x", **BAD), _row()], 1),
    ("connections", [_row(), _row(attempt=2)], 1),
    ("connections", [_row(), _row()], 0),  # two sessions of one name
    # the session that the run needs did not end well
    ("connections", [_row(outcome="failed")], None),
    ("connections", [_row(returncode=1)], None),
    ("connections", [_row(returncode=None)], None),
    ("connections", [_row(returncode=False)], None),
    ("connections", [_row(), _row(attempt=2, **BAD)], None),
    ("flash", [HALT, {**WRITE, **BAD}, BACK], None),
    ("flash", [HALT, WRITE, {**BACK, **BAD}], None),
    ("ram", [_row("ram-load", **BAD), _row("read")], None),
    ("ram", [_row("ram-load")], None),
    # a probe check is not the session itself
    ("connections", [_row(session="probe check before identify")], None),
    # a row is missing
    ("connections", [_row(attempt=2)], None),
    ("connections", [_row(**BAD), _row(attempt=3)], None),
    ("connections", [_row(**BAD), _row()], None),
    ("connections", [_row(outcome=None)], None),
    ("connections", [], None),
    ("connections", None, None),
    ("connections", {"attempt": 1}, None),
    ("connections", [_row(), "odd"], None),
    ("connections", [_row(attempt=True)], None),
    ("connections", [_row(attempt=0)], None),
    ("connections", [_row(attempt="1")], None),
    ("connections", [_row(session=None)], None),
    ("connections", [_row(session="")], None),
    ("connections", [_row(kind="read")], None),
    ("connections", [_row(kind=["identify"])], None),
    ("ram", [_row(), _row("read")], None),
    ("ram", [_row(), _row("ram-load"), _row("read")], 0),
    ("flash", [_row(), HALT, WRITE], None),
    ("flash", [HALT, BACK, WRITE], None),  # the read came before the write
    ("flash", [HALT, WRITE, BACK], 0),
    # Another session of the same kind does not stand for the missing one.
    ("flash", [CHIP_ID, WRITE, BACK], None),
    ("flash", [HALT, WRITE, _row("read", session="boot check")], None),
    ("stopped flash", [CHIP_ID, HALT], 0),
    ("stopped flash", [CHIP_ID], None),
])
def test_hidden_retries_are_known_only_from_a_complete_list(kind, attempts, expected):
    envelope = {"exitCode": 0, "issues": [], "data": {"connection": {"cause": None, "attempts": attempts}}}
    assert brt.hidden_retries(kind, envelope) == expected
    envelope["data"]["connection"]["cause"] = "jlink-crashed"
    assert brt.hidden_retries(kind, envelope) is None


@pytest.mark.parametrize("rows, codes, jlink, expected", [
    (1, ["probe.jlink-retried"], {}, None),
    (1, ["flash.ram-session-retried"], {}, None),
    (2, ["flash.ram-session-retried"], {}, 1),
    (1, [], {"failedSessions": [{}]}, None),
    (2, [], {"failedSessions": [{}]}, 1),
    (2, [], {"failedSessions": [{}, {}]}, None),
    (1, [], {"failedSessions": "odd"}, None),
    (1, [], {"retriedSessions": ["preflight"]}, None),
    (1, [], {"preTargetCrashRetries": [{}]}, None),
    (1, ["flash.session-retried"], {}, None),
    (1, [], {"sessionRetries": [{}]}, None),
    (1, [], {"preflightAttempts": 1, "failedSessions": []}, 0),
    (1, [], {"preflightAttempts": 0}, 0),
    (1, [], {"preflightAttempts": 2}, None),
    (2, [], {"preflightAttempts": 2}, 1),
    (1, [], {"preflightAttempts": True}, None),
    (1, [], {"preflightAttempts": "1"}, None),
])
def test_other_notes_about_retries_must_fit_the_list(rows, codes, jlink, expected):
    attempts = [_row("ram-load"), _row("read")] if rows == 1 else [
        _row("ram-load"), _row("read", **BAD), _row("read", attempt=2)]
    envelope = {"exitCode": 0, "issues": [{"code": c, "severity": "info"} for c in codes],
                "data": {"connection": {"cause": None, "attempts": attempts}, "entries": [{"jlink": jlink}]}}
    assert brt.hidden_retries("ram", envelope) == expected


@pytest.mark.parametrize("codes, jlink, expected", [
    ([], {}, 2),
    (["flash.ram-session-retried"], {}, 2),  # the code does not say who repeated
    # tan's own lists name only tan's repeats, which its list of attempts does not show
    ([], {"failedSessions": [{}]}, None),
    ([], {"retriedSessions": ["preflight"]}, None),
    ([], {"preflightAttempts": 2}, None),
])
def test_repeats_by_a_wrapper_do_not_explain_those_of_tan(codes, jlink, expected):
    envelope = {"exitCode": 0, "issues": [{"code": c, "severity": "info"} for c in codes],
                "data": {"connection": {"cause": None, "attempts": [_row("ram-load"), _row("read")]},
                         "entries": [{"jlink": jlink}]}}
    assert brt.hidden_retries("ram", envelope, 2) == expected


@pytest.mark.parametrize("jlink, expected", [
    ({"freshReadback": {"haltedRead": {"tries": 1}}}, 1),
    ({"haltedRead": {"tries": 1}}, 1),  # `--raw --readback`
    ({"freshReadback": {"haltedRead": {"tries": 0}}}, 0),  # tan was told to end before it
    ({"freshReadback": {"haltedRead": {}}}, None),
    ({"freshReadback": {"haltedRead": {"tries": True}}}, None),
    ({"freshReadback": {"haltedRead": None}}, None),
])
def test_a_second_read_of_the_board_counts(jlink, expected):
    envelope = {"exitCode": 0, "issues": [], "data": {
        "connection": {"cause": None, "attempts": [HALT, WRITE, BACK, BACK]}, "entries": [{"jlink": jlink}]}}
    assert brt.hidden_retries("flash", envelope) == expected


@NOT_ON_MACOS
def test_the_summary_shows_a_second_read_of_the_board(tmp_path):
    again = {"set": {"data/entries/0/jlink/freshReadback/haltedRead": {"tries": 1}}}
    code, record, text = _run(_bench(tmp_path, flash2=again), "--stage", "flash", "--write-flash")
    assert code == 1 and [r["retries"] for r in record["runs"] if r["kind"] == "flash"] == [0, 1, 0, 0]
    assert "| Flashes read back a second time (hidden retries) | 1 |" in text
    assert "too many hidden retries in the flash runs: 1, at most 0 allowed" in text


@pytest.mark.parametrize("found, shown", [
    ({}, "not known"), ({"tries": 0}, "0")])
@NOT_ON_MACOS
def test_the_summary_says_when_second_reads_are_not_known(tmp_path, found, shown):
    odd = {"set": {"data/entries/0/jlink/freshReadback/haltedRead": found}}
    _code, _record, text = _run(_bench(tmp_path, flash=odd), "--stage", "flash", "--write-flash")
    assert f"| Flashes read back a second time (hidden retries) | {shown} |" in text


@pytest.mark.parametrize("extra, alone", [
    ([], True), (["--ram-arg=--sdk-root=x"], False), (["--core", "m55_he"], False)])
@NOT_ON_MACOS
def test_confirm_alone_is_no_choice_of_a_board(tmp_path, extra, alone):
    _code, _record, text = _run(_bench(tmp_path), "--stage", "connections", "--confirm", *extra)
    said = "The only option passed to tan was `--confirm`, which allows the RAM runs."
    assert (said in text) == alone
    assert ("Options were given, so this run does not show" in text) == (not alone)
    # `_run` gives these three, so the test was not run as a customer types it.
    assert ("changed with: `--tan`, `--stage`, `--connections`." in text) == alone


@pytest.mark.parametrize("native, change, said", [
    ([True, True], {}, "Nothing named a probe, a serial number, a USB path, a core or a port."),
    ([True, False], {}, "a wrapper script on PATH may have chosen the probe."),
    ([True, None], {}, "a wrapper script on PATH may have chosen the probe."),
    ([], {}, "a wrapper script on PATH may have chosen the probe."),
    ([True], {"changed_limits": ["`--ram-limit` 9 s"]}, "changed with: `--ram-limit` 9 s."),
    ([True], {"test_options": ["--tan", "--ram"]}, "changed with: `--tan`, `--ram`."),
    ([False], {"test_options": ["--tan"]}, "may have chosen the probe."),
])
def test_nothing_named_a_probe_only_when_that_is_known(native, change, said):
    report = brt.Report(planned={}, runs=[{"native": n} for n in native], **change)
    text = brt._given_text(report, ["`--confirm`"])
    assert text.startswith("The only option passed to tan was `--confirm`,") and text.endswith(said)
    assert ("Nothing named a probe" in text) == (native == [True, True])


@NOT_ON_MACOS
def test_a_confirm_for_the_flash_stage_is_not_taken_for_that_of_the_ram_stage(tmp_path):
    _code, _record, text = _run(_bench(tmp_path), "--stage", "connections", "--flash-arg=--confirm")
    assert "| `--flash-arg=--confirm` |" in text and "The only option" not in text


BANNER = "SEGGER J-Link Commander V9.74 (Compiled x)\n"
ONE = "TAN_JLINK_STARTS=1\n"


@pytest.mark.parametrize("calls, sessions, expected", [
    ([(BANNER, ONE)], 1, 0),
    ([(ONE + BANNER, "")], 1, 0),  # on stdout
    ([(BANNER, "TAN_JLINK_STARTS=1\r\n")], 1, 0),
    ([(BANNER, "TAN_JLINK_STARTS=3\n"), (BANNER, "TAN_JLINK_STARTS=2\n")], 2, 3),
    ([("", "TAN_JLINK_STARTS=0\n")], 0, 0),  # the wrapper refused
    ([("", "TAN_JLINK_STARTS=0\n")], 1, None),  # but tan got a good session from it
    ([(BANNER, ONE), ("", "TAN_JLINK_STARTS=0\n")], 1, None),
    ([("J-Link>con" + BANNER + BANNER, ONE)], 1, None),  # a start text after an unfinished line
    ([(BANNER, "Segmentation fault" + ONE + ONE)], 1, None),  # two, one after an unfinished line
    ([(BANNER, "TAN_JLINK_STARTS=1 TAN_JLINK_STARTS=1\n")], 1, None),
    ([(BANNER, ONE), (BANNER, "")], 2, None),  # one call without the line
    ([(BANNER, "TAN_JLINK_STARTS=\n")], 1, None),
    ([(BANNER, "TAN_JLINK_STARTS=x\n")], 1, None),
    ([(BANNER, "TAN_JLINK_STARTS=-1\n")], 1, None),
    ([(BANNER, "TAN_JLINK_STARTS=1 \n")], 1, None),
    ([(BANNER, " TAN_JLINK_STARTS=1\n")], 1, None),
    ([(ONE + BANNER, ONE)], 1, None),  # twice in one call
    ([(BANNER * 2, ONE)], 1, None),  # J-Link started more often than claimed
    ([(BANNER, "TAN_JLINK_STARTS=0\n")], 1, None),
    ([(BANNER, ONE)], 2, None),  # tan started a session that no transcript holds
    ([], 0, None),
])
def test_the_line_of_a_wrapper(calls, sessions, expected):
    text = "# tan probe identify\n" + "".join(
        f"## x script (exactly as sent)\nexit\n\n## stdout\n{out}\n## stderr\n{err}\n" for out, err in calls)
    not_started = _row(outcome="failed", returncode=None)
    envelope = {"data": {"connection": {"attempts": [_row()] * sessions + [not_started]}}}
    assert brt.wrapper_repeats([text], envelope) == expected


@pytest.mark.parametrize("start, expected", [
    (b"\x7fELF\x02\x01", True), (b"MZ\x90\x00", True),
    *((bytes.fromhex(magic) + b"\0\0", True) for magic in (
        "feedface", "cefaedfe", "feedfacf", "cffaedfe", "cafebabe", "bebafeca", "cafebabf", "bfbafeca")),
    (b"#!/bin/sh\n", False), (b"@echo off\r\n", False), (b"\x7fEL", False), (b"", False),
    (None, None),  # no such file
])
def test_which_program_is_jlink_itself(tmp_path, start, expected):
    path = tmp_path / "JLinkExe"
    if start is not None:
        path.write_bytes(start)
    block = {"jlink": {"binary": str(path)}}
    assert brt.jlink_is_native({"data": block}) is expected
    assert brt.jlink_is_native({"data": {"entries": [block, {"status": "skipped"}]}}) is expected


@pytest.mark.parametrize("data", [
    {}, {"jlink": {}}, {"jlink": {"binary": None}}, {"jlink": {"binary": ""}}, {"jlink": {"binary": "a\0b"}},
    {"jlink": {"binary": 0}}, {"jlink": "odd"}, {"entries": [{"jlink": {"binary": "."}}]},
])
def test_a_program_that_tan_does_not_name_is_not_known(data):
    assert brt.jlink_is_native({"data": data}) is None


def test_a_link_to_a_wrapper_is_a_wrapper(tmp_path):
    (tmp_path / "wrapper").write_text("#!/bin/sh\n")
    (tmp_path / "JLinkExe").write_bytes(b"\x7fELF")
    try:
        (tmp_path / "link").symlink_to(tmp_path / "wrapper")
    except OSError:
        pytest.skip("this user may not make links")
    blocks = [{"jlink": {"binary": str(tmp_path / name)}} for name in ("JLinkExe", "link")]
    assert brt.jlink_is_native({"data": blocks[1]}) is False
    assert brt.jlink_is_native({"data": {"entries": blocks}}) is False


# ── odd input ───────────────────────────────────────────────────────────────

ODD = [None, True, 0, -1, 1.5, "", "x", [], [1], [[]], {}, {"a": 1}, [{}], [None]]


def _paths(value, path=()):
    yield path
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, item in items:
        yield from _paths(item, (*path, key))


def _ram_case() -> tuple[dict, "brt.RamImage"]:
    entry = {"id": "m55_he", "status": "ok", "method": "ram_run", "jlink": {"dpidr": "0x4C013477"},
             "ram": {"loaded": True, "elf": "a", "binary": "b", "loadAddress": "0x0", "size": 4,
                     "writesMram": False},
             "ramConsole": {"selected": "ram", "address": "0x20000BF0", "size": 16, "text": "ram-a"}}
    envelope = {"command": "flash", "ok": True, "exitCode": 0, "issues": [], "data": {"entries": [entry]}}
    image = brt.read_ram_image("ram-a", envelope)
    assert image is not None
    return envelope, image


@pytest.mark.parametrize("kind", ["ram", "flash"])
def test_no_wrong_type_anywhere_crashes_the_reading_or_makes_a_pass(tmp_path, kind):
    envelope, image = _flash_case(tmp_path)[:2] if kind == "flash" else _ram_case()
    envelope["data"]["connection"] = {"cause": None, "attempts": copy.deepcopy(
        GOOD if kind == "flash" else [_row("ram-load"), _row("read")])}
    envelope["data"]["entries"][0]["probe"] = {"serial": "1", "usbPath": "3-4"}
    good = 0
    for path in list(_paths(envelope)):
        for odd in ODD:
            changed = copy.deepcopy(envelope)
            target = changed
            for key in path[:-1]:
                target = target[key]
            if path:
                if type(target[path[-1]]) is type(odd) and target[path[-1]] == odd:
                    continue  # nothing changed
                target[path[-1]] = odd
            else:
                changed = odd if isinstance(odd, dict) else None
            result, _, _ = brt.judge(kind, 0, changed, image, {}, "ram-b")
            retries = brt.hidden_retries(kind, changed)
            brt.board_ids(kind, changed), brt.read_image("p", changed), brt.read_ram_image("p", changed)
            list(brt.transcript_paths(changed)), brt.issue_codes(changed, "error")
            brt.ended_properly(0, changed), brt.jlink_left_running(changed)
            if result == "ok" and retries == 0:
                good += 1
                free = {"serial", "usbPath", "session", "probe"} | (
                    # the preview names these, and only what was loaded counts afterwards
                    {"size", "writesMram"} if kind == "ram" else {"id"})
                assert set(path) & free, (path, odd)
    assert good
