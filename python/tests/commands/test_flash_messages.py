# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash` says the same as `tan probe` and `tan reset` when J-Link or the board is
not there: one sentence with what is wrong, one with what to do next. Each test runs the whole command
and compares the whole text. "recorded" text is from `fixtures/jlink_transcripts`; no hardware."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_write_guard
from tan.commands.flash_sessions import Sessions
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError
from tan.core.jlink_session import Cause
from tests.commands import jlink_double
from tests.commands import test_flash_ram as ram
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import Board
from tests.commands.flow_d_transcripts import HALTED, STOPPED_AT_HALT, is_halt_check
from tests.commands.test_flash_chip_changed import CHIP, OTHER, _known
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_ram_session_retry import ScriptedJlink
from tests.commands.test_flash_sector_guard import JLink, _flash
from tests.commands.test_flash_write_guard import ARMED, _O, _kinds, _sessions, _two_slices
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


def _fails_in(monkeypatch, tmp_path, failing, text, usb, **kw):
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
    return seen, out


def _one_fails(*args, **kw):
    seen, out = _fails_in(*args, **kw)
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


# ── the chip ID was read, and the next check before the write reads none ─────

FIRST = "alif_mram_jlink[m55_he]: "
SECOND = ("m55_hp: not started, nothing was written for it, because tan could not confirm that the expected "
          "chip was still connected for m55_he. First do what the message for m55_he says.")
#: Without a known cause, or with another ID.
CHANGED = ("the chip ID check read 0x4C013477, but the halt check after it read {}. The board or its "
           "connection changed in between. Check that the right board is connected and that its cable sits "
           "firmly, and run the same command again; if several boards are connected, choose the probe with "
           "--probe-serial, or on Linux with --probe-usb-path.")


def _refused(out, said, seen=None):
    """Only the message names the cause: the JSON fields say the same as without one."""
    first, second = out[1]["entries"]
    assert first["message"] == FIRST + said
    assert (second["status"], second["message"]) == ("skipped", SECOND)
    check = first["jlink"]["haltCheck"]
    assert check["chipChanged"] is True and check["dpidr"] == seen
    assert check["reason"] == CHANGED.format(seen or "no chip ID")
    assert first["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert "flash.entry-failed" in [issue.code for issue in out[2]]


@VERSIONS
@pytest.mark.parametrize("name,said", [("no-power", NO_POWER), ("probe-busy", BUSY)])
def test_no_id_after_a_good_one_names_the_cause(tmp_path, monkeypatch, version, name, said):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, halt=_answer(version, name), flash_args=ARMED,
                          real_preflight=True)
    assert out[0] == 1 and _kinds(seen) == ["id", "halt"]
    _refused(out, said + NOTHING)


@pytest.mark.parametrize("text,seen", [("", None), (f"Found SW-DP with ID {OTHER}\n", OTHER),
                                       (f"VTref=0.000V\nFound SW-DP with ID {OTHER}\n", OTHER)])
def test_no_known_cause_or_another_id_after_a_good_one(tmp_path, monkeypatch, text, seen):
    _two_slices(monkeypatch)
    kinds, out = _sessions(
        tmp_path, monkeypatch, halt=_O(success=True, stdout=text + HALTED + DONE, returncode=0),
        flash_args=ARMED, real_preflight=True)
    assert out[0] == 1 and _kinds(kinds) == ["id", "halt"]
    _refused(out, "Nothing was written for this entry: " + CHANGED.format(seen or "no chip ID"), seen)


BACK = ("J-Link lost the probe during the check, but it is on USB again. Check its USB cable and run the same "
        "command again.")
MOVED = ("The J-Link probes on USB changed after tan selected one. Check which board is connected and run the "
         "command again. Before: 1-2 (serial 999000001). Now: 1-2 (serial 999000002).")
SWAPPED = JLinkProbe("1-2", TWO.serial)
NOT_FOUND = "J-Link>connect\nNo emulators connected\n" + DONE


@posix
@pytest.mark.parametrize("usb,said", [
    (lambda _failed: [ONE], BACK), (lambda failed: [SWAPPED] if failed else [ONE], MOVED)],
    ids=["still there", "another one"])
def test_a_probe_that_is_back_after_a_good_id(tmp_path, monkeypatch, usb, said):
    """J-Link had opened it, so its user may open USB devices."""
    _two_slices(monkeypatch)
    seen, out = _fails_in(monkeypatch, tmp_path, "halt", NOT_FOUND, usb, flash_args=ARMED,
                          real_preflight=True)
    assert seen == ["id", "halt"]
    _refused(out, said + NOTHING)


@posix
@pytest.mark.parametrize("known,said", [
    (True, BACK),
    (False, f"The probe with serial {raw.SERIAL} is on USB, but J-Link does not find it. Check that your user "
            "may open USB devices (the SEGGER udev rules), then run the command again.")])
def test_raw_with_a_probe_that_is_back(tmp_path, monkeypatch, known, said):
    if known:
        _known(monkeypatch)
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch, halt_out=NOT_FOUND)
    out = raw._run(tmp_path, raw._specs(paths))
    assert out[0] == 1 and fake.kinds() == []
    assert _entry(out)["message"] == f"mram_raw[m55_he]: {said} No --raw region was written."


def test_no_power_is_no_cause_when_the_chip_answered_without_it(tmp_path, monkeypatch):
    """A debug cable without the VTref line: J-Link measures 0 V, whatever the board does."""
    _two_slices(monkeypatch)
    good = _O(success=True, stdout=DP_OK.stdout.replace("1.780", "0.000"), returncode=0)
    seen, out = _sessions(tmp_path, monkeypatch, id_check=good, halt=_answer("V10.16", "no-power"),
                          flash_args=ARMED, real_preflight=True)
    assert out[0] == 1 and _kinds(seen) == ["id", "halt"]
    _refused(out, "Nothing was written for this entry: " + CHANGED.format("no chip ID"))


@posix
def test_a_probe_that_is_gone_after_a_good_id(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    seen, out = _fails_in(
        monkeypatch, tmp_path, "halt", "J-Link>connect\nNo emulators connected\n" + DONE,
        lambda failed: [] if failed else [ONE], flash_args=ARMED, real_preflight=True)
    assert seen == ["id", "halt"]
    _refused(out, LOST + NOTHING)


@posix
@VERSIONS
@pytest.mark.parametrize("name,said", [("no-power", NO_POWER), ("probe-busy", BUSY)])
def test_raw_after_a_good_id(tmp_path, monkeypatch, version, name, said):
    _known(monkeypatch)
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch, halt_out=recorded(version, name).stdout)
    out = raw._run(tmp_path, raw._specs(paths))
    assert out[0] == 1 and fake.kinds() == []
    assert _entry(out)["message"] == f"mram_raw[m55_he]: {said} No --raw region was written."
    assert _entry(out)["jlink"]["haltCheck"]["chipChanged"] is True


#: An earlier flash is open.
OPEN = {"openBackups": {"records": [{"path": "kept", "writeGood": False, "onlyErased": False}]}}
KEEP_IT_ON = ("Nothing was written for this entry: J-Link could not connect to the probe, so tan could not read "
              "the ID of the chip. Wait a few seconds and run the same command again; if that does not help, "
              "check the USB cable of the probe and choose the probe with --probe-serial, or on Linux with "
              "--probe-usb-path.")


def _refusal(outcome, block, guard=None):
    """What the halt check says after a good chip ID check."""
    ctx = SimpleNamespace(stopped_by=[], ctrl_c_in=[], sessions=Sessions(), sdk_root=None, sku=None)
    said = flash_write_guard._halt_result(
        outcome, ctx, "e", messages.FLOW_D, {"idCheck": {"dpidr": CHIP}, **block}, (), 1, {"tries": 1},
        guard=guard)
    assert ctx.stopped_by == [("e", messages.STOP_CHIP)]
    return said


@VERSIONS
@pytest.mark.parametrize("name,said", [
    ("no-power", "The board has no power (target voltage 0.0 V), so tan wrote nothing for this entry. Check "
                 "that the board is switched on and that the debug cable is connected, and run the same "
                 "command again. If that fails too, tan cannot repair the board: do not switch it off, and "
                 "contact Alp Lab support with kept."),
    ("probe-busy", BUSY + NOTHING), ("wrong-serial", KEEP_IT_ON)])
def test_no_id_after_a_good_one_with_an_open_flash(version, name, said):
    """The board may hold an incomplete program from a flash before this one."""
    assert _refusal(_answer(version, name), OPEN) == f"{messages._MAY_BE_INCOMPLETE} {said}"


@VERSIONS
def test_a_probe_that_read_an_id_was_found(version):
    """Also when tan has listed no probe: J-Link cannot open it now."""
    assert _refusal(_answer(version, "wrong-serial"), {}) == NOT_OPENED + NOTHING


@pytest.mark.parametrize("now,said", [
    (ONE, KEEP_IT_ON), (SWAPPED, MOVED + NOTHING), (None, LOST + NOTHING)])
def test_a_probe_that_was_lost_with_an_open_flash(now, said):
    """Nobody is told to unplug it: the board must stay switched on."""
    guard = SimpleNamespace(
        snapshot=frozenset({("1-2", "999000001")}), enumerate_probes=lambda: [now] if now else [],
        serial_seen=ONE.serial, selection=SimpleNamespace(serial=ONE.serial, usb_path="1-2"))
    outcome = _O(success=False, stdout=NOT_FOUND, returncode=1)
    assert _refusal(outcome, OPEN, guard) == f"{messages._MAY_BE_INCOMPLETE} {said}"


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
        "Several J-Link probes have the same serial, and J-Link cannot tell them apart without a wrapper that "
        "shows only the wanted one. The data of this write may be on the board, but it is not proven. Keep the "
        "board switched on, and read the data with `tan probe dump ADDR LENGTH --out FILE` and compare it; do "
        "not start another flash before that.")


@posix
def test_a_probe_that_was_lost_during_a_probe_command(tmp_path, monkeypatch):
    bench = Bench(tmp_path, monkeypatch)
    bench.probes = None
    bench.listings = [bench.listings[0], type(DP_OK)(DONE, returncode=0)]
    rc, data, issues = bench.run("identify --attach")
    assert rc == 1 and data["connection"]["cause"] == "probe-lost" and error(issues).message == LOST, (
        data["connection"], issues)


NO_J_LINK = (
    "No J-Link binary was found in a trusted location: --jlink, TAN_JLINK, PATH or a SEGGER install root "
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
