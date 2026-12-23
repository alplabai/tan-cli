# SPDX-License-Identifier: Apache-2.0
"""How `python/scripts/board_repeat_test.py` notices another board or probe (tan-cli#1693)."""
from __future__ import annotations

import json

import pytest

from tests.scripts.test_board_repeat_test import (  # noqa: F401 -- `_clean` is a fixture
    NOT_ON_MACOS, SERIAL, _bench, _calls, _clean, _of, _run, brt)

pytestmark = NOT_ON_MACOS

BOARD = "data/entries/0"
NUMBER = SERIAL.lstrip("0")
OTHER = "600000043"
NO_PROBE = {"serial": None, "usbPath": None}
PROBE_AT = {"connections": "data/probe", "ram": f"{BOARD}/probe", "flash": f"{BOARD}/probe"}


def _unnamed(stage: str, **change) -> dict:
    """A case in which tan does not name the probe, as on Windows."""
    return {"set": {PROBE_AT[stage]: NO_PROBE}, **change}


UNNAMED = {stage: _unnamed(stage) for stage in PROBE_AT}


@pytest.mark.parametrize("plan, where", [
    ({"connections3": {"set": {"data/identity/dpidr": "0x6BA02477"}}}, "connections 2"),
    ({"connections3": {"set": {"data/probe/serial": f"000{OTHER}"}}}, "connections 2"),
    ({"ram1": {"set": {f"{BOARD}/jlink/dpidr": "0x6BA02477"}}}, "ram-warm-up 1"),
    ({"ram3": {"set": {f"{BOARD}/jlink/dpidr": "0x6BA02477"}}}, "ram 2"),
    ({"ram3": {"set": {f"{BOARD}/probe/usbPath": "3-4.3"}}}, "ram 2"),
    ({"flash2": {"set": {f"{BOARD}/probe/usbPath": "3-4.3"}}}, "flash 1"),
    ({"connections5": {"set": {"data/identity/dpidr": "0x6BA02477"}}}, "after 1"),
    # only the transcripts name the probe
    ({**UNNAMED, "connections3": _unnamed("connections", sn=f"S/N: {OTHER}\n")}, "connections 2"),
    ({**UNNAMED, "ram3": _unnamed("ram", sn=f"S/N: {OTHER}\n")}, "ram 2"),
    ({**UNNAMED, "flash1": _unnamed("flash", sn=f"S/N: {OTHER}\n")}, "warm-up 1"),
    ({**UNNAMED, "flash2": _unnamed("flash", sn=f"S/N: {OTHER}\n")}, "flash 1"),
    ({**UNNAMED, "connections5": _unnamed("connections", sn=f"S/N: {OTHER}\n")}, "after 1"),
    # tan names the first probe, the transcript of a later run another one
    ({"ram3": _unnamed("ram", sn=f"S/N: {OTHER}\n")}, "ram 2"),
    ({"ram3": {"sn": f"S/N: {OTHER}\n"}}, "ram 2"),
    # two probes in one run, and another probe in a run that failed
    ({**UNNAMED, "ram3": _unnamed("ram", sn=f"S/N: {NUMBER}\nS/N: {OTHER}\n")}, "ram 2"),
    ({**UNNAMED, "ram3": _unnamed("ram", sn=f"S/N: {OTHER}\n", errors=["probe.failed"])}, "ram 2"),
])
def test_another_board_or_probe_ends_the_test_before_the_next_flash(tmp_path, capsys, plan, where):
    tan = _bench(tmp_path, **plan)
    code, record, text = _run(tan, "--write-flash")
    assert code == 1 and f"| {where} | another board or probe" in text
    stage, number = where.split()
    assert len(_calls(tan, "--readback")) == {"warm-up": 1, "flash": 2, "after": 4}.get(stage, 0)
    last = record["runs"][-1]
    assert (last["stage"], last["number"]) == (stage, int(number))  # nothing ran after it
    for private in ("0x6BA02477", "3-4.3"):
        assert private not in text
    everything = text + json.dumps(record) + capsys.readouterr().out
    assert NUMBER not in everything and OTHER not in everything


@pytest.mark.parametrize("value", [None, "", "0x00000000", "0xFFFFFFFF", 5, "yes"])
def test_a_missing_chip_id_is_a_failure(tmp_path, value):
    code, record, _ = _run(_bench(tmp_path, connections2={"set": {"data/identity/dpidr": value}}),
                           "--stage", "connections")
    assert code == 1 and _of(record, "connections")[0]["result"] == "failed"


def test_the_transcripts_name_the_probe_when_tan_does_not(tmp_path):
    tan = _bench(tmp_path, **UNNAMED)
    code, record, text = _run(tan, "--write-flash")
    assert code == 3, record["reasons"]
    assert "| Probe | the same serial number in every run |" in text
    assert all(c[2:4] == ["--project", str(tan.parent / "ram-a")] for c in _calls(tan, "probe"))
    assert record["runs"][0]["board"] == {"chip": "0X4C013477", "usbPath": None, "sameSerial": True}


@pytest.mark.parametrize("line", ["", "S/N: \n", "S/N: 0\n", "S/N: none\n"])
@pytest.mark.parametrize("stage", ["connections", "ram", "flash"])
def test_a_run_in_which_nothing_names_the_probe_is_no_pass(tmp_path, stage, line):
    plan = {**UNNAMED, f"{stage}2": _unnamed(stage, sn=line)}
    code, record, text = _run(_bench(tmp_path, **plan), "--write-flash")
    assert code == 2 and record["reasons"] == ["the probe is not known in every run"]
    assert "| Probe | probe identity not known |" in text and "INCOMPLETE" in text


def test_an_old_transcript_does_not_name_the_probe(tmp_path):
    plan = {**UNNAMED, "ram2": _unnamed("ram", oldLog=True)}
    code, record, _ = _run(_bench(tmp_path, **plan))
    assert code == 2 and "the probe is not known in every run" in record["reasons"]


def test_a_probe_value_that_one_command_leaves_out_is_no_change(tmp_path):
    left_out = {"set": {f"{BOARD}/probe": {"serial": SERIAL, "usbPath": None}}}
    code, _, text = _run(_bench(tmp_path, ram=left_out), "--stage", "ram")
    assert code == 3 and "| Probe | the same serial number in every run |" in text


def test_a_usb_path_in_every_run_is_enough(tmp_path):
    serial_at = {s: f"{path}/serial" for s, path in PROBE_AT.items()}
    plan = {s: {"set": {path: None}, "sn": ""} for s, path in serial_at.items()}
    code, record, text = _run(_bench(tmp_path, **plan), "--write-flash")
    assert code == 3, record["reasons"]
    assert "| Probe | the same USB path in every run |" in text


def test_probes_that_share_a_serial_number_differ_in_their_usb_path(tmp_path):
    """Without a USB path from tan nothing tells them apart; the docs say so."""
    plan = {"connections3": {"set": {"data/probe/usbPath": "3-4.3"}}}
    code, record, _ = _run(_bench(tmp_path, **plan), "--stage", "connections")
    assert code == 1 and _of(record, "connections")[1]["result"] == "another board or probe"


@pytest.mark.parametrize("given", [
    ["--probe-serial", SERIAL], [f"--probe-serial={SERIAL}"], [f"--ram-arg=--probe-serial={SERIAL}"],
    ["--ram-arg=--probe-serial", f"--ram-arg={SERIAL}"],
])
def test_the_serial_number_is_in_no_output(tmp_path, capsys, given):
    firmware = {"firmware": f"J-Link {SERIAL}"}
    code, record, text = _run(_bench(tmp_path, ram=firmware), *given)
    output = capsys.readouterr()
    assert NUMBER not in text + json.dumps(record) + output.out + output.err
    assert "--probe-serial" in " ".join(record["arguments"])


def test_the_serial_number_is_in_no_error_message(tmp_path, monkeypatch, capsys):
    def broken(*args):
        raise ValueError(f"probe {SERIAL}")

    monkeypatch.setattr(brt, "judge", broken)
    code, record, text = _run(_bench(tmp_path))
    assert code == 2 and "ValueError" in record["details"][0]
    assert NUMBER not in text + json.dumps(record) + capsys.readouterr().out
