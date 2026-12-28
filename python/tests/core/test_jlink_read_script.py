# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a read session of `tan flash` sends J-Link only the commands on a list. Every script
that tan builds for such a session is on it, and no script of a write is."""
from __future__ import annotations

import json

import pytest
import yaml

from tan.commands.flash_ram_port import he_ap_for
from tan.commands.flash_write_guard import halted_script
from tan.core import flow_d_report, flow_d_sectors, probe_dump, raw_write
from tan.core.flash_plan import (
    FlashInputs, FlashPlan, flow_d_preflight_script, plan_alif_mram_jlink, validate_identifier,
)
from tan.core.flow_d_uptime import UptimeProbe, uptime_script_lines
from tan.core.jlink_read_script import Only, refuse_others
from tan.core.probe_plan import ap_pin
from tan.core.probe_regs import state_script
from tan.core.ram_run import core_check_script, halt_script, preamble, release_script
from tests.conftest import sdk_root

SDK = sdk_root()

ARGS = {"jlink_flash_device": "PART_PROFILE", "slot0_load_address": "0x80010000", "confirm": True,
        "atoc": "/blobs/AppTocPackage.bin", "atoc_address": "0x8057F5B0", "jlink_serial": "999000001"}
FLOW_D = plan_alif_mram_jlink(
    FlashInputs(artefact="/b/z.bin", flash_args=ARGS, core_id="m", sku="S"), lambda _t: True)
#: What `flash_raw` puts before its commands.
RAW = FlashPlan(argv=(), ok_message="", jlink_script=raw_write.raw_script(
    "SelectEmuBySN 000999000001\nsi SWD\nspeed 4000\ndevice AE822FA0E5597LS0_M55_HE\nconnect\n",
    [raw_write.RawSpec("/b/z.bin", 0x80010000, 16)]))
#: With a space, as in the folder of a Windows user.
FILE = "C:\\Users\\A B\\Temp\\tan-sectors-1\\old-80010000.bin"
READS = [(0x80010000, 0x4000, FILE), (0x8057C000, 0x4000, "/tmp/x.bin")]
REGIONS = [("0x80010000", 0x1234, FILE)]
UPTIME = uptime_script_lines(UptimeProbe(0x20001000, 8, 32768))


def _chip_id():
    built = flow_d_preflight_script(FlashInputs(
        artefact="/b/z.bin", core_id="m", sku="S",
        flash_args={**ARGS, "expect_dpidr": "0x4C013477", "jlink_device": "Cortex-M55"}))
    return built[0]


def _read_scripts(plan):
    """All that `tan flash` reads around this write, before and after it."""
    write = plan.jlink_script
    return (
        halted_script(plan), halted_script(plan, READS), halted_script(plan, READS, READS),
        flow_d_sectors.compare_script(write, READS),
        flow_d_sectors.compare_script(write, READS, halted=True),
        flow_d_report.nohalt_probe_script(write), flow_d_report.nohalt_probe_script(write, UPTIME),
        flow_d_report.readback_script(write, REGIONS),
        flow_d_report.readback_script(write, REGIONS, halted=True))


@pytest.mark.parametrize("plan", [FLOW_D, RAW], ids=["flow-d", "raw"])
def test_every_script_of_a_read_session_is_allowed(plan):
    for script in ("ShowEmuList\nexit\n", _chip_id(), *_read_scripts(plan)):
        refuse_others(script)


def test_every_serial_number_that_a_manifest_can_have_is_allowed():
    for serial in ("000123456789", "OB-12_a", "a/b"):
        validate_identifier(serial, "jlink_serial")
        refuse_others(f"SelectEmuBySN {serial}\nconnect\nexit\n")


@pytest.mark.parametrize("script", [
    FLOW_D.jlink_script, RAW.jlink_script,
    flow_d_report.combined_script(FLOW_D.jlink_script, REGIONS)])
def test_a_script_of_a_write_is_refused(script):
    with pytest.raises(ValueError, match="only reads, so tan does not send J-Link the line"):
        refuse_others(script)


@pytest.mark.parametrize("line", [
    "loadbin a.bin 0x80010000, noreset", " LoadFile a.hex", "loadhex a.hex", "erase",
    "erase 0x80000000 0x80010000", "w1 0x20000000 1", "w2 0x20000000 1", "w4 0xE000ED0C 0x05FA0004",
    "write4 0x20000000 1", "wreg PC 0x0", "SWDWriteDP 1 0", "SWDWriteAP 1 0", "SWDReadDP 1",
    "SWDReadAP 3", "SWDSelect 1", "r", "r0", "r1", "RSetType 2", "RNh", "unlock kinetis",
    "exec SetSkipProgOnCRCMatch = 0", "exec EraseAllFlash", "verifybin a.bin 0x0", "flash download", "nonsense", " ", "\t", "// note",
    # A second command or a second line hidden in an allowed one.
    "connect; erase", "h\rerase", "g\verase", "speed 4000 erase", "device X\u2028erase",
    "mem32 0xE000EDF0, 1 w4 0 0", "savebin a.bin 0x0 0x10 extra", "SelectEmuBySN 1 erase",
    'savebin "a b.bin" 0x0', "savebin a b.bin 0x0 0x10", "sleep"])
def test_everything_else_is_refused(line):
    with pytest.raises(ValueError) as err:
        refuse_others(f"connect\n{line}\nexit\n", "boot check")
    assert str(err.value) == f"the boot check only reads, so tan does not send J-Link the line {line!r}"


def _parts():
    """(silicon, the `debug` block) of each variant that a SoM of the metadata can have. tan attaches
    J-Link only to these."""
    root = SDK / "metadata"
    soms = sorted((root / "e1m_modules").glob("E1M-*.yaml"))
    assert len(soms) >= 19
    found = {}
    for som in soms:
        silicon = yaml.safe_load(som.read_text(encoding="utf-8"))["silicon"]
        vendor, family, part = silicon.split(":")
        if (path := root / "socs" / vendor / family / f"{part}.json").is_file():
            for one in json.loads(path.read_text(encoding="utf-8")).get("variants") or ():
                if one.get("debug"):
                    found[silicon, json.dumps(one["debug"], sort_keys=True)] = one["debug"]
    return [(silicon, debug) for (silicon, _text), debug in found.items()]


@pytest.mark.skipif(SDK is None, reason="needs the metadata of an alp-sdk checkout")
@pytest.mark.parametrize("speed", [None, 1000])
@pytest.mark.parametrize("serial", [None, "000999000001", "OB-12_a"])
def test_every_script_for_every_module_of_the_metadata_is_allowed(serial, speed):
    """The list must not be too narrow for a rare module: then tan would refuse its own session."""
    parts = _parts()
    assert {silicon for silicon, _d in parts} >= {f"alif:ensemble:e{n}" for n in range(3, 9)}
    seen = set()
    for silicon, debug in parts:
        where = {**({"jlink_serial": serial} if serial else {}), **({"jlink_speed": speed} if speed else {})}
        for core, attach in (debug.get("jlink_device") or {}).items():
            for pin in {he_ap_for(silicon), *(ap_pin(core, s, bool(s))[0] for s in (silicon, None))}:
                pre = preamble(serial, speed or 4000, attach, ap_addr=pin)
                for script in (halt_script(pre), release_script(pre), core_check_script(pre),
                               probe_dump.halted_script(pre, "/tmp/x/region.bin", 0x80010000, 64, True)):
                    refuse_others(script, only=Only.HALTS)
                    seen.add(script)
                refuse_others(state_script(pre))
                seen.add(state_script(pre))
            args = {**where, "jlink_device": attach,
                    "expect_dpidr": debug.get("expect_dpidr") or "0x4C013477"}
            script, _id = flow_d_preflight_script(
                FlashInputs(artefact="/b/z.bin", core_id=core, sku="S", flash_args=args))
            refuse_others(script)
            seen.add(script)
        if not (device := debug.get("jlink_flash_device")):
            continue  # no Flow D and no `--raw` for it
        flow_d = plan_alif_mram_jlink(FlashInputs(
            artefact="/b/z.bin", core_id="m55_he", sku="S",
            flash_args={**{k: v for k, v in ARGS.items() if k != "jlink_serial"}, **where,
                        "jlink_flash_device": device}), lambda _t: True)
        assert f"device {device}" in flow_d.jlink_script
        head = flow_d.jlink_script.partition("\nconnect\n")[0] + "\nconnect\n"
        write = FlashPlan(argv=(), ok_message="", jlink_script=raw_write.raw_script(
            head, [raw_write.RawSpec("/b/z.bin", 0x80010000, 16)]))
        for plan in (flow_d, write):
            for script in _read_scripts(plan):
                refuse_others(script)
                refuse_others(script, only=Only.HALTS)
                seen.add(script)
            with pytest.raises(ValueError):
                refuse_others(plan.jlink_script, only=Only.HALTS)
    assert len(seen) > 80


@pytest.mark.parametrize("line", [
    "exec InhibitConnectRetries = 1", "exec CORESIGHT_SetIndexAHBAPToUse = 0",
    "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000"])
def test_the_lines_that_say_how_to_connect(line):
    for only in Only:
        refuse_others(f"{line}\nconnect\nexit\n", only=only)
        for bad in (f"{line}; r", f"{line} ", f"{line}, w4 0x0 0x0"):
            with pytest.raises(ValueError):
                refuse_others(f"{bad}\nconnect\nexit\n", only=only)


@pytest.mark.parametrize("line", ["exec SetRestartOnClose = 0", "halt", "go"])
def test_the_lines_for_a_halt_only(line):
    refuse_others(f"connect\n{line}\nexit\n", only=Only.HALTS)
    for script in (f"connect\n{line}; r\nexit\n", f"connect\n{line} \nexit\n"):
        with pytest.raises(ValueError, match="only halts the core and reads"):
            refuse_others(script, only=Only.HALTS)
    with pytest.raises(ValueError):
        refuse_others(f"connect\n{line}\nexit\n")


@pytest.mark.parametrize("line", [
    "exec SetRestartOnClose = 1", "exec SetSkipProgOnCRCMatch = 0", "exec EraseAllFlash", "w4 0xE000ED0C 1",
    "loadbin a.bin 0x0, noreset", "r", "setpc 0x0", "WReg MSP_S 0x0", "exec CORESIGHT_AddAP = Index=0"])
def test_a_halt_does_not_allow_a_change(line):
    with pytest.raises(ValueError, match="only halts the core and reads"):
        refuse_others(f"connect\n{line}\nexit\n", only=Only.HALTS)
