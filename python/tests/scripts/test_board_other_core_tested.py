# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the flash stage of the board repeat test proves something only when tan held the other Cortex-M55
and let it run again in each counted flash. With projects for one core all flashes can be good without that."""
from __future__ import annotations

import json
import sys

import pytest

from tests.scripts.test_board_other_core import QUIET, SILENT
from tests.scripts.test_board_proof import (  # noqa: F401 -- fixtures
    COMMIT, GOOD, LINUX, PART, _check, _drop, _post, _results, hub, known)
from tests.scripts.test_board_repeat_test import (  # noqa: F401 -- fixtures
    FLASH, _args, _bench, _calls, _clean, _run, brt, pytestmark)

ANYWAY = "--without-other-core"
#: What the fake tan answers when the boot list on the board starts nothing on that core.
NONE = {"otherCore": SILENT, "sessions": ",".join(
    [*["other core check"] * 3, "halt check", "MRAM write", "read-back"])}
#: The core ran before the flash, and the new boot list starts nothing there.
TAKEN_OUT = {"otherCore": QUIET, "sessions": ",".join(
    ["other core check", "other core halt", "halt check", "other core check", "MRAM write", "read-back",
     *["other core check"] * 3])}
ONE = [{"name": "DEVICE"}, {"name": "m55_he"}]
BOTH = [*ONE, {"name": "m55_hp"}]


def _preview(entries):
    return {"set": {"data/entries/0/plan/atoc/entries": entries}}


def _why(missed, of):
    return (f"flash: not tested, because in {missed} of {of} flashes tan did not both hold the other Cortex-M55 and "
            "let it run again: use two flash projects whose boot list starts both Cortex-M55 cores (see "
            "docs/board-repeat-test.md)")


def _flashes(tan):
    return len(_calls(tan, "--readback"))


def _tested(record):
    return [r["otherCoreTested"] for r in record["runs"] if r["kind"] == "flash"]


def _all_stages(tmp_path, monkeypatch, *extra, **plan):
    monkeypatch.setattr(brt, "RELEASE_RUNS", {"connections": 3, "ram": 3, "flash": 3})
    tan = _bench(tmp_path, **plan)
    return tan, *_run(tan, "--write-flash", "--confirm", *extra)


def test_held_and_let_go_in_each_flash_is_a_pass(tmp_path, monkeypatch, capsys):
    tan, code, record, text = _all_stages(tmp_path, monkeypatch, preview=_preview(BOTH))
    assert (code, _tested(record), _flashes(tan)) == (0, [True] * 4, 4), record["reasons"]
    assert "not tested" not in text + capsys.readouterr().out
    assert {r["otherCoreTested"] for r in record["runs"] if r["kind"] != "flash"} == {None}


@pytest.mark.parametrize("cores, tested", [
    ([{"state": "held", "released": True}], True), ([{"state": "held", "released": True}] * 2, True),
    ([{"state": "held", "released": True}, SILENT], False), ([{"state": "held", "released": None}], False),
    ([{"state": "held", "released": "yes"}], False), ([{"state": "not-held", "released": True}], False),
    ([None], False), ([], False)])
def test_each_entry_counts_but_not_the_row_of_the_second_program(cores, tested):
    second = {"id": "m55_hp", "status": "ok", "message": "m55_hp: written in the combined ATOC led by m55_he (ok)"}
    entries = [{"id": f"e{n}", "status": "ok", "jlink": {"otherCore": core}} for n, core in enumerate(cores)]
    envelope = {"data": {"entries": [*entries, second, {"id": "helper", "status": "skipped"}]}}
    assert brt.other_core_tested(envelope) is tested


@pytest.mark.parametrize("entries", [ONE, None])  # None: a package that the user supplied
def test_projects_for_one_core_end_the_stage_after_the_first_flash(tmp_path, monkeypatch, capsys, entries):
    tan, code, record, text = _all_stages(
        tmp_path, monkeypatch, preview=_preview(entries), flash=NONE, flash1=TAKEN_OUT)
    assert (code, _tested(record), _flashes(tan)) == (2, [False], 1)
    assert record["reasons"] == [_why(1, 1), "flash: only 0 of 3 runs were done"]
    assert record["complete"] is True and [r["result"] for r in record["runs"]] == ["ok"] * len(record["runs"])
    assert "## Board repeat test: INCOMPLETE\n" in text and f"- {_why(1, 1)}\n" in text
    assert "| flash | 0 of 3, not tested | 0 |" in text and "FAIL" not in text
    said = capsys.readouterr().out
    first = said.index("connections 1") if "connections 1" in said else said.index("connections 3/3")
    assert ("does not start both" in said[:first]) is (entries is ONE)  # before the first run


def test_a_silent_core_before_the_first_flash_ends_it_only_when_the_list_starts_none(tmp_path):
    """The board can have been empty, and the first flash puts both programs on it."""
    for name, entries, flashes, code in (("one", ONE, 1, 2), ("both", BOTH, 4, 3), ("unknown", None, 4, 3)):
        folder = tmp_path / name
        folder.mkdir()
        tan = _bench(folder, preview=_preview(entries), flash1=NONE)
        got, record, _text = _run(tan, *FLASH)
        assert (got, _flashes(tan), _tested(record)) == (code, flashes, [False, *[True] * (flashes - 1)]), name


def test_a_counted_flash_that_did_not_hold_the_core_ends_the_stage(tmp_path):
    tan = _bench(tmp_path, flash3=NONE)
    code, record, text = _run(tan, *FLASH)
    assert (code, _tested(record), _flashes(tan)) == (2, [True, True, False], 3)
    assert record["reasons"] == [_why(1, 2), "flash: only 2 of 3 runs were done"] and _why(1, 2) in text


def test_a_failed_flash_stays_a_failure(tmp_path):
    code, record, text = _run(_bench(tmp_path, flash2={"errors": ["flash.failed"], **NONE}, flash1=NONE), *FLASH)
    assert code == 1 and "not tested" not in " ".join(record["reasons"]) and "FAIL" in text


@pytest.mark.parametrize("chip, code", [("alif:ensemble:e7", 3), ("", 2)])  # "": the SDK does not say it
def test_only_a_module_whose_other_core_tan_can_hold_needs_it(tmp_path, chip, code):
    tan = _bench(tmp_path, preview=_preview(ONE), flash=NONE)
    module = tan.parent / "sdk/metadata/e1m_modules/E1M-AEN803.yaml"
    module.write_text(f"silicon: {chip}\n" if chip else "sku: x\n", encoding="utf-8")
    got, record, text = _run(tan, *FLASH)
    assert (got, set(_tested(record))) == (code, {None if code == 3 else False})
    assert ("not tested" in text) is (code == 2)


def test_the_option_goes_on_but_its_result_never_counts(tmp_path, monkeypatch, capsys):
    for name, case, code in (("silent", NONE, 2), ("held", {}, 3)):
        folder = tmp_path / name
        folder.mkdir()
        tan, got, record, text = _all_stages(folder, monkeypatch, ANYWAY, preview=_preview(ONE), flash=case)
        assert (got, _flashes(tan), record["fullReleaseTest"]) == (code, 4, False), name
        assert ANYWAY in record["test_options"] and "PARTIAL, not a release test" in text and "PASS" not in text
        assert (_why(3, 3) in record["reasons"]) is (case is NONE)
        assert "does not start both" not in capsys.readouterr().out


# ── a release ───────────────────────────────────────────────────────────────


def _said(value, code, *options):
    def change(body):
        for run in body["runs"]:
            run["otherCoreTested"] = value if run["kind"] == "flash" else None
        body.update(exitCode=code, test_options=list(options), fullReleaseTest=not options)
    return change


def test_a_result_that_held_the_core_is_stored(tmp_path, hub, known):  # noqa: F811
    assert _post(_results(tmp_path, _said(True, 0))) == 0
    assert [(r["context"], r["state"], r["description"]) for r in hub.stored[COMMIT]] == [(LINUX, "success", GOOD)]


@pytest.mark.parametrize("change", [_said(False, 2), _said(False, 2, ANYWAY), _said(True, 3, ANYWAY)])
def test_no_tag_with_a_result_that_did_not_test_it(tmp_path, capsys, hub, known, change):  # noqa: F811
    assert _post(_results(tmp_path, change)) == 1 and hub.calls == []
    assert PART in capsys.readouterr().err
    assert _check(tmp_path, capsys)[0] == 1


@pytest.mark.parametrize("change", [_said(False, 0), _said(True, 0, ANYWAY)])
def test_a_result_that_calls_itself_a_pass_is_calculated_again(tmp_path, capsys, hub, known, change):  # noqa: F811
    folder = _results(tmp_path, change)
    path = folder / "results.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "fullReleaseTest": True}),
                    encoding="utf-8")
    assert _post(folder) == 1 and hub.calls == [] and "does not fit the runs" in capsys.readouterr().err


def test_an_older_record_is_read_as_what_it_is(tmp_path, capsys, hub, known, monkeypatch):  # noqa: F811
    """0.9.0-rc5 did not ask for the other core, and its record says nothing about it. It is still a pass, and only
    the scripts of its own commit can store it."""
    folder = _results(tmp_path)
    body = json.loads((folder / "results.json").read_text(encoding="utf-8"))
    assert not any("otherCore" in run or "otherCoreTested" in run for run in body["runs"])
    assert _post(folder, "--dry-run") == 0
    monkeypatch.setattr(sys.modules["board_repeat_test"], "script_differs", lambda _commit: True)
    assert _post(folder) == 1 and hub.calls == []
    assert "is not the one of commit" in capsys.readouterr().err
