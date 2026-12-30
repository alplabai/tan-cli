# SPDX-License-Identifier: Apache-2.0
"""A `west flash` that starts J-Link by itself (tan-cli#1693): the `jlink` runner of Zephyr.

Where the SDK names a J-Link flash device for the chip, tan has a better way, Flow D, so it refuses this
runner before anything starts. On every other board, also an Alif Ensemble one without that device, this
is a normal way to flash. tan cannot check what that J-Link does, but it keeps the two rules that protect
a write: no other J-Link of tan uses the probe meanwhile (`jlink_lease`), and tan never stops it
(`jlink_detached`), so there is no time limit and the first Ctrl-C waits. And tan never guesses: with several
probes, `--probe-serial` must name one (`with_probe`).

When tan cannot read the name of the runner, it says so and does not stop `west` either. Every other
runner and every other method of `tan flash` has no time limit either, but ends with a signal
(`flash_long_write`)."""
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from tan.commands import flash_atoc_guard as atoc_guard
from tan.commands import flash_cmd as fc
from tan.commands import (
    flash_detached, flash_listing, flash_long_write, flash_raw, flash_stopped, jlink_choice, jlink_lease,
    jlink_missing, jlink_notes)
from tan.commands import jlink_detached as jd
from tan.commands.flash_old_records import Refused
from tan.core import flash_backup as backup
from tan.core import flow_d_messages as messages
from tan.core import jlink_lease_messages as lease_messages
from tan.core import west_jlink_messages as words
from tan.core import west_probe
from tan.core.atoc_guard import parse_domain_build_dirs, parse_flash_runner
from tan.core.boot_list_read import ENSEMBLE
from tan.core.flash_plan import PIPE, FlashPlan, fa_str, zephyr_west_build_dir
from tan.core.jlink_probe import CODE_AMBIGUOUS, CODE_NOT_FOUND, ProbeSelection, canon_serial, probe_set
from tan.core.tool_lookup import resolve_program_positions
from tan.envelope import Issue

JLINK = "jlink"
_TEMP = "tan-west-"
#: The codes of a refused lease (`flash_sector_guard.refusal_issue`). Any other is `flash.entry-failed`.
_CODES = {
    jlink_lease.CODE_BUSY: "flash.probe-busy",
    jlink_lease.CODE_STILL_RUNNING: "flash.jlink-still-running"}


@dataclass
class WestOutcome(fc._Outcome):
    #: why `west` was not started, as an issue code
    issue_code: str | None = None
    #: the same as one of the codes of `jlink_probe`
    probe_refusal: str | None = None
    #: whether `west` and its J-Link have ended
    ended: bool = True


# ── before anything starts ──────────────────────────────────────────────────


def refusal(ctx: Any, method: str, flash_args: Any, artefact: str, report: dict[str, Any]) -> str | None:
    """Why this entry must not start, else `None`. `report["west"]` is there when `west flash` starts
    J-Link by itself, or can. `flash_args`: with the absolute `build_dir`."""
    if method != atoc_guard.WEST_FLASH:
        return None
    runner, reason = _runner(flash_args, zephyr_west_build_dir(flash_args, artefact), ctx.sdk_root)
    if runner is None:
        report["west"] = {"runner": None, "reason": reason}
    if runner != JLINK:
        return None
    # Without this device tan has no way of its own to write the chip, for example an E4 today.
    refused = bool(flash_raw._flash_device(ctx))
    report["west"] = {"runner": runner, "refused": refused}
    if (ctx.silicon or "").startswith(ENSEMBLE) and flash_raw._sku_variant(ctx) is None:
        report["west"]["chipDataUnread"] = True
    return words.REFUSED if refused else None


def _runner(flash_args: Any, build_dir: str, sdk_root: str) -> tuple[str | None, str]:
    """The runner that `west flash` uses, or `None` and why tan does not know it."""
    if (named := fa_str(flash_args, "runner")) is not None:
        return named, ""
    facts = atoc_guard.runner_facts(flash_args, build_dir, sdk_root)
    if facts.runner is not None:
        return facts.runner, ""
    # Without `alif_flash`, a build with a boot loader is normal: `west` flashes each image.
    images = _images(flash_args, build_dir)
    runners = {runner for runner, _args in images}
    if JLINK in runners:
        return JLINK, ""  # it starts J-Link at least once
    if len(images) < 2 and not any(runners):
        return None, facts.unknown_reason or ""
    return (None, words.several(len(images))) if None in runners else ("/".join(sorted(runners)), "")


def _images(flash_args: Any, build_dir: str) -> list[tuple[str | None, str | None]]:
    """Of every image that `west flash` writes: the runner, and an argument that can name a probe."""
    domains = atoc_guard._read_text(os.path.join(build_dir, "domains.yaml"))
    folders = [""] if domains is None else west_probe.flashed(domains, parse_domain_build_dirs(domains) or [])
    texts = [atoc_guard._read_text(os.path.join(build_dir, f, "zephyr", "runners.yaml")) or "" for f in folders]
    named = fa_str(flash_args, "runner")
    return [(named or parse_flash_runner(text), west_probe.names_a_probe(text)) for text in texts]


def option_problem(target: Any, method: str, ctx: Any) -> str | None:
    """Why the option for the probe cannot reach every J-Link of this entry, or the next step. `None`: it can.
    `west` gives `--dev-id` to the runner of every image, and for another one it means something else."""
    artefact = target.output_artefact or target.firmware_path
    if method != atoc_guard.WEST_FLASH or not artefact:
        return words.OTHER_METHOD
    flash_args = fc.absolutise_build_dir(target.flash_args, fc._west_cwd(ctx))
    path = fc.resolve_artefact_path(artefact, ctx.build_root, ctx.sdk_root, fc._is_file)
    images = _images(flash_args, zephyr_west_build_dir(flash_args, path))
    runners = {runner for runner, _args in images}
    if JLINK in runners and flash_raw._flash_device(ctx):
        return words.REFUSED
    if runners != {JLINK}:
        return words.OTHER_METHOD
    if argument := next(filter(None, (args for _runner, args in images)), None):
        return words.build_names_a_probe(argument)
    if ctx.probe_usb_path is None:
        return None
    return words.USE_SERIAL if _serial_works(ctx) else words.ONLY_ONE


def _serial_works(ctx: Any) -> bool:
    """Whether the whole run accepts `--probe-serial`, for a message that names it."""
    targets = getattr(ctx, "targets", ())
    return bool(targets) and not fc._probe_selector_unsupported(
        targets, replace(ctx, probe_serial="", probe_usb_path=None))


def with_probe(plan: FlashPlan, ctx: Any, report: dict[str, Any]) -> FlashPlan:
    """`plan` with the probe of `--probe-serial`, also for `--dry-run`. Raises `Refused` when it is not clear
    which probe `west` would use. A probe that the build names is no choice: two probes can share its number,
    and `west` builds again before it reads that name."""
    if (report.get("west") or {}).get("runner") != JLINK:
        return plan
    guard, _ = _guard(ctx, "", True)
    if guard.tripped:
        raise Refused(None, _tripped(guard, ctx, report), guard.tripped_code)
    if ctx.probe_serial is None:
        return plan
    return replace(plan, argv=(*plan.argv, "--dev-id", canon_serial(ctx.probe_serial)))


def _tripped(guard: Any, ctx: Any, report: dict[str, Any]) -> str:
    if not ctx.sessions.written:
        return guard.tripped
    return flash_listing.refused_choice(ctx, report, guard.selection, guard.snapshot, guard.tripped)


def notes(entry: Any) -> list[Issue]:
    west: Mapping[str, Any] = entry.extra.get("west") or {}
    refused = west.get("refused") or entry.issue_code or entry.probe_refusal
    if not west or refused or entry.status == "skipped":
        return []  # tan did not start `west`
    if west["runner"] is None:
        return [Issue("flash.west-jlink-unchecked", "warning",
                      f"{entry.id}: {words.unknown_runner(west['reason'])}")]
    if west.get("chipDataUnread"):
        return [Issue("flash.west-jlink-unchecked", "warning",
                      f"{entry.id}: {words.UNCHECKED}{words.CHIP_UNREAD}")]
    return [Issue("flash.west-jlink-unchecked", "info", f"{entry.id}: {words.UNCHECKED}")]


# ── the start ───────────────────────────────────────────────────────────────


def run(plan: FlashPlan, ctx: Any, entry_id: str, report: dict[str, Any]) -> fc._Outcome:
    """The start of every method without a J-Link of tan. `KeyboardInterrupt`: after a second Ctrl-C when
    `west` starts a J-Link or can start one, else after the first one."""
    west = report.get("west")
    if west is None:
        flash_stopped.cannot_tell()
        with flash_long_write.Held() as held:
            outcome = fc._execute(plan, ctx.capture, ctx.venv_bin, ctx.workspace)
            return held.tell(outcome, ctx, entry_id)
    guard, probes = _guard(ctx, entry_id, west["runner"] == JLINK)  # again: the probes can have changed
    if guard and guard.tripped:
        return WestOutcome(success=False, stderr=_tripped(guard, ctx, report), captured=ctx.capture,
                           started=False, probe_refusal=guard.tripped_code)
    if west["runner"] is None:  # tan does not know whether there will be a J-Link at all
        jlink_notes.rest(guard)  # `west` starts also when the probe is not stable: perhaps it needs none
        return _detached(plan, ctx, entry_id, west, guard)
    lease = jlink_lease.Lease(backup.FLASH, guard, None)
    try:
        if (refused := lease.take(jlink_notes.probe_names(guard))) is not None:
            return WestOutcome(
                success=False, stderr=lease_messages.for_west(refused.message), captured=ctx.capture,
                started=False, issue_code=_CODES.get(refused.code))
        outcome = _detached(plan, ctx, entry_id, west, guard)
    finally:
        lease.close()
    if outcome.success or not outcome.started or not getattr(outcome, "ended", False) or probes is not None:
        return outcome  # where tan sees the probes, it did not start `west` with an open question
    if words.build_failed(f"{outcome.stdout}\n{outcome.stderr}"):
        return outcome  # J-Link was never started
    asks = words.cannot_ask(plan.argv[plan.argv.index("--build-dir") + 1], _serial_works(ctx))
    said = outcome.stderr if outcome.stderr.strip() else outcome.stdout
    return replace(outcome, stderr=f"{said.rstrip()}\n{asks}")


def _guard(ctx: Any, entry_id: str, jlink: bool = False) -> tuple[Any, int | None]:
    """For the lease and the note: the probe of `--probe-serial` or the only one that tan sees, else one
    without a name. And how many J-Link can choose from, `None` when tan cannot see them. `tripped`: `west`
    must not start, because it could take the probe of another board. `jlink`: the runner is known. Where tan
    cannot see the probes, the number of `--probe-serial` goes on unchecked."""
    serial = getattr(ctx, "probe_serial", None)
    if serial is None or west_probe.is_serial(serial):
        selection, probes = jlink_missing.chosen(ctx.enumerate_probes or fc.enumerate_jlinks, cli_serial=serial)
    else:
        selection, probes = ProbeSelection(None, None, "cli-serial", None, refusal_code=CODE_NOT_FOUND), None
    if serial is not None or jlink and probes and len(probes) > 1:
        guard = fc._ProbeGuard(
            selection, probe_set(probes), ctx.enumerate_probes, None, ctx=ctx, entry_id=entry_id,
            tripped_code=selection.refusal_code)
        if selection.refusal_code is not None:
            guard.tripped = _not_clear(ctx, selection, guard.snapshot)
        return guard, 1
    only = probes[0] if probes and len(probes) == 1 else None
    guard = fc._ProbeGuard(
        ProbeSelection(only and only.serial, only and only.usb_path, "west", only and 1),
        probe_set(probes) if only else None, ctx.enumerate_probes, None, ctx=ctx, entry_id=entry_id)
    if only and selection.missing is not None:
        guard.selection, guard.tripped_code = selection, selection.refusal_code
        guard.tripped = lease_messages.another_is_there(
            selection.missing, (selection.serial or "", only.usb_path), round(jlink_notes.FRESH_S / 60),
            selection.forgets)
    return guard, None if probes is None else len(probes)


def _not_clear(ctx: Any, selection: ProbeSelection, snapshot: Any) -> str:
    if selection.refusal_code != CODE_AMBIGUOUS or selection.missing is not None:
        return jlink_choice.selection_words(selection, snapshot)
    found, serials = jlink_choice.probes(snapshot), {serial for _path, serial in snapshot}
    if selection.serial is None and len(serials) > 1:
        return words.nobody_chose(found, _serial_works(ctx))
    return words.same_serial(selection.serial or serials.pop(), found)


def _detached(plan: FlashPlan, ctx: Any, entry_id: str, west: dict[str, Any], guard: Any) -> fc._Outcome:
    """`west flash` as a session that tan must not stop. The program is found as in `flash_cmd._execute`."""
    argv = fc._programs_resolved_in_venv(list(plan.argv), ctx.venv_bin)
    venv_bin = ctx.venv_bin if argv != list(plan.argv) else None
    env = fc._resolution_env(venv_bin)
    resolved, unresolved = resolve_program_positions(argv, env, PIPE)
    if unresolved is not None:
        return fc._unresolved_program_outcome(unresolved, venv_bin, ctx.capture)
    try:
        ticket = _ticket()
    except (OSError, ValueError) as err:
        return WestOutcome(success=False, captured=ctx.capture, started=False, stderr=(
            f"could not make a folder for the output of `west flash`: {err}"))
    ticket.argv, ticket.cwd, ticket.west = argv, ctx.workspace, True
    # Its output goes to a file, and Python writes to a file in large blocks.
    ticket.env = {**env, "PYTHONUNBUFFERED": "1"}
    note = jlink_notes.apart(guard, ticket)
    log = str(ticket.folder / "stdout.log")
    flash_stopped.write_starts(None, log)
    result = jd.run_write(
        ticket, resolved[0], None if ctx.capture else flash_detached.Follow(ticket.folder).show)
    outcome = _finished(result, ctx, entry_id, west, log)
    jlink_notes.apart_ended(note, outcome)
    if outcome.ended and ticket.folder.parent.name.startswith(_TEMP):
        shutil.rmtree(ticket.folder.parent, ignore_errors=True)
    if result.end is jd.End.STILL_RUNNING:
        flash_stopped.leave_note()
        raise KeyboardInterrupt
    return outcome


def _ticket() -> jd.Ticket:
    """Below the temporary folder when the state folder cannot be used: `west flash` works without it."""
    with contextlib.suppress(OSError):
        return jd.open_session(jlink_notes.reads_folder(), "")
    return jd.open_session(tempfile.mkdtemp(prefix=_TEMP), "")


def _finished(
    result: jd.WriteResult, ctx: Any, entry_id: str, west: dict[str, Any], log: str,
) -> WestOutcome:
    flash_stopped.write_session(result.end, result.pid)
    flash_stopped.heard(result.signals)
    west["session"] = {
        "folder": str(result.folder), "pid": result.pid, "end": str(result.end),
        "survivesParent": result.survives_parent}
    if signal.SIGINT in result.signals:
        ctx.ctrl_c_in.append(entry_id)
    if any(n != signal.SIGINT for n in result.signals):
        ctx.stopped_by.append((entry_id, messages.STOP_SIGNAL_GOOD if (
            result.end is jd.End.ENDED and result.returncode == 0) else messages.STOP_SIGNAL))
    if result.end is jd.End.NOT_STARTED:
        return WestOutcome(
            success=False, stderr=f"could not spawn: {result.error}", captured=ctx.capture, started=False)
    ended = result.end is jd.End.ENDED
    good = ended and result.returncode == 0
    if good:
        flash_stopped.write_is_there()
    if result.end is jd.End.UNPROVEN:
        ctx.stopped_by.append((entry_id, messages.STOP_JLINK))
    return WestOutcome(
        success=good, stdout=result.stdout,
        stderr=result.stderr if ended else f"{result.stderr}\n{words.unproven(log)}",
        returncode=-1 if result.returncode is None else result.returncode, captured=ctx.capture, ended=ended)
