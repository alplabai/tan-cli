# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1754: where the address of the watchdog comes from, and what the user hears about the cores.
No J-Link and no stand-in for one."""
from __future__ import annotations

import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tan.commands import flash_ram, flash_ram_halt, flash_stopped, flash_watchdog
from tan.commands import flash_ram_sessions as ram_sessions
from tan.commands.flash_old_records import Refused
from tan.core import flash_backup as backup
from tan.core import flow_d_power_advice as power_advice
from tan.core import ram_run, watchdog
from tan.core.atoc_table import EMPTY, FLAG_BOOT, OK, AtocEntry, AtocTable
from tan.core.flash_plan import FlashPlan
from tan.core.flow_d_messages import State, Write
from tan.core.sector_pad import Region
from tests.core.test_watchdog import BLOCK, HE, PLAIN, recorded, session

LEFT_OFF = (
    " The watchdog of the old program is off until the next restart; if the program needs it, run "
    "`tan reset`.")


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """An SDK with the metadata of alp-sdk#3302: on the E4 only the M55-HP has the block."""
    monkeypatch.setattr(
        flash_ram, "silicon_for", lambda _root, sku: f"alif:ensemble:{sku}" if sku else None)
    folder = tmp_path / "metadata" / "socs" / "alif" / "ensemble"
    folder.mkdir(parents=True)
    hp = {"id": "m55_hp", "watchdog": BLOCK}
    for part, he in (("e8", {"id": "m55_he", "watchdog": BLOCK}), ("e4", {"id": "m55_he"})):
        (folder / f"{part}.json").write_text(json.dumps({"cores": [hp, he]}), encoding="utf-8")
    return SimpleNamespace(sdk_root=str(tmp_path), sku="e8")


def _block(**proof):
    return {"haltCheck": {"coreProof": {"state": "x", "core": None, "expectedCore": None, **proof}}}


PLAN = FlashPlan(argv=(), ok_message="", jlink_script=PLAIN)


@pytest.mark.parametrize("sku, proof, core", [
    ("e8", {"core": "m55_he", "expectedCore": "m55_he"}, "m55_he"),
    ("e4", {"core": "m55_hp", "expectedCore": "m55_he"}, "m55_hp"),  # the core that was proven
    ("e8", {"expectedCore": "m55_he"}, "m55_he"),  # not proven: the core of the flash device
])
def test_the_block_of_the_halted_core_counts(ctx, tmp_path, sku, proof, core):
    ctx.sku, block = sku, _block(**proof)
    plan = flash_watchdog.armed(PLAN, ctx, block, str(tmp_path))
    assert plan.jlink_script == watchdog.add_to(PLAIN, replace(HE, folder=str(tmp_path)))
    assert block["watchdog"] == {
        "state": "planned", "core": core, "type": "arm-cmsdk-apb", "base": "0x40100000",
        "wasRunning": None, "switchedOff": False}
    assert (tmp_path / "watchdog-ctrl.bin").read_bytes() == bytes(4)
    assert (tmp_path / "watchdog-load.bin").read_bytes() == bytes.fromhex("2D3C5AF1")


@pytest.mark.parametrize("sku, proof", [
    ("e4", {"core": "m55_he", "expectedCore": "m55_he"}),  # no block for this core
    ("e4", {"core": "m55_he", "expectedCore": "m55_hp"}),  # and never that of the other one
    ("e1", {"expectedCore": "m55_he"}), (None, {"expectedCore": "m55_he"}), ("e8", {})])
def test_without_an_address_the_script_stays_as_it_was(ctx, tmp_path, sku, proof):
    ctx.sku, block = sku, _block(**proof)
    assert flash_watchdog.armed(PLAN, ctx, block, str(tmp_path)) is PLAN
    assert block["watchdog"] == {
        "state": "not-known", "core": proof.get("core") or proof.get("expectedCore")}
    assert not (tmp_path / "watchdog-ctrl.bin").exists()


def test_metadata_that_cannot_be_read_is_not_known(ctx, tmp_path):
    path = tmp_path / "metadata" / "socs" / "alif" / "ensemble" / "e8.json"
    for text in ("{", "[]", "1", '{"cores": 1}'):
        path.write_text(text, encoding="utf-8")
        assert flash_watchdog.of_core(ctx, "m55_he") is None


# ── after the session ───────────────────────────────────────────────────────


def _stopped(written="nothing", off=True, running=True):
    return {"haltBeforeWrite": {"written": written},
            "watchdog": {"switchedOff": off, "wasRunning": running}}


#: The first read of a session after one that switched the watchdog off.
CTRL_0 = session().replace("40100008 = 00000003", "40100008 = 00000000")


def test_a_second_session_does_not_forget_the_first(ctx, tmp_path):
    block = _block(expectedCore="m55_he")
    for text in (session(), CTRL_0, "J-Link>h\nFailed to halt CPU.\n"):
        flash_watchdog.armed(PLAN, ctx, block, str(tmp_path))
        flash_watchdog.judged(block, watchdog.found_in(text, HE.base))
        assert block["watchdog"]["switchedOff"] is block["watchdog"]["wasRunning"] is True
    assert block["watchdog"]["state"] == "not-reached"


def test_a_watchdog_that_was_not_running_is_never_told():
    block = {}
    flash_watchdog.judged(block, watchdog.found_in(CTRL_0, HE.base))
    assert (block["watchdog"]["wasRunning"], block["watchdog"]["switchedOff"]) == (False, True)
    block["haltBeforeWrite"] = {"written": "nothing"}
    assert flash_watchdog.left_off(block, None) == flash_watchdog.may_be_off(block) == ""
    assert flash_watchdog.notes(_good(watchdog=block["watchdog"])) == []
    unknown = _stopped(running=None)
    assert flash_watchdog.left_off(unknown, None) and flash_watchdog.may_be_off(unknown)


def test_the_watchdog_that_stays_off_is_told_only_when_nothing_was_written():
    assert flash_watchdog.left_off(_stopped(), None) == LEFT_OFF
    for block, earlier in ((_stopped("unknown"), None), (_stopped(off=False), None),
                           (_stopped(), "/store/x"), ({}, None)):
        assert flash_watchdog.left_off(block, earlier) == ""


def test_a_refusal_of_the_second_round_says_it_too():
    guard = SimpleNamespace(tripped=None)
    with pytest.raises(Refused) as err:
        with flash_watchdog.refusal_told(_stopped(), guard, None):
            raise Refused("flash.x", "No.", "y")
    assert (str(err.value), err.value.code, err.value.probe_code) == ("No." + LEFT_OFF, "flash.x", "y")
    guard.tripped = "No."  # the caller compares this text
    with pytest.raises(Refused, match=r"^No\.$"):
        with flash_watchdog.refusal_told(_stopped(), guard, None):
            raise Refused(None, "No.")


STAYS_OFF = "x: The watchdog of the program on the board stays off until the next restart."
RESTART = " To restart the board, run `tan reset`."


def _good(status="ok", **jlink):
    dog = {"state": "off", "switchedOff": True, "wasRunning": True}
    block = {"reset": "not-sent", "watchdog": dog, "verification": "readback-verified"}
    return SimpleNamespace(id="x", status=status, extra={"jlink": {**block, **jlink}})


def _open(good):
    return {"records": [{"path": "/store/x", "writeGood": good, "onlyErased": False}]}


@pytest.mark.parametrize("entry, said", [
    (_good(), STAYS_OFF + RESTART),
    (_good(verification="cache-verified"), STAYS_OFF),  # not compared: no restart is advised
    (_good(openBackups=_open(True)), STAYS_OFF + RESTART),
    (_good(openBackups=_open(False)), None), (_good("failed"), None), (_good(reset="sent"), None),
    (_good(watchdog={"state": "not-known"}), None), (_good(watchdog={"state": "planned"}), None)])
def test_after_a_write_without_a_reset_the_user_hears_that_it_stays_off(entry, said):
    found = flash_watchdog.notes(entry)
    assert [(i.code, i.severity, i.message) for i in found] == (
        [("flash.watchdog-off", "info", said)] if said else [])


def test_no_restart_is_advised_beside_a_write_that_may_be_incomplete():
    first = {"status": "failed", "message": "No." + LEFT_OFF,
             "jlink": {"haltBeforeWrite": {"written": "nothing"}}}
    second = {"status": "failed", "message": "y", "jlink": {"haltBeforeWrite": {"written": "unknown"}}}
    for entries, message in (([first], "No." + LEFT_OFF), (
            [first, second], "No. The watchdog of the old program is off until the next restart.")):
        issues = flash_watchdog.notes(_good())
        entries = [dict(e) for e in entries]
        power_advice.check(entries, [], issues, [])
        assert entries[0]["message"] == message and issues[0].message == STAYS_OFF
    entries = [{**first, "message": f"No. {watchdog.SWITCH_OFF}"}, second]
    power_advice.check(entries, [], [], [])
    assert entries[0]["message"] == "No. Run the same command again."


@pytest.mark.parametrize("advice", [f" {watchdog.SWITCH_OFF}", LEFT_OFF])
def test_the_advice_of_a_failed_ram_load_stays(advice):
    """It never writes the MRAM, so its own failure leaves no incomplete program there."""
    entries = [{"status": "failed", "message": f"No.{advice}", "ram": {}, "jlink": {}}]
    power_advice.check(entries, [], [], [])
    assert entries[0]["message"] == f"No.{advice}"


@pytest.mark.parametrize("name, reset, off", [
    ("off", "not-planned", True), ("off", "not-sent", True), ("off", "sent", False),
    ("off", "unknown", False), (None, "not-sent", None), (None, "sent", False)])
def test_when_the_watchdog_stays_off(name, reset, off):
    found = name and watchdog.found_in(recorded(name), HE.base)
    assert flash_watchdog.is_off(SimpleNamespace(watchdog=found, reset=reset)) is off


def test_a_core_that_was_reset_has_its_watchdog_again():
    # A session that met CTRL = 0 changes nothing: an earlier one of the run can have done that.
    found = watchdog.found_in(CTRL_0, HE.base)
    assert flash_watchdog.is_off(SimpleNamespace(watchdog=found, reset="not-sent")) is None
    found = replace(watchdog.found_in(recorded("off"), HE.base), after=(0xFFFFFFFF, 0xFFFFFFFF, 0))
    assert flash_watchdog.is_off(SimpleNamespace(watchdog=found, reset="not-sent")) is False


def test_the_plan_shows_the_lines_of_the_core_of_the_flash_device(ctx):
    for device, shown in (("AE822_HE", True), ("AE822", False)):
        script = f"device {device}\n{PLAIN}"
        wanted = watchdog.add_to(script, replace(HE, folder="tan-sectors")) if shown else script
        assert flash_watchdog.previewed(ctx, script, "tan-sectors") == wanted
    assert flash_watchdog.previewed(ctx, "device A_HE\nexit\n", "x") == "device A_HE\nexit\n"


# ── the M55-HP ──────────────────────────────────────────────────────────────


def _entry(name="HP_APP", core="M55_HP", at=0x80200000, size=0x100, load=None, flags=FLAG_BOOT):
    return AtocEntry(name, 0, size, 1, flags, "1.0.0", core, at, "", load, 0, None, "")


def _names(entries, regions, state=OK, **proof):
    block = _block(**(proof or {"expectedCore": "m55_he"}))
    flash_watchdog.note_hp(block, AtocTable(state, entries=tuple(entries)), regions)
    return block.get("runsFromTheWrite")


def test_a_program_that_the_hp_runs_from_the_written_sectors_is_named():
    near, far = Region("app", 0x80203000, 0x10), Region("app", 0x80204000, 0x10)
    assert _names([_entry()], [near]) == ["HP_APP"]  # the same 16 KiB sector
    assert _names([_entry()], [far]) is None
    assert _names([_entry(core="M55_HE")], [near]) is None
    assert _names([_entry(core=None)], [near]) is None
    assert _names([_entry(load=0x50000000)], [near]) is None  # runs in the RAM
    assert _names([_entry(flags=0)], [near]) is None
    assert _names([_entry()], [near], state=EMPTY) is None
    assert _names([_entry()], [near], core="m55_hp") is None  # tan halts that one
    assert _names([_entry()], [near], core="m55_he", expectedCore="m55_hp") == ["HP_APP"]


def test_the_warning_about_the_hp():
    entry = SimpleNamespace(id="m55_he", extra={"jlink": {"runsFromTheWrite": ["HP_APP"]}})
    (issue,) = flash_watchdog.notes(entry)
    assert (issue.code, issue.severity) == ("flash.hp-runs-from-write", "warning")
    assert issue.message == (
        "m55_he: The M55-HP runs the program HP_APP from the flash memory that this write changes, and "
        "tan does not halt that core, so it can crash or restart the chip during the write. If the flash "
        "fails, keep the board switched on and run the same command again.")
    entry.extra["jlink"]["haltBeforeWrite"] = {"written": "nothing"}
    assert flash_watchdog.notes(entry) == flash_watchdog.notes(SimpleNamespace(id="x", extra={})) == []


# ── --ram ───────────────────────────────────────────────────────────────────

IMAGE = ram_run.RamImage(0x0, 0x6ED8, 0x20009320, 0x6ED9, 64, None)


def test_the_ram_load_gets_the_watchdog_of_the_he(ctx, tmp_path):
    found = flash_watchdog.for_ram(ctx, str(tmp_path / "image.bin"))
    assert found == replace(HE, folder=str(tmp_path)) and (tmp_path / "watchdog-load.bin").is_file()
    ctx.sku = "e4"
    assert flash_watchdog.for_ram(ctx, str(tmp_path / "image.bin")) is None


def test_what_the_ram_run_reports(ctx):
    image = replace(IMAGE, watchdog=HE)
    ctx.sku = "e4"
    seen = flash_watchdog.of_ram(ctx, IMAGE)
    assert seen == {"state": "not-known", "core": "m55_he"}
    flash_watchdog.ram_judged(seen, IMAGE, recorded("ctrl-set"))
    assert seen["state"] == "not-known"
    seen = flash_watchdog.of_ram(ctx, image)
    assert (seen["state"], seen["switchedOff"]) == ("planned", False)
    flash_watchdog.ram_judged(seen, image, recorded("ctrl-set"))
    assert (seen["state"], seen["reason"]) == ("refused", "ERROR: Verify failed.")


def test_the_text_of_a_ram_load_that_could_not_read_the_watchdog():
    text = recorded("off").partition("J-Link>mem32 0x40100008")[0] + (
        "J-Link>mem32 0x40100008, 0x1\nCould not read memory.\n\nScript processing completed.\n")
    assert flash_watchdog.ram_stop(replace(IMAGE, watchdog=HE), text, None) == (
        "tan could not read the watchdog of the old program before the write (J-Link: Could not read "
        "memory), so nothing was loaded, and the old program was not changed. Switch the power of the "
        "board off and on, then run the same command again.")


#: `off`: the end of the sentence; in the recording `load-other` the watchdog was not running.
@pytest.mark.parametrize("name, off", [
    ("ctrl-set", " The watchdog of the old program may be off until the next restart."),
    ("load-other", ""),
    ("load-running", " The watchdog of the old program is off until the next restart.")])
def test_the_text_of_a_ram_load_that_stopped_at_a_gate(name, off):
    text = recorded(name.replace("running", "other"))
    if name == "load-running":
        text = text.replace("40100008 = 00000000", "40100008 = 00000003", 1)
    image = replace(IMAGE, watchdog=HE)
    assert flash_watchdog.ram_stop(image, recorded("off"), None) is None
    assert flash_watchdog.ram_stop(IMAGE, text, None) is None
    why = (
        "tan could not switch off the watchdog of the old program, which can restart the chip during "
        "the write (J-Link: ERROR: Verify failed), so nothing was loaded, and the old program was not "
        f"changed.{off}")
    assert flash_watchdog.ram_stop(image, text, OURS) == (
        f"{why} Switch the power of the board off and on, then run the same command again.")
    folder = _open_flash("000999000001")
    assert flash_watchdog.ram_stop(image, text, OURS) == (
        f"{why} An earlier flash with this probe did not end well ({folder}), so the board may hold an "
        "incomplete program: keep it switched on. To repair it, run that `tan flash` again. After that, run the "
        "same command again.")


#: The probe guard of a run.
OURS = SimpleNamespace(
    serial_seen="000999000001", selection=SimpleNamespace(serial=None, usb_path=None))


def _open_flash(serial):
    region = Region("atoc", 0x80300A50, 16)
    return backup.save_record(
        backup.default_store(os.environ), "m55_he", [(region, b"\1" * 16)],
        {0x80300000: b"\x33" * 0x4000}, probe_serial=serial).path


def _fails(line, probe=OURS, first="00000003"):
    """The text of a load session that J-Link ended with an error at `line`."""
    text = recorded("off").partition("J-Link>verifybin")[0].replace("Sleep 500", "Sleep 1000")
    text = text.replace("40100008 = 00000003", f"40100008 = {first}").partition(f"J-Link>{line}")[0] + (
        f"J-Link>{line}\nCould not read memory.\n\nScript processing completed.\n")
    out = SimpleNamespace(stdout=text, stderr="", text=text, success=False, returncode=1)
    res = SimpleNamespace(outputs=[out], cause=None, problem="x", message=lambda: "x")
    return flash_ram._load_failure(res, replace(IMAGE, watchdog=HE, reset_caches=True), probe)


@pytest.mark.parametrize("line", ["Regs", ram_run.ram_cache.CCR_LINE])
def test_a_ram_load_that_stops_behind_the_watchdog_says_that_it_is_off(line):
    said = _fails(line)
    assert "Could not read memory" in said and said.endswith(f"the image was not started.{LEFT_OFF}")
    assert "watchdog" not in _fails(line, first="00000000")  # it was not running
    _open_flash("000999000002")  # of another probe
    assert _fails(line) == said
    folder = _open_flash("000999000001")
    assert _fails(line).endswith(
        " The watchdog of the old program is off until the next restart. An earlier flash with this probe "
        f"did not end well ({folder}), so the board may hold an incomplete program: keep it switched on. "
        "To repair it, run that `tan flash` again.")


@pytest.mark.parametrize("unreadable", [False, True])
def test_a_record_that_tan_cannot_read_counts_like_an_open_flash(unreadable):
    store = backup.default_store(os.environ)
    if unreadable:  # the store itself is no folder
        store.parent.mkdir(parents=True)
        store.write_bytes(b"")
        why = str(store)
    else:
        folder = _open_flash("000999000002")
        (folder / backup.MANIFEST).write_bytes(b"{")
        why = f"{folder}: the manifest is not valid"
    stopped = flash_watchdog.ram_stop(replace(IMAGE, watchdog=HE), recorded("ctrl-set"), OURS)
    for said in (stopped, _fails("Regs")):
        assert "tan cannot read the record of an earlier flash (" in said and why in said
        assert "so the board may hold an incomplete program: keep it switched on." in said
        assert "off and on" not in said and "tan reset" not in said
    assert stopped.endswith(" After that, run the same command again.")


def _halted(*places, astray=False):
    """The sessions of a run whose `release` is not shown to work."""
    return SimpleNamespace(halted=list(places), astray=astray, release=lambda: None,
                           runner=SimpleNamespace(guard=OURS))


@pytest.mark.parametrize("damaged", [False, True])
@pytest.mark.parametrize("line", ["gate", "Regs", "WReg MSPLIM_S 0x00000000"])
def test_no_restart_is_advised_for_a_halted_core_while_an_earlier_flash_is_open(line, damaged):
    image = replace(IMAGE, watchdog=HE)
    stop = lambda: (flash_watchdog.ram_stop(image, recorded("ctrl-set"), OURS)  # noqa: E731
                    if line == "gate" else _fails(line))
    advice = "`tan reset` restores the board" if "WReg" in line else "`tan reset` starts it again."
    assert advice in flash_ram_halt.let_run(_halted("checked"), flash_ram_halt.Refusal(stop()))
    folder = _open_flash("000999000001")
    if damaged:
        (folder / backup.MANIFEST).write_bytes(b"{")
    said = flash_ram_halt.let_run(_halted("checked"), flash_ram_halt.Refusal(stop()))
    assert "tan reset" not in said and "off and on" not in said
    assert said.count("keep it switched on.") == said.count(str(folder)) == 1
    assert "halted" in said and ".." not in said


@pytest.mark.parametrize("place", ["checked", "hp-core", "other-core", "other-board"])
def test_a_signal_with_a_halted_core_and_an_open_flash_advises_no_restart(capsys, place):
    def ends():
        with pytest.raises(KeyboardInterrupt), flash_ram_halt.state_told(_halted(place)):
            raise KeyboardInterrupt
        return capsys.readouterr().err

    said = ends()
    assert "tan reset" in said or "off and on" in said
    folder = _open_flash("000999000001")
    said = ends()
    assert "tan reset" not in said and "off and on" not in said
    assert "may still be halted. An earlier flash with this probe" in said and str(folder) in said


@pytest.mark.parametrize("name, off", [
    ("ctrl-set", watchdog.MAY_BE_OFF), ("load-running", LEFT_OFF), ("no gate", watchdog.MAY_BE_OFF)])
def test_ctrl_c_says_that_it_is_off_only_when_a_gate_has_proven_it(monkeypatch, name, off):
    text = recorded("ctrl-set" if name == "ctrl-set" else "load-other").replace(
        "40100008 = 00000000", "40100008 = 00000003", 1)
    if name == "no gate":
        text = text.partition("J-Link>verifybin")[0]
    found = watchdog.found_in(text, HE.base)
    is_off = flash_watchdog.is_off(SimpleNamespace(watchdog=found, reset="not-sent"))
    monkeypatch.setattr(flash_stopped, "_watchdog_off", False)
    monkeypatch.setattr(flash_stopped, "_off_is_proven", False)
    monkeypatch.setattr(flash_stopped, "_write", Write(State.NOTHING))
    monkeypatch.setattr(flash_stopped, "_other_core", None)  # `run` does this; an earlier test may leave it set
    assert "watchdog" not in flash_stopped._note()
    flash_stopped.watchdog(is_off, False, bool(found.gates))
    assert flash_stopped._note().endswith(off)
    flash_stopped.watchdog(is_off, True, bool(found.gates))
    assert "watchdog" not in flash_stopped._note()


def test_a_ram_load_that_changed_the_core_says_nothing_about_the_old_watchdog():
    image, text = replace(IMAGE, watchdog=HE), recorded("off")
    assert flash_watchdog.ram_left_off(image, text + "J-Link>WReg MSPLIM_S 0x00000000\n", OURS) == ""
    assert flash_watchdog.ram_left_off(IMAGE, text, OURS) == ""
    assert flash_watchdog.ram_left_off(image, text.partition("J-Link>Sleep")[0], OURS) == (
        " The watchdog of the old program may be off until the next restart.")
    assert flash_watchdog.ram_left_off(image, text.partition("J-Link>w4 0x40100008")[0], OURS) == ""


def _load_session(*commands):
    text = "".join(f"J-Link>{c}\n" for c in commands) + "\nScript processing completed.\n"
    return SimpleNamespace(started=True, stdout=text, stderr="", text=text, hung=False, idle=False,
                           timed_out=False)


def test_only_after_the_first_change_of_the_core_the_old_program_cannot_go_on():
    script = ram_run.load_script(["connect"], "i.bin", replace(IMAGE, watchdog=HE))
    lines = script.splitlines()
    take = lines.index("WReg MSPLIM_S 0x00000000")
    for n in range(take + 1):
        assert ram_sessions._changed_nothing(_load_session(*lines[:n]), script), n
    for n in range(take + 1, len(lines)):
        assert not ram_sessions._changed_nothing(_load_session(*lines[:n]), script), n
    cut = _load_session(*lines[:take])
    cut.text = cut.stdout = cut.stdout.partition("\nScript")[0]
    assert not ram_sessions._changed_nothing(cut, script)


def test_a_block_that_cannot_be_right_is_named(ctx, tmp_path):
    path = tmp_path / "metadata" / "socs" / "alif" / "ensemble" / "e8.json"
    cores = [{"id": "m55_he", "watchdog": {**BLOCK, "base": "0x80010000"}}]
    path.write_text(json.dumps({"cores": cores}), encoding="utf-8")
    block = _block(expectedCore="m55_he")
    assert flash_watchdog.armed(PLAN, ctx, block, str(tmp_path)) is PLAN
    assert block["watchdog"] == flash_watchdog.of_ram(ctx, IMAGE) == {
        "state": "not-known", "core": "m55_he", "reason": watchdog.block_problem(cores, "m55_he")}
    assert "base 0x80010000, size 0x1000" in block["watchdog"]["reason"]
