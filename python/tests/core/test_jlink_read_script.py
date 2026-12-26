# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a read session of `tan flash` sends J-Link only the commands on a list. Every script
that tan builds for such a session is on it, and no script of a write is."""
from __future__ import annotations

import pytest

from tan.commands.flash_write_guard import halted_script
from tan.core import flow_d_report, flow_d_sectors, raw_write
from tan.core.flash_plan import (
    FlashInputs, FlashPlan, flow_d_preflight_script, plan_alif_mram_jlink, validate_identifier,
)
from tan.core.flow_d_uptime import UptimeProbe, uptime_script_lines
from tan.core.jlink_read_script import refuse_others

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


@pytest.mark.parametrize("plan", [FLOW_D, RAW], ids=["flow-d", "raw"])
def test_every_script_of_a_read_session_is_allowed(plan):
    write = plan.jlink_script
    for script in (
            "ShowEmuList\nexit\n", _chip_id(),
            halted_script(plan), halted_script(plan, READS), halted_script(plan, READS, READS),
            flow_d_sectors.compare_script(write, READS),
            flow_d_sectors.compare_script(write, READS, halted=True),
            flow_d_report.nohalt_probe_script(write), flow_d_report.nohalt_probe_script(write, UPTIME),
            flow_d_report.readback_script(write, REGIONS),
            flow_d_report.readback_script(write, REGIONS, halted=True)):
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
