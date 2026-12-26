# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash` says the same as `tan probe` and `tan reset` when J-Link or the board is
not there: one sentence with what is wrong, one with what to do next. Each test runs the whole command
and compares the whole text. "recorded" text is from `fixtures/jlink_transcripts`; no hardware."""
from __future__ import annotations

import os

import pytest

from tan.commands import flash_cmd
from tan.core import jlink_session as js
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError
from tan.core.jlink_session import Cause
from tests.commands import jlink_double
from tests.commands import test_flash_ram as ram
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import Board
from tests.commands.flow_d_transcripts import STOPPED_AT_HALT, is_halt_check
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_ram_session_retry import ScriptedJlink
from tests.commands.test_flash_sector_guard import JLink, _flash
from tests.commands.test_flash_write_guard import ARMED, _O, _kinds, _sessions
from tests.commands.test_jlink_messages import DONE, DP_OK, SERIAL, Bench, error, recorded

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX executables")
VERSIONS = pytest.mark.parametrize("version", ["V9.74", "V10.16"])
HEAD = "alif_mram_jlink[m55_hp]: "
NOTHING = " Nothing was written for this entry."
SAME = "000999000003"
ONE, TWO = JLinkProbe("1-2", "000999000001"), JLinkProbe("1-3", "000999000002")
TWINS = [JLinkProbe("1-2", SAME), JLinkProbe("1-3", SAME)]

NO_PROBE = "No J-Link probe was found. Connect the probe over USB and run the command again."
NO_POWER = ("The probe works, but the board has no power (target voltage 0.0 V). Switch the board on, check "
            "the debug cable and run the command again.")
BUSY = ("Another program seems to use the J-Link probe. Close it, for example OpenOCD or another "
        "debugger, and run the command again.")
NOT_OPENED = ("J-Link found the probe but could not open it. Close other programs that use it, or unplug "
              "it and plug it in, then run the command again.")
LOST = "The J-Link probe is no longer on USB. Check its cable and run the command again."
SEVERAL = "Several J-Link probes are connected and tan cannot tell which one to use. "


def _listed(*serials):
    return "".join(f"J-Link[{n}]: Connection: USB, Serial number: {serial}, ProductName: J-Link\n"
                   for n, serial in enumerate(serials))


def _answer(version, name):
    return _O(success=True, stdout=recorded(version, name).stdout, returncode=0)


def _entry(out):
    return out[1]["entries"][0]


class _Lists:
    """Every J-Link list, one after another; any other session fails the test."""

    def __init__(self, monkeypatch, *lists):
        self.lists, self.started = list(lists), 0
        jlink_double.put(monkeypatch, self._start)

    def _start(self, _argv, script, *_a, **_k):
        assert "ShowEmuList" in script
        self.started += 1
        text = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
        return _O(success=True, stdout=text, returncode=0)


# ── no probe, no power, a busy probe ────────────────────────────────────────


@VERSIONS
@pytest.mark.parametrize("name,said", [
    ("no-power", NO_POWER), ("probe-busy", BUSY), ("wrong-serial", NO_PROBE)])
def test_the_check_of_the_chip(tmp_path, monkeypatch, version, name, said):
    """No USB list here: tan has not seen a probe, so J-Link that opens none has none."""
    seen, out = _sessions(tmp_path, monkeypatch, id_check=_answer(version, name), flash_args=ARMED,
                          real_preflight=True)
    assert out[0] == 1 and set(_kinds(seen)) == {"id"}
    assert _entry(out)["message"] == HEAD + said + NOTHING


@VERSIONS
@pytest.mark.parametrize("name,said", [
    ("no-power", NO_POWER), ("probe-busy", BUSY), ("wrong-serial", NO_PROBE)])
def test_the_check_that_halts_the_core(tmp_path, monkeypatch, version, name, said):
    """A build that names no chip ID: this check is the first session."""
    seen = []
    jlink_double.put(monkeypatch, lambda _argv, script, *_a, **_k: (
        seen.append(script), _answer(version, name))[1])
    out = _flow_d_run(tmp_path, monkeypatch)
    assert out[0] == 1 and seen and all(is_halt_check(script) for script in seen)
    assert _entry(out)["message"] == HEAD + said + NOTHING


@posix
@VERSIONS
@pytest.mark.parametrize("name,said", [
    ("no-power", NO_POWER), ("probe-busy", BUSY), ("wrong-serial", NOT_OPENED)])
def test_raw(tmp_path, monkeypatch, version, name, said):
    """Here tan has seen the probe, so one that does not open is there."""
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch, halt_out=recorded(version, name).stdout)
    out = raw._run(tmp_path, raw._specs(paths))
    assert out[0] == 1 and fake.kinds() == []
    assert _entry(out)["message"] == f"mram_raw[m55_he]: {said} No --raw region was written."


@posix
@VERSIONS
@pytest.mark.parametrize("name,said", [
    ("no-power", NO_POWER), ("probe-busy", BUSY), ("wrong-serial", NOT_OPENED)])
def test_ram(tmp_path, monkeypatch, version, name, said):
    ram._setup(tmp_path, monkeypatch)
    text = recorded(version, name).stdout
    fake = ScriptedJlink(monkeypatch, preflight=[(text, 0)], emulators=[SERIAL])
    out = ram._run(tmp_path)
    assert out[0] == 1 and {fake.kind(s) for s in fake.scripts} == {"preflight"}
    assert _entry(out)["message"].split(" [preflight: ")[0] == (
        f"ram_run[m55_he]: {said} Nothing was loaded.")


def test_no_probe_in_the_list_of_j_link(tmp_path, monkeypatch):
    """tan cannot list USB devices on Windows and macOS."""
    fake = _Lists(monkeypatch, "")
    out = _flow_d_run(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: None})
    assert out[0] == 1 and fake.started > 0 and _entry(out)["message"] == NO_PROBE


# ── several probes ──────────────────────────────────────────────────────────


def _raise():
    raise ProbeEnumerationError("1-2: Permission denied")


@pytest.mark.parametrize("probes,options,said", [
    ([ONE, TWO], {}, SEVERAL + "Choose one with --probe-usb-path or --probe-serial. Found: 1-2 (serial "
                               "999000001), 1-3 (serial 999000002)."),
    (TWINS, {}, "Several J-Link probes with the same serial are connected and tan cannot tell which one "
                "to use. Unplug the others, or choose one with --probe-usb-path and a J-Link wrapper that "
                "shows only that probe. Found: 1-2 (serial 999000003), 1-3 (serial 999000003)."),
    (TWINS, {"probe_serial": SAME},
     f"Several J-Link probes have the serial {SAME}. Unplug the others, or choose one with "
     "--probe-usb-path and a J-Link wrapper that shows only that probe. Found: 1-2 (serial 999000003), "
     "1-3 (serial 999000003)."),
    ([ONE], {"probe_serial": "7"},
     "There is no J-Link probe with serial 7. Check the serial and the cable, then run the command "
     "again. Found: 1-2 (serial 999000001)."),
    (None, {"probe_usb_path": "1-2"},
     "tan cannot find a probe by USB path on this computer, so --probe-usb-path 1-2 does not work here. "
     "Use --probe-serial."),
    (_raise, {}, "tan cannot read the USB device tree reliably (1-2: Permission denied), so it does not "
                 "know which probe is connected. Correct that and run the command again.")])
def test_a_choice_that_is_open_starts_no_j_link(tmp_path, monkeypatch, probes, options, said):
    fake = _Lists(monkeypatch, "")
    out = _flow_d_run(tmp_path, monkeypatch, probe_kwargs={
        "enumerate_probes": probes if callable(probes) else lambda: probes, **options})
    assert out[0] == 1 and fake.started == 0 and _entry(out)["message"] == said


@posix
def test_raw_and_ram_say_the_same(tmp_path, monkeypatch):
    said = SEVERAL + ("Choose one with --probe-usb-path or --probe-serial. Found: 1-2 (serial 999000001), "
                      "1-3 (serial 999000002).")
    ram._setup(tmp_path, monkeypatch)
    fake = ram.FakeJlink(monkeypatch)
    out = ram._run(tmp_path, enumerate_probes=lambda: [ONE, TWO])
    assert out[0] == 1 and fake.order == [] and _entry(out)["message"] == said
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    lists = _Lists(monkeypatch, "")
    out = raw._run(tmp_path, raw._specs(paths), probe_usb_path=None, enumerate_probes=lambda: [ONE, TWO])
    assert out[0] == 1 and lists.started == 0 and _entry(out)["message"] == said


@pytest.mark.parametrize("serials,said", [
    ((ONE.serial, TWO.serial),
     SEVERAL + f"Choose one with --probe-serial. Found: {ONE.serial}, {TWO.serial}."),
    ((SAME, SAME), "Several J-Link probes have the same serial, and J-Link cannot tell them apart. Unplug "
                   "the others, or use a J-Link wrapper that shows only the wanted probe. Found: "
                   f"{SAME}, {SAME}.")])
def test_several_probes_in_the_list_of_j_link(tmp_path, monkeypatch, serials, said):
    _Lists(monkeypatch, _listed(*serials))
    out = _flow_d_run(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: None})
    assert out[0] == 1 and _entry(out)["message"] == said


# ── a probe that goes away, and no J-Link at all ────────────────────────────


@posix
def test_a_probe_that_was_lost_before_the_write(tmp_path, monkeypatch):
    seen = []

    def start(_argv, script, *_a, **_k):
        if "ShowEmuList" not in script:
            seen.append(script)
            return _O(success=True, stdout=DP_OK.stdout, returncode=0)
        return _O(success=True, stdout="" if seen else _listed(ONE.serial), returncode=0)

    jlink_double.put(monkeypatch, start)
    out = _flow_d_run(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True,
                      probe_kwargs={"enumerate_probes": lambda: None})
    assert out[0] == 1 and not any("loadbin" in script for script in seen)
    assert _entry(out)["message"] == LOST


def _one_fails(monkeypatch, tmp_path, failing, text, usb, **kw):
    """`failing`: the kind of session (`id` or `halt`) that J-Link ends with `text`. The list always shows
    the probe. `usb(failed)`: the probes that tan sees on USB."""
    seen, board = [], Board()

    def start(_argv, script, *_a, **_k):
        if "ShowEmuList" in script:
            return _O(success=True, stdout=_listed(ONE.serial), returncode=0)
        assert "loadbin" not in script
        seen.append("halt" if is_halt_check(script) else "id")
        if seen[-1] == failing:
            return _O(success=False, stdout=text, returncode=1)
        return board.answer(script, _O(success=True, stdout=DP_OK.stdout, returncode=0))

    jlink_double.put(monkeypatch, start)
    out = _flow_d_run(tmp_path, monkeypatch, probe_kwargs={
        "enumerate_probes": lambda: usb(failing in seen)}, **kw)
    assert out[0] == 1
    return seen, _entry(out)["message"]


@posix
@pytest.mark.parametrize("failing,kw", [
    ("id", {"flash_args": ARMED, "real_preflight": True}), ("halt", {})])
@pytest.mark.parametrize("usb,said", [
    (lambda _failed: [ONE], f"The probe with serial {ONE.serial} is on USB, but J-Link does not find it. Check "
                            "that your user may open USB devices (the SEGGER udev rules), then run the "
                            "command again."),
    (lambda failed: [] if failed else [ONE], LOST),
    (lambda _failed: None, LOST)], ids=["still there", "gone", "tan cannot see USB"])
def test_a_probe_that_j_link_loses_in_a_check(tmp_path, monkeypatch, failing, kw, usb, said):
    """tan says that the probe is gone only when it does not see it on USB itself, or cannot look."""
    seen, message = _one_fails(
        monkeypatch, tmp_path, failing, "J-Link>connect\nNo emulators connected\n" + DONE, usb, **kw)
    assert seen == [failing] and message == HEAD + said + NOTHING


@posix
@pytest.mark.parametrize("text,said", [
    ("Found SW-DP with ID 0x4C013477\n" + STOPPED_AT_HALT, "The core did not halt in 3 tries, so tan wrote "
                                                          "nothing for this entry. "),
    ("Found SW-DP with ID 0x4C013477\nCannot connect to target.\n" + DONE,
     "J-Link could not connect to the core with the device PART_PROFILE, so tan wrote nothing for this "
     "entry. "),
    ("Cannot connect to target.\n" + DONE, NO_POWER + NOTHING)])
def test_a_chip_that_answers_has_power(tmp_path, monkeypatch, text, said):
    """Whatever VTref reads, for example with a cable that lacks that line."""
    _seen, message = _one_fails(
        monkeypatch, tmp_path, "halt", "VTref=0.000V\n" + text, lambda _failed: None)
    assert message.startswith(HEAD + said) and ("has no power" in message) == (NO_POWER in said)


@posix
def test_probes_with_one_serial_after_a_write(tmp_path, monkeypatch):
    """The board of this run can be at one of "the others", so nobody is told to unplug them."""
    fake = JLink(monkeypatch, emulators=(SAME,))

    def after(_n, script, _board, _text):
        if "loadbin" in script:
            fake.emulators = (SAME, SAME)

    fake.after = after
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: None})
    assert fake.kinds == ["read", "write"] and _entry(out)["jlink"]["bootProbe"]["reason"] == (
        "Several J-Link probes have the same serial, and J-Link cannot tell them apart. Use a J-Link "
        f"wrapper that shows only the wanted probe. Found: {SAME}, {SAME}.")


@posix
def test_a_probe_that_was_lost_during_a_probe_command(tmp_path, monkeypatch):
    bench = Bench(tmp_path, monkeypatch)
    bench.probes = None
    bench.listings = [bench.listings[0], type(DP_OK)(DONE, returncode=0)]
    rc, data, issues = bench.run("identify --attach")
    assert rc == 1 and data["connection"]["cause"] == "probe-lost" and error(issues).message == LOST, (
        data["connection"], issues)


NO_J_LINK = (
    "no J-Link binary found in a trusted location: --jlink, TAN_JLINK, PATH or a SEGGER install root "
    "(/opt/SEGGER/*, /Applications/SEGGER/*, Program Files\\SEGGER). Install the SEGGER J-Link software, "
    "or name the program with --jlink.")


@posix
@pytest.mark.parametrize("how", ["flash", "raw", "ram", "probe", "reset"])
def test_no_j_link_on_this_computer(tmp_path, monkeypatch, how):
    assert js.SENTENCES[Cause.JLINK_MISSING] == NO_J_LINK
    (tmp_path / "none").mkdir()
    empty = str(tmp_path / "none")
    if how in ("probe", "reset"):
        bench = Bench(tmp_path, monkeypatch)
        monkeypatch.setenv("PATH", empty)
        said = error(bench.run("identify" if how == "probe" else "reset")[2]).message
        assert said == NO_J_LINK and bench.sent == []
        return
    if how == "flash":
        monkeypatch.setattr(flash_cmd, "resolve_jlink", lambda *_a, **_k: None)
        out = _flow_d_run(tmp_path, monkeypatch)
    else:
        module = raw if how == "raw" else ram
        made = module._setup(tmp_path, monkeypatch)
        monkeypatch.setenv("PATH", empty)
        out = (raw._run(tmp_path, raw._specs(made[1])) if how == "raw" else ram._run(tmp_path))
    head = {"flash": "flash: slice 'm55_hp' backend 'alif_mram_jlink'", "raw": "mram_raw[m55_he]",
            "ram": "ram_run[m55_he]"}[how]
    assert out[0] == 1 and _entry(out)["message"] == f"{head}: {NO_J_LINK}"


@posix
def test_a_named_j_link_that_is_no_file(tmp_path, monkeypatch):
    named = str(tmp_path / "gone")
    out = _flow_d_run(tmp_path, monkeypatch, probe_kwargs={"jlink_path": named})
    assert out[0] == 1 and _entry(out)["message"] == (
        f"flash: slice 'm55_hp' backend 'alif_mram_jlink': --jlink names {named}, which is no file. Point "
        "--jlink at SEGGER's JLinkExe (JLink.exe on Windows) or at a wrapper for it.")
