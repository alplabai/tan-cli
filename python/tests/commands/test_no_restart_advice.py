# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: after a flash that may be incomplete, the board must stay switched on and must not be
reset. No text of tan may advise a restart then, or to unplug the probe.

`test_every_text_about_a_restart_is_known` reads the source, and it has limits:

* it finds only the wordings of `SPEAKS`. Quite another one, for example "press the button", passes;
* it reads each string alone. An advice that is put together from parts, or that comes from J-Link, a
  wrapper or the SDK, is not seen, and neither is one in `planner/` or `templates/`;
* it proves only that `without_restart` knows the text, not that the command calls it. That is what the
  runs below are for, and they cover one or a few messages of each command;
* a reason in `MAY_STAY` is not checked."""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

import tan
from tan.commands import flash_ram_halt, jlink_runner
from tan.commands.jlink_process import Spawned
from tan.core import flash_backup as backup
from tan.core.open_flash_question import ALLOW_FLAG as FLAG
from tan.core.sector_pad import Region
from tests.commands import jlink_double
from tests.commands import test_flash_sector_guard as sector_guard
from tests.commands import test_monitor_break_uboot, test_probe_command, test_probe_regs, test_reset_command
from tests.commands.test_doctor_jlink_connection import SERIAL as DOCTOR_SERIAL
from tests.commands.test_doctor_jlink_connection import Bench
from tests.commands.test_flash_ram import CLEAN_LOAD, SERIAL, FakeJlink, _run, _setup, core_check_out

probe_env, reset_env = test_probe_command.env, test_reset_command.env

#: As in the files these J-Link stand-ins come from.
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

#: Every way in which tan speaks about a restart, also "do not". Not a statement such as "J-Link reset
#: the board" or "it may have reset the board".
SPEAKS = re.compile(
    r"tan reset|\bunplug|\bre-?plug"
    r"|(?<!J-Link )(?<!can )(?<!may )(?<!have )(?<!already )\breset the (board|chip|target)\b"
    r"|\boff and on\b|power.?cycl|cold cycle|\bswitch (it|(the|that|this) (board|power))\b[^.]{0,30}\boff\b"
    r"|\bre-?(start|boot)\b[^.]{0,20}\b(board|chip|target|SoM|SoC|module)\b|\breboot\b", re.I)

#: Texts that may stay, with the reason: `(module, a part of the text): why`. Only that part may stay.
_HELP = "the help of an option"
_POWER = "`flow_d_power_advice` takes it out, or it is said only after a good comparison"
_NO = "it says that the board must stay on, or needs no restart"
_FACT = "a fact and no advice"
_OTHER_CORE = ("each place that says it asks for an open flash first, and `tan flash` starts no J-Link when it "
               "cannot read a record")
_RELEASE = "only `tan reset` says it, and only the release ends that state"
MAY_STAY = {
    ("commands/flash_cmd.py", "peripherals keep the state the previous firmware left (tan reset first for a "
                              "clean start)"): _HELP,
    ("commands/flash_options.py", "or a mix of the old and the new one, until you switch the board's power "
                                  "off and on"): _HELP,
    ("commands/flash_options.py", "Weaker than reading after a cold power cycle"): _HELP,
    ("commands/flash_options.py", "restart the board with `tan reset`, or switch its power off and on"): _HELP,
    ("commands/flash_options.py", "For `--ram`, `tan reset` and a live `tan model --device` (tan-cli#1731)"): _HELP,
    ("commands/flash_options.py", "may not start again after a restart of the chip"): _HELP,
    ("commands/flash_ram_halt.py", "so run `tan reset --allow-incomplete-flash` again"): _RELEASE,
    ("commands/flash_ram_halt.py", "so run `tan reset {}` again"): _RELEASE,
    ("commands/monitor_cmd.py", "Power-cycle the board yourself; works over rfc2217://"): _HELP,
    ("commands/monitor_session.py", "power-cycle the board and retry, or raise --break-timeout."):
        "`_then` says it only without an open flash",
    ("commands/monitor_session.py", "Only if that was another board, power-cycle this one and retry"):
        "it stands behind the warning",
    ("commands/jlink_choice.py", "Unplug the others, or {}"): "`_tell_apart` asks for an open flash first",
    ("commands/jlink_process.py", "so it must not write, load a program or reset the board"): _FACT,
    ("commands/flash_reset_fallback.py", "J-Link could not connect to the core and reset the board on its own"):
        _FACT,
    ("commands/flash_watchdog.py", "so it can crash or restart the chip during the write"): _FACT,
    ("commands/reset_cmd.py", "to watch for the reboot; opened before the pulse"): _HELP,
    ("commands/reset_cmd.py", "the board did not visibly reboot"): _FACT,
    ("core/flash_linux_mtd.py", "Otherwise do a full SoC reboot or a PSU cold cycle with DSW1 in mode 2"):
        "said after a good write of the xSPI flash",
    ("core/flash_linux_mtd.py", "may hold a partial image; do not reboot into it, re-flash first"): _NO,
    ("core/flash_linux_mtd.py", "may hold a bad image: do not reboot into it -- re-flash."): _NO,
    ("core/flow_d_messages.py", "tan cannot repair the board: do not switch it off, and {}."): _NO,
    ("core/flow_d_messages.py", "If every earlier flash ended without an error, run `tan reset` and then the "
                                "same command again at once."):
        "`halt_refused` has other words for a board with an open flash",
    ("core/flow_d_messages.py", "When a later flash has ended without an error, switch the board's power off "
                                "and on."): _NO,
    ("core/flow_d_messages.py", "switch the board's power off and on to start the new program"): _POWER,
    ("core/flow_d_messages.py", "power-cycle the board to start it with the new contents"): _POWER,
    ("core/flow_d_messages.py", "Switch the board's power off and on to start the new one."): _POWER,
    ("core/flow_d_messages.py", "Any new access can make the probe restart and reset the board."): _FACT,
    ("core/flow_d_report.py", "a fresh-session read after a cold power cycle is what proves a write"): _FACT,
    ("core/flow_d_report.py", "this is stronger than the flash cache but is not a cold-power-cycle proof"): _FACT,
    ("core/flow_d_report.py", "so this is NOT a fresh-session or cold-power-cycle proof"): _FACT,
    ("core/flow_d_running.py", "; otherwise switch the board's power off and on"): _POWER,
    ("core/jlink_session.py", "The board needs no power cycle."): _NO,
    ("core/jlink_session.py", "The board may still be held in reset, so run `tan reset --allow-incomplete-flash` again, which "
                              "ends with the release"):
        _RELEASE,
    ("core/long_write_messages.py", "Do not reboot the board: wait until no `flash_erase` or `mtd_debug` runs"):
        _NO,
    ("core/open_flash_question.py", "but it can restart the chip, and then the board may not start again"): _FACT,
    ("core/other_core_messages.py", "restart the chip in the middle"): _FACT,
    ("core/other_core_messages.py", "its program could restart the chip"): _FACT,
    ("core/other_core_messages.py", "`tan reset` restarts the board"): _OTHER_CORE,
    ("core/other_core_messages.py", "switch the board's power off and on."): _OTHER_CORE,
    ("core/ram_load_check.py", "a reset or halt problem in the load session, which must not reset the target"):
        _FACT,
    ("core/watchdog.py", "the watchdog of the old program, which can restart the chip during the write"): _FACT,
    ("core/watchdog.py", "Switch the power of the board off and on, then run the same command again."):
        "`flow_d_board_messages.watchdog_refused` and `flash_watchdog.ram_stop` ask for an open flash first",
    ("core/watchdog.py", "{}; if the program needs it, run `tan reset`."):
        "`flash_watchdog` says `LEFT_OFF_ONLY` for a board with an open flash",
    ("core/watchdog.py", " To restart the board, run `tan reset`."): _POWER,
}
#: Whole strings: the name of the command, in a title or to compare it. A user never sees them alone.
NAMES = {("commands/reset_cmd.py", "tan reset"), ("commands/jlink_lease.py", "tan reset")}


def _texts(tree):
    """`(line, text)` of each string that is no docstring; `{}` stands for a value of an f-string."""
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr):
            skip.add(id(node.value))
        if isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in ast.walk(node) if part is not node)
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.JoinedStr):
            yield node.lineno, "".join(
                part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def _left(source, monkeypatch):
    monkeypatch.setattr(flash_ram_halt, "earlier_flash", lambda _probe: " KEEP IT ON.")
    texts = [(line, flash_ram_halt.without_restart(None, text)) for line, text in _texts(ast.parse(source))]
    return [(line, text) for line, text in texts if SPEAKS.search(text)]


def test_every_text_about_a_restart_is_known(monkeypatch):
    """A new one must go into `flash_ram_halt._RESTARTS`, or into `MAY_STAY` with a reason."""
    root, unknown, used = Path(tan.__file__).parent, [], set()
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).as_posix()
        if module.startswith(("planner/", "templates/")):  # they never talk about a board that tan flashes
            continue
        for line, text in _left(path.read_text(encoding="utf-8"), monkeypatch):
            if (module, text) in NAMES:
                continue
            for key in MAY_STAY:
                if key[0] == module and key[1] in text:
                    text = text.replace(key[1], "")
                    used.add(key)
            if SPEAKS.search(text):
                unknown.append(f"{module}:{line}: {text}")
    assert not unknown, "\n".join(unknown)
    assert used == set(MAY_STAY), f"no longer there: {set(MAY_STAY) - used}"


#: Every way in which tan speaks about a load into the RAM, which can restart the board, too (tan-cli#1731).
LOADS_RAM = re.compile(r"flash --ram|`--ram`|tan model (run|ab)")
#: A program for the RAM was built, or is the better choice. Nothing was started, and the question of that
#: command itself says what to do first about an open flash.
_RULE = "what the option can do, and no advice to use it now"
_PLAN = "said about the project and before any J-Link; that command then asks about an earlier flash"
RAM_MAY_STAY = {
    ("core/link_refusal.py", "RAM-run {} with `tan flash --ram`"): _PLAN,
    ("core/mram_link.py", "On an Ensemble E8 you can instead run it with `tan flash --ram`."): _PLAN,
    ("commands/flash_options.py", "For `--ram`, `tan reset` and a live"): _HELP,
    ("commands/flash_ram.py", "tan flash --ram [{}]"): "the name of the command, for another tan that waits",
    ("commands/flash_ram_halt.py", "if it is, tan cannot use `--ram` on it, so build the program for the flash"): _RULE,
    ("commands/model_device_live.py", "the only kind `tan flash --ram` runs"): _RULE,
    ("core/one_slice.py", "tan flash --ram RAM-runs exactly one slice"): _RULE,
    ("core/ram_run.py", "tan flash --ram supports only the M55 HE core for now"): _RULE,
}


def test_every_advice_to_load_into_the_ram_is_known(monkeypatch):
    """While a record can be open, such an advice names the option, goes away (`_RESTARTS`), or is in
    `RAM_MAY_STAY` with a reason. Else tan answers its own advice with a question."""
    monkeypatch.setattr(flash_ram_halt, "earlier_flash", lambda _probe: " KEEP IT ON.")
    root, unknown, used = Path(tan.__file__).parent, [], set()
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).as_posix()
        if module.startswith(("planner/", "templates/")):
            continue
        for line, text in _texts(ast.parse(path.read_text(encoding="utf-8"))):
            text = flash_ram_halt.without_restart(None, text).replace(f"`tan flash --ram {FLAG}`", "")
            for key in RAM_MAY_STAY:
                if key[0] == module and key[1] in text:
                    text = text.replace(key[1], "")
                    used.add(key)
            if LOADS_RAM.search(text):
                unknown.append(f"{module}:{line}: {text}")
    assert not unknown, "\n".join(unknown)
    assert used == set(RAM_MAY_STAY)


@pytest.mark.parametrize("new", [
    '"It failed. Run `tan reset` and look again."', 'f"{why}. Then restart the board."',
    '"Switch the board " "off and on."', 'f"Power-cycle {what}"', '"Reboot the board"',
    '"Check the cable. Reset the board and try again."', '"Then reset the chip."', '"Unplug the probe."'])
def test_a_new_text_is_found(monkeypatch, new):
    assert len(_left(f"x = {new}\n", monkeypatch)) == 1
    assert not _left(f"def f():\n    {new}\n", monkeypatch)  # a docstring


@pytest.mark.parametrize("fact", [
    "J-Link reset the board while it connected", "`loadbin` may have reset the target",
    "The next connection may reset the board"])
def test_a_statement_is_no_advice(fact):
    assert not SPEAKS.search(fact)


# ── the runs ────────────────────────────────────────────────────────────────


@pytest.fixture
def open_flash():
    """An earlier flash of the board on this probe that did not end well; returns its folder."""
    def make(serial=SERIAL):
        record = backup.save_record(
            backup.default_store(os.environ), "m55_he", [(Region("atoc", 0x80300A50, 16), b"\1" * 16)],
            {0x80300000: b"\x33" * 0x4000}, probe_serial=serial)
        return str(backup.set_jlink_may_run(record, False).path)  # its J-Link has ended
    return make


def _said(result):
    _rc, data, issues, lines, _s = result
    return [data["entries"][0]["message"], *(i.message for i in issues), *lines]


LOADS = {
    "exception": CLEAN_LOAD.replace("IPSR = 000 (NoException)", "IPSR = 003 (HardFault)"),
    "locked up": CLEAN_LOAD.replace("E000EDF0 = 05110001", "E000EDF0 = 05190001"),
    "halted": CLEAN_LOAD.replace("E000EDF0 = 05110001", "E000EDF0 = 01130003"),
    "other core": CLEAN_LOAD.replace("APAddr 0x00300000", "APAddr 0x00200000"),
    "core not proven": CLEAN_LOAD.replace("APAddr 0x00300000", "no address"),
    "cache": CLEAN_LOAD.replace("E000ED14 = 00000201", "E000ED14 = 00010201"),
}


@posix_only
@pytest.mark.parametrize("console", [False, True])
@pytest.mark.parametrize("name", list(LOADS))
def test_a_ram_run_advises_no_restart(tmp_path, monkeypatch, open_flash, name, console):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=LOADS[name], check_out=core_check_out())
    before = _said(_run(tmp_path, ram_console=console, probe_serial=SERIAL, enumerate_probes=lambda: None))
    assert any("tan reset" in text for text in before), before
    folder = open_flash()
    after = _said(_run(tmp_path, ram_console=console, probe_serial=SERIAL, enumerate_probes=lambda: None))
    assert not [text for text in after if SPEAKS.search(text.replace("needs no power cycle", ""))]
    told = [text for text in after if "keep it switched on." in text]
    assert told and all(text.count(folder) == 1 and ".." not in text for text in told)
    assert all("keep it switched on. To repair it, run that `tan flash` again." in text for text in told)


@posix_only
def test_the_flash_of_another_board_changes_nothing(tmp_path, monkeypatch, open_flash):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=LOADS["locked up"])
    open_flash("000999000002")
    assert any("run `tan reset`" in text for text in _said(
        _run(tmp_path, probe_serial=SERIAL, enumerate_probes=lambda: None)))


NOT_OPENED = "Cannot connect to J-Link.\n"
WAY_OUT = "To repair it, run that `tan flash` again."


def _no_advice(texts, folder):
    assert texts and not [text for text in texts if SPEAKS.search(text)]
    assert any(folder in text and WAY_OUT in text for text in texts)


@posix_only
def test_an_unreadable_record_counts_too_and_names_the_way_out(tmp_path, monkeypatch, open_flash):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=LOADS["locked up"])
    folder = open_flash("000999000002")  # of another probe, but nobody can read that
    (Path(folder) / backup.MANIFEST).write_bytes(b"{")
    said = _said(_run(tmp_path, probe_serial=SERIAL, enumerate_probes=lambda: None))
    assert not [text for text in said if SPEAKS.search(text)]
    assert any(folder in text and text.endswith(
        "keep it switched on. A normal `tan flash` to the MRAM says what to do about that, and writes nothing "
        "before.") for text in said)
    assert WAY_OUT not in "".join(said)


@posix_only
def test_a_ram_run_that_cannot_reach_the_core(tmp_path, monkeypatch, open_flash):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, check_out="Cannot connect to target.\nScript processing completed.\n")
    run = lambda: _said(_run(tmp_path, probe_serial=SERIAL, enumerate_probes=lambda: None))  # noqa: E731
    assert any("Check the debug cable, reset the board and run" in text for text in run())
    folder = open_flash()
    said = run()
    _no_advice(said, folder)
    assert any("Check the debug cable and run the command again." in text for text in said)


@posix_only
def test_tan_probe(probe_env, monkeypatch, open_flash):
    jl = test_probe_command.FakeJlink(monkeypatch)

    def spawn(argv, script, *args, **kw):
        out = jl._spawn(argv, script, *args, **kw)
        return Spawned(f"{test_probe_command._banner('he', '0x4C013477', script)}Could not read memory.\n"
                       "Script processing completed.\n", returncode=1) if "mem32" in script else out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)

    def run():
        _rc, _data, issues, lines = test_probe_command._run(
            probe_env, "read", "0x02000000", "4", core="m55_he")
        return [*(i.message for i in issues), *lines]

    assert any("run `tan reset`; it restarts Linux too." in text for text in run())
    folder = open_flash(test_probe_command.SERIAL)
    said = run()
    _no_advice(said, folder)
    assert any("The debug port may now be stuck." in text for text in said)


def test_the_connection_test_of_tan_doctor(tmp_path, monkeypatch, open_flash):
    bench = Bench(tmp_path, monkeypatch)
    bench.answers = [Spawned(NOT_OPENED, returncode=1)]
    assert "unplug it and plug it in" in bench.verdict()[1]
    folder = open_flash(DOCTOR_SERIAL)
    said = bench.verdict()[1]
    _no_advice([said], folder)
    assert "Close other programs that use it, then run the command again." in said


@posix_only
def test_tan_reset_offers_no_switch(reset_env, monkeypatch, open_flash):
    jl = test_reset_command.FakeJlink(monkeypatch)

    def spawn(argv, script, *args, **kw):
        out = jl._spawn(argv, script, *args, **kw)
        return out if "ShowEmuList" in script else Spawned("J-Link>r0\n", returncode=139)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)

    def run():
        _rc, _data, issues, lines = test_reset_command._run(reset_env)
        return [*(i.message for i in issues), *lines]

    before = run()
    assert any("which ends with the release, or switch the board off and on." in text for text in before), before
    sent = len(jl.scripts)
    folder = open_flash(test_reset_command.SERIAL)
    said = run()
    assert len(jl.scripts) == 2 * sent  # it still does the same
    assert not any("off and on" in text for text in said)
    assert any("run `tan reset --allow-incomplete-flash` again, which ends with the release. An earlier flash" in text
               and folder in text for text in said)


def test_a_plain_flash_that_cannot_open_the_probe(tmp_path, monkeypatch, open_flash):
    """The way out leads to this command, so it must not say "unplug" itself. J-Link never lists the
    probes, so nothing is written."""
    fake = sector_guard.JLink(monkeypatch)
    real, sent = jlink_double.now(), []

    def spawn(argv, script, *args, **kw):
        sent.append(script)
        return Spawned(NOT_OPENED, returncode=1) if "ShowEmuList" in script else real(argv, script, *args, **kw)

    jlink_double.put(monkeypatch, spawn)
    run = lambda: sector_guard._message(  # noqa: E731
        sector_guard._flash(tmp_path, monkeypatch, probe_kwargs=sector_guard.ON_C))
    before = run()
    assert "or unplug it and plug it in" in before and "An earlier flash" not in before
    folder = open_flash(sector_guard.C_SERIAL)
    said = run()
    _no_advice([said], folder)
    assert "Close other programs that use it, then run the command again" in said
    assert said.count("An earlier flash") == said.count("keep it switched on") == said.count(WAY_OUT) == 1
    assert fake.scripts == [] and all("ShowEmuList" in script for script in sent)


def test_tan_monitor_warns_for_any_open_flash(monkeypatch, open_flash):
    test_monitor_break_uboot._serial(monkeypatch, reply=b"noise")

    def run():
        out = test_monitor_break_uboot.run(["--non-interactive", "--break-timeout", "0.3"])
        return test_monitor_break_uboot.envelope(out)["issues"][0]["message"]

    assert run().endswith("; power-cycle the board and retry, or raise --break-timeout.")
    folder = open_flash("000999000002")
    said = run()
    assert re.search(r"no prompt `.*` within 0\.3s on \S+\. An earlier flash on this PC did not end well", said)
    assert folder in said and said.endswith(
        "keep it switched on. To repair it, run that `tan flash` again. Only if that was another board, "
        "power-cycle this one and retry, or raise --break-timeout.")


@pytest.mark.parametrize("stopped", [True, False])
def test_the_words_after_an_interrupted_pulse(open_flash, stopped):
    from tan.core.jlink_words import Words  # noqa: PLC0415
    from tan.core.jlink_session import MAYBE_IN_RESET, SURVIVOR  # noqa: PLC0415

    open_flash()
    text = MAYBE_IN_RESET if stopped else Words(SURVIVOR, " ", MAYBE_IN_RESET)
    assert "off and on" not in flash_ram_halt.without_restart(None, text)


@posix_only
def test_tan_probe_regs_offers_no_load_into_the_ram(probe_env, monkeypatch, open_flash):
    """After a reset it says "flash again or run a program in the RAM". Only the first is right then."""
    test_probe_regs.RegsJlink(monkeypatch, reset_in="state")
    run = lambda: [i.message for i in test_probe_regs._regs(probe_env)[2]]  # noqa: E731
    before = run()
    assert any("with `tan flash --ram`. Both destroy" in text for text in before), before
    folder = open_flash(test_probe_command.SERIAL)
    said = run()
    _no_advice(said, folder)
    assert any("flash the board again. That destroys the state that you want to see." in text for text in said)
    assert "--ram" not in " ".join(said)
