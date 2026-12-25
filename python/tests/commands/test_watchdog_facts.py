# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1754: where the address of the watchdog comes from, and what the user hears about the cores.
No J-Link and no stand-in for one."""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tan.commands import flash_ram, flash_watchdog
from tan.commands.flash_old_records import Refused
from tan.core import ram_run, watchdog
from tan.core.atoc_table import EMPTY, FLAG_BOOT, OK, AtocEntry, AtocTable
from tan.core.flash_plan import FlashPlan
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
        "switchedOff": False}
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


def _stopped(written="nothing", off=True):
    return {"haltBeforeWrite": {"written": written}, "watchdog": {"switchedOff": off}}


def test_a_second_session_does_not_forget_the_first(ctx, tmp_path):
    block = _block(expectedCore="m55_he")
    for text in (session(), "J-Link>h\nFailed to halt CPU.\n"):
        flash_watchdog.armed(PLAN, ctx, block, str(tmp_path))
        flash_watchdog.judged(block, watchdog.found_in(text, HE.base))
        assert block["watchdog"]["switchedOff"] is True
    assert block["watchdog"]["state"] == "not-reached"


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


def test_what_the_ram_run_reports():
    image = replace(IMAGE, watchdog=HE)
    assert flash_watchdog.of_ram(IMAGE) == {"state": "not-known", "core": "m55_he"}
    assert flash_watchdog.of_ram(image)["state"] == "planned"
    seen = flash_watchdog.of_ram(image, recorded("ctrl-set"))
    assert (seen["state"], seen["reason"]) == ("refused", "ERROR: Verify failed.")
    assert flash_watchdog.ram_stop(image, recorded("off")) is None
    assert flash_watchdog.ram_stop(IMAGE, recorded("ctrl-set")) is None
    assert flash_watchdog.ram_stop(image, recorded("ctrl-set")) == (
        "tan could not switch off the watchdog of the old program, which can restart the chip during "
        "the write (J-Link: ERROR: Verify failed), so nothing was loaded, and the previous firmware "
        "was halted. Switch the power of the board off and on, then run the same command again.")
