# SPDX-License-Identifier: Apache-2.0
"""How `tan doctor` finds J-Link Commander, reads its version and tests the connection to the
board (tan-cli#1694).

The same finder as `tan flash`, so doctor judges the J-Link a flash would use, and the same
sessions as `tan probe` (`tan.commands.jlink_runner`): `-NoGui 1`, and `exec
DisableAutoUpdateFW` as the first script line."""
from __future__ import annotations

from dataclasses import replace
from typing import Any, NamedTuple, Sequence

import typer

from tan.commands import flash_cmd as fc
from tan.commands import jlink_lease
from tan.commands import jlink_runner as jr
from tan.commands import probe_cmd as pc
from tan.commands.flash_old_records import is_wrapper
from tan.commands.flash_ram_halt import without_restart
from tan.core import jlink_session as js
from tan.core import probe_plan as pp
from tan.core.flash_plan import FlashPlanError
from tan.core.jlink_binary import (
    ENV_OVERRIDE,
    JlinkBinary,
    installed,
    named_refusal,
    passed_over_note,
    resolve_jlink,
    skipped_note,
)
from tan.core.jlink_lease_messages import version_skipped
from tan.core.jlink_output import known_problem, loader_version, session_problem, version_text
from tan.core.probe import PROBE_TIMEOUT_S
from tan.core.ram_run import RamRunError


#: The issue code of `skipped_check`.
VERSION_SKIPPED = "doctor.jlink-version-skipped"


class Commander(NamedTuple):
    """`path`: the Commander `tan flash` would run for the project. `problem`: why the
    binary `TAN_JLINK` names is unusable; tan never replaces a named binary by another one,
    so doctor does not either. `note`: a `JLink.exe` or an install folder tan did not use
    although it may be SEGGER's, and how to choose it. `on_path`: it is the one on PATH."""

    path: str | None = None
    problem: str | None = None
    note: str = ""
    on_path: bool = False


def find_commander(project_dir: str) -> Commander:
    found = resolve_jlink(None, project_dir=project_dir)
    note = skipped_note(project_dir=project_dir)
    if found is not None:
        return Commander(found.path, note=f"{note} {passed_over_note(found)}".strip(),
                         on_path=found.source == "PATH")
    return Commander(problem=named_refusal(None), note=note)


def _runner(jlink_exe: str, name: str, guard: Any = None) -> jr.JlinkRunner:
    return jr.JlinkRunner(JlinkBinary(jlink_exe, "doctor"), "tan doctor", jr.transcript_file(name),
                          guard, script_prefix="tan-doctor-")


class _Banner(str):
    """What the program printed. `stopped`: the first line of one that failed before J-Link
    started, such as a wrapper that refused; the missing version then says nothing about
    J-Link's."""

    stopped: str | None = None
    #: who writes the flash now: then the program was not started
    skipped: str | None = None


def jlink_banner(jlink_exe: str, timeout: int = PROBE_TIMEOUT_S) -> str | None:
    """What Commander prints when it starts, version first, or `None` when it printed
    nothing or could not run.

    Its script only switches the probe firmware update off and exits, so this start opens no
    probe. There is no version option (`-?` is refused, tan-cli#641). The output counts
    whatever the exit status is, because the version is printed before Commander decides that.

    Commander only: `JLinkGDBServerCL` runs no script and would hold its port until the
    timeout. One try: an editor stops `tan doctor` after 60 s."""
    banner = _Banner()
    banner.skipped = jlink_lease.write_runs(jlink_exe)
    if banner.skipped:  # this start opens no probe, but nothing may start beside a write
        return banner
    res = _runner(jlink_exe, "doctor-version").run(
        jr.Job(js.Kind.IDENTIFY, "version", "exit\n", timeout_s=timeout, repeat=False))
    banner = _Banner(res.facts.text.strip())
    if res.returncode:
        banner.stopped = res.facts.foreign_line
    return banner or None


def banner_version(banner: str | None) -> tuple[int, int] | None:
    """The J-Link version a banner states, `(9, 50)` for V9.50: the one that `tan flash` decides by."""
    version = loader_version(banner or "")
    return version[:2] if version else None


def skipped_check(jlink_exe: str | None, banner: str | None) -> Any:
    """The `jlink` check during a write, else `None`. It is `unknown`: nothing is wrong."""
    from tan.commands.doctor_cmd import Check  # noqa: PLC0415 -- it imports this module

    who = getattr(banner, "skipped", None)
    return Check(
        "jlink", "unknown", f"J-Link tools found at {jlink_exe}. {version_skipped(who)}",
        code=VERSION_SKIPPED, scope="host") if who else None


def with_newer(check: Any, jlink: Commander, banner: str | None) -> Any:
    """The `jlink` check, as a warning when the J-Link from PATH is older than an installed one
    (tan-cli#1693). Not for a wrapper script: its J-Link can run on another PC."""
    used = loader_version(banner or "")
    if not (jlink.path and jlink.on_path and used) or is_wrapper(jlink.path):
        return check
    for program, (number, letter) in installed():
        version = (*divmod(number, 100), letter)
        if version <= used:
            break
        if known_problem(version[:2]) is None:
            return replace(
                check, status="warn",
                detail=f"tan uses J-Link {version_text(used)} from PATH ({jlink.path}), but the newer "
                       f"{version_text(version)} is installed ({program}). {check.detail}",
                fix=f"Set {ENV_OVERRIDE} to {program}, or put its folder first on PATH.")
    return check


def stopped_line(banner: str | None) -> str | None:
    """`_Banner.stopped`, when there is a banner."""
    return getattr(banner, "stopped", None)


# ── the connection ──────────────────────────────────────────────────────────

#: `Check.status`, `.detail` and `.fix`
_Verdict = tuple[str, str, "str | None"]


NOT_ASKED_FOR: _Verdict = (
    "unknown",
    "Not tested. Run `tan doctor --connection` when no other program uses the probe.", None)


def tests_connection(option: bool | None, unattended: bool, chosen: bool = False) -> bool:
    """Whether `tan doctor` opens the probe; `option` is `--connection/--no-connection`, and
    `chosen` says that `--probe-serial` or `--probe-usb-path` names a probe to test. The
    only place with the default. Programs from SEGGER share the probe, so the test can disturb
    a debug session. `unattended` is a run nobody may have asked for: `--format json`, which an
    editor starts by itself at any time, `--ci` or `--non-interactive`."""
    return chosen or not unattended if option is None else option


def usb_path_option(value: str | None) -> str | None:
    """`--probe-usb-path`, refused like the one of `tan probe`."""
    if value is not None and not fc.is_valid_usb_path(value):
        raise typer.BadParameter(
            f"{value!r} is not a USB port path like 3-4.2 (<bus>-<port>[.<port>...])",
            param_hint="--probe-usb-path")
    return value


def connection_verdict(
    commander: Commander, project_dir: str, probe_serial: str | None = None,
    probe_usb_path: str | None = None,
) -> _Verdict:
    """Does the board answer over J-Link? The probe check and one DP-level read of the SW-DP
    ID, as in `tan probe identify`: no `connect`, no halt, no reset, no write. A missing probe
    or board is a warning, because a host can build without them."""
    if commander.path is None:
        return "unknown", "Not tested: tan has no J-Link program to run.", None
    try:
        return _test(commander.path, project_dir, probe_serial, probe_usb_path)
    except Exception as err:  # noqa: BLE001 -- one check must not lose the whole report
        return ("unknown", "Not tested: an unexpected error in tan stopped the test "
                f"({type(err).__name__}: {err}).", None)


def _test(
    jlink_exe: str, project_dir: str, probe_serial: str | None, probe_usb_path: str | None
) -> _Verdict:
    slices, *_rest = pc._load_slices(f"{project_dir}/build")
    flash_args = _agreed([args for _core, args in slices])
    ctx = fc._Context(
        sku="", build_root="", sdk_root="", dry_run=False, skip_missing_tools=False,
        force_confirm=False, capture=True, project_dir=project_dir, probe_serial=probe_serial,
        probe_usb_path=probe_usb_path)
    try:
        flash_args, selection, snapshot = fc._flow_d_probe_selection(flash_args, ctx, reads=True)
        pre, _speed, expected = pc._attach_params(flash_args, {})
    except (FlashPlanError, RamRunError) as err:
        return _warning(f"tan cannot use the project's system manifest: {err}")
    if selection.refusal_code is not None:
        return _warning(jr.selection_words(selection, snapshot))
    if snapshot is not None and not snapshot:  # tan's own look at USB, before a wrapper guesses
        return _warning(js.SENTENCES[js.Cause.NO_PROBE])
    runner = _runner(jlink_exe, "doctor", fc._ProbeGuard(selection, snapshot, None, None))
    res = runner.run(jr.Job(js.Kind.IDENTIFY, "connection", pp.dp_script(pre),
                            check=session_problem, expected_dpidr=expected))
    runner.close()
    if (problem := _why_not(res, expected)) is not None:
        problem = without_restart(runner.guard, problem)
    notes = [js.retries(res), None if res.stopped else js.MAY_STILL_RUN,
             js.firmware_doubt_words(res.firmware_doubt) if res.firmware_doubt else None]
    said = " ".join(n for n in (problem or _works(runner, res, expected), *notes) if n)
    if problem is None:
        return "pass", said, None
    no_id = res.ok and res.facts.dpidr is None and js.no_id(res.facts)[0] is None
    return _warning(said, runner.transcript_path, known=not no_id)


def _agreed(slices: Sequence[Any]) -> dict[str, Any]:
    """What the slices of the project's build say about the connection, where they agree.
    `flash_args` that are no mapping say nothing."""
    agreed = {}
    for key in ("jlink_serial", "jlink_speed", "expect_dpidr"):
        values = [args[key] for args in slices
                  if isinstance(args, dict) and args.get(key) is not None]
        if key == "expect_dpidr":
            values = [v for v in map(_sw_dp_id, values) if v is not None]
        if values and all(v == values[0] for v in values):
            agreed[key] = values[0]
    return agreed


def _sw_dp_id(value: Any) -> str | None:
    """`expect_dpidr` in one spelling (YAML reads it as a number without quotes), or `None`
    when it is no number: a placeholder such as `TBD` leaves nothing to compare."""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"0x{value:08X}"
    try:
        return f"0x{int(value, 16):08X}" if isinstance(value, str) else None
    except ValueError:
        return None


def _why_not(res: js.SessionResult, expected: str | None) -> str | None:
    if not res.ok:
        return res.message() or f"The connection test failed: {res.problem}."
    if res.facts.dpidr is None or js.unpowered(res.facts):
        return js.no_id(res.facts)[1]  # `_warning` names the transcript
    if pp.dpidr_state(expected, res.facts.dpidr) is not None:
        return (f"The chip that answered has the SW-DP ID {res.facts.dpidr}, but the project's "
                f"build expects {expected}. Connect the board that the project is for, or build "
                "for this one.")
    return None


def _works(runner: jr.JlinkRunner, res: js.SessionResult, expected: str | None) -> str:
    facts = res.facts
    # Other chips can have the same ID, so it is not called one.
    chip = " (the ID that an Alif Ensemble E8 has)" if int(facts.dpidr, 16) == pp.AEN_DPIDR else ""
    match = ", as the project's build expects" if expected else ""
    volts = "" if facts.volts is None else f", target voltage {facts.volts:.1f} V"
    return (f"The J-Link probe (serial {runner.serial or facts.serial}) and the chip answer: SW-DP "
            f"ID {facts.dpidr}{chip}{match}{volts}. The core and the console were not tested.")


def _warning(words: str, transcript: str | None = None, known: bool = True) -> _Verdict:
    """`words` in terms of what `tan doctor` has: no `--jlink` option. `known`: they name
    something that the user can correct."""
    words = words.replace("--jlink", "TAN_JLINK")
    fix = (f"{'Correct this, then test' if known else 'Test'} the connection alone with "
           "`tan probe identify`.")
    if transcript is not None:
        fix += f" The J-Link transcript is {transcript}."
    return "warn", words, fix
