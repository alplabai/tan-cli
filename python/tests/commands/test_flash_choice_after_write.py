# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: a later entry of `tan flash` that cannot choose its probe, after an entry that wrote. As in
`test_flash_listing_after_write`, the message then does not say to run the command again or to unplug a
probe. No hardware, and every J-Link here is a function in this process."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_west, jlink_missing, jlink_notes, jlink_runner
from tan.commands import jlink_choice as choice
from tan.commands.flash_sessions import Sessions
from tan.core import jlink_lease_messages, jlink_session as js
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError, probe_set, resolve_probe_selection
from tan.core.jlink_words import kept
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_listing_after_write import (
    EARLIER, NOTHING, THE_REST, WRAPPER_FIRST, _again_outside_rerun, _can_work, _step,
)
from tests.commands.test_flash_probe_selection import _NO_SERIAL_ARGS, C, _Jlink
from tests.commands.test_flash_write_guard import _two_slices

OTHER, TWIN = JLinkProbe("3-4.9", "000999000002"), JLinkProbe("3-4.9", C.serial)
BY_SERIAL = {"cli_serial": C.serial}
FOUND = "Found: {}."
MISSING = (f"The J-Link probe at USB path {C.usb_path} with serial {C.serial}, which an earlier command used, has "
           f"not come back to USB, and the one at USB path 3-4.9 with serial {OTHER.serial} can be on another board.")

#: name -> probes on USB, options, what is left of the message after a write
CASES = {
    "no such serial": ([], BY_SERIAL, (
        f"There is no J-Link probe with serial {C.serial}. Check the serial and the cable. Found: none.")),
    "no such path": ([OTHER], {"cli_usb_path": C.usb_path}, (
        f"There is no J-Link probe at USB path {C.usb_path}. Check the path and the cable. Found: 3-4.9 "
        "(serial 999000002).")),
    "a twin": ([C, TWIN], BY_SERIAL, (
        f"Several J-Link probes have the serial {C.serial}. Choose one with --probe-usb-path and a J-Link "
        "wrapper that shows only that probe. Found: ")),
    "a twin, no option": ([C, TWIN], {}, (
        "Several J-Link probes with the same serial are connected and tan cannot tell which one to use. "
        "Choose one with --probe-usb-path and a J-Link wrapper that shows only that probe. Found: ")),
    "two probes": ([C, OTHER], {}, (
        f"{js.SENTENCES[js.Cause.SEVERAL_PROBES]} Found: ")),
    "missing": ([OTHER], {}, MISSING),
    "unreadable": (None, {}, (
        "tan cannot read x, so it does not know which probe is connected. Correct that.")),
}


def _refused(name):
    probes, named, wanted = CASES[name]
    selection = resolve_probe_selection(probes, cli_usb_path=named.get("cli_usb_path"),
                                        cli_serial=named.get("cli_serial"), manifest_serial=None)
    if name == "missing":
        selection = replace(selection, refusal_code="ambiguous", missing=(C.serial, C.usb_path))
    if name == "unreadable":
        selection = replace(selection, refusal_code="not-found", refusal="cannot read x")
    assert selection.refusal_code is not None
    return selection, probe_set(probes), wanted


def _ctx(probes, wrote, block):
    """After an entry with a write session."""
    ctx = SimpleNamespace(
        sessions=Sessions(), enumerate_probes=lambda: probes or [], raw=(), capture=True)
    if wrote:
        ctx.sessions.new_entry({"jlink": block})
        ctx.sessions.listed_probe = C.serial, C.usb_path, True
        ctx.sessions.look("MRAM write", js.Kind.MRAM_WRITE, js.Outcome.OK, None, 0, 1)
    return ctx


@pytest.mark.parametrize("name", CASES)
@pytest.mark.parametrize("proven", [True, False])
def test_the_message_after_a_write_of_an_earlier_entry(name, proven):
    selection, snapshot, wanted = _refused(name)
    ctx = _ctx(CASES[name][0], True, {"verification": "readback-verified"} if proven else {})
    said = choice.before_a_write(selection, snapshot, ctx, {"jlink": {}})
    _can_work(said)
    assert said.startswith(wanted), said
    shared = "twin" in name  # and then tan knows that the number alone is not enough
    option = f" --probe-usb-path {C.usb_path} --probe-serial {C.serial}" if shared else (
        f" --probe-serial {C.serial}")
    end = (f"{NOTHING} {THE_REST}" if proven else
           f"{EARLIER} {NOTHING} {_step(option, WRAPPER_FIRST if shared else '')}")
    assert said.endswith(end), said


@pytest.mark.parametrize("name", CASES)
def test_without_a_write_the_message_stays(name):
    selection, snapshot, _wanted = _refused(name)
    ctx = _ctx([], False, {})
    said = choice.before_a_write(selection, snapshot, ctx, {})
    run = " In place of `tan run`, use `tan flash` with that option."
    assert said == f"{choice.selection_words(selection, snapshot)}{run if name == 'missing' else ''}"
    assert NOTHING not in said
    ctx.raw = ("x@0",)  # only `tan flash` has it
    assert choice.before_a_write(selection, snapshot, ctx, {}) == str(choice.selection_words(selection, snapshot))


@pytest.mark.parametrize("proven", [True, False])
def test_a_later_west_entry_with_the_other_board_alone(monkeypatch, proven):
    ctx = _ctx([OTHER], True, {"verification": "readback-verified"} if proven else {})
    selection = replace(resolve_probe_selection([OTHER], cli_usb_path=None, cli_serial=None, manifest_serial=None),
                        refusal_code="ambiguous", missing=(C.serial, C.usb_path))
    monkeypatch.setattr(jlink_missing, "chosen", lambda *_a, **_k: (selection, [OTHER]))
    out = flash_west.run(None, ctx, "app", {"west": {"runner": "jlink"}})
    assert not out.started and out.probe_refusal == "ambiguous"
    _can_work(out.stderr)
    end = f"{NOTHING} {THE_REST}" if proven else f"{EARLIER} {NOTHING} {_step(f' --probe-serial {C.serial}')}"
    assert out.stderr == f"{MISSING} {end}"
    ctx = _ctx([OTHER], True, {})
    ctx.sessions.wrote_probe = None  # then no probe is named for the read, and not the one that is there
    assert "--out FILE` and compare" in flash_west.run(None, ctx, "app", {"west": {"runner": "jlink"}}).stderr


def test_a_whole_run_with_a_later_west_entry(tmp_path, monkeypatch):
    """A Flow D entry writes, its probe goes away, and the next entry is a `west flash` with J-Link."""
    text = Path.write_text

    def write_text(self, said, *a, **k):
        if self.name == "system-manifest.yaml":
            said = said.replace("helper_mcus:", """- {core_id: z_west, os: zephyr, output_artefact: a.bin, status: ok,
   flash_method: zephyr_west_flash, flash_args: {runner: jlink}}
helper_mcus:""")
        return text(self, said, *a, **k)

    monkeypatch.setattr(Path, "write_text", write_text)
    west = tmp_path / "faketools" / ("west.exe" if os.name == "nt" else "west")
    west.parent.mkdir()
    west.touch(mode=0o755)
    _Jlink(monkeypatch, [C.serial])
    real, seen = flash_west._guard, [C]

    def guard(*a):
        jlink_notes.left_early((C.serial, C.usb_path), broken=True)
        seen[:] = [OTHER]
        return real(*a)

    monkeypatch.setattr(flash_west, "_guard", guard)
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: pytest.fail("west was started"))
    monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
    out = _flow_d_run(tmp_path, monkeypatch, flash_args=_NO_SERIAL_ARGS, probe_kwargs={
        "probe_serial": None, "enumerate_probes": lambda: list(seen)})
    first, second = out[1]["entries"]
    assert (first["status"], second["status"]) == ("ok", "failed"), second["message"]
    assert [i.code for i in out[2] if i.severity == "error"] == ["flash.probe-ambiguous"]
    assert "flash.west-jlink-unchecked" not in [i.code for i in out[2]]
    _can_work(second["message"])
    assert f"{MISSING} {NOTHING} {THE_REST}" in second["message"], second["message"]


def test_the_probe_that_is_there_is_not_named_as_the_one_that_wrote():
    """Without a list of the probes before the write, tan does not know which one wrote."""
    selection, snapshot, _wanted = _refused("missing")
    ctx = _ctx([OTHER], True, {})
    ctx.sessions.wrote_probe = None
    assert "--out FILE` and compare" in choice.before_a_write(selection, snapshot, ctx, {})


def test_every_part_that_says_to_run_again_is_marked():
    for source in (choice.selection_words, jlink_lease_messages.another_is_there):
        assert _again_outside_rerun(source) in ([], ["Connect the first one again and run the command again, or"])
    selection, snapshot, _ = _refused("missing")
    assert kept(choice.selection_words(selection, snapshot)) == MISSING


@pytest.mark.parametrize("later, code", [([], "flash.probe-not-found"), ([C, TWIN], "flash.probe-ambiguous")])
def test_a_whole_run(tmp_path, monkeypatch, later, code):
    """Two entries with the option --probe-serial. The probe is pulled, or its twin comes, in between."""
    _two_slices(monkeypatch)
    _Jlink(monkeypatch, [C.serial])
    real, entries = flash_cmd._flash_entry, []

    def entry(*a, **k):
        entries.append(1)
        return real(*a, **k)

    monkeypatch.setattr(flash_cmd, "_flash_entry", entry)
    out = _flow_d_run(tmp_path, monkeypatch, flash_args=_NO_SERIAL_ARGS, probe_kwargs={
        "probe_serial": C.serial, "enumerate_probes": lambda: [C] if len(entries) < 2 else later})
    first, second = out[1]["entries"]
    assert (first["status"], second["status"]) == ("ok", "failed")
    assert [i.code for i in out[2] if i.severity == "error"] == [code]
    _can_work(second["message"])
    assert second["message"].endswith(f"{NOTHING} {THE_REST}"), second["message"]


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="--raw needs POSIX")
def test_raw_uses_the_same_words(tmp_path, monkeypatch):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    monkeypatch.setattr(Sessions, "written", property(lambda _self: True))
    out = raw._run(tmp_path, raw._specs(paths), probe_usb_path=None, probe_serial=C.serial,
                   enumerate_probes=lambda: [])
    said = out[1]["entries"][0]["message"]
    _can_work(said)
    assert said.endswith(f"{NOTHING} {THE_REST}"), said
