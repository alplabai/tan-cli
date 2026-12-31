# SPDX-License-Identifier: Apache-2.0
"""`tan probe boot-list` (tan-cli#1696): which programs an E1M-AEN board starts, read from the
boot list (ATOC) in its MRAM. It can restart a board whose M55 cores are off: tan sends no
write, halt or reset, but J-Link can reset the board when it finds no core.

Three J-Link sessions: the chip ID without a CPU attach, so that another board is refused
before any `connect`; the 16-byte trailer; the package and the trailer again. The last two
attach like `tan probe read` and check the chip ID once more (`tan.commands.boot_list_reader`).
Both also read the state of the core before and after (`tan.commands.probe_live`): a list that was read
while the core was in lockup or restarted can look damaged, and may be fine (tan-cli#1755)."""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from tan.commands import probe_cmd as pc
from tan.commands import probe_live
from tan.commands.boot_list_reader import NotRead, read_boot_list, som_preset
from tan.commands.build_output import resolve_metadata_sdk_root
from tan.core import boot_list_read as br
from tan.core import boot_list_report as report
from tan.core import jlink_session as js
from tan.core import probe_live as live
from tan.core import probe_plan as pp
from tan.core.atoc_region import AtocRegion, AtocRegionError
from tan.core.atoc_table import DAMAGED, EMPTY, OK, UNKNOWN_FORMAT, UNREADABLE, AtocTable
from tan.envelope import Issue
from tan.exit_codes import ExitCode

_SDK_HINT = "Pass --sdk-root with the path of an alp-sdk checkout and run the command again."


class _Refused(Exception):
    """Nothing may be read, or a session failed or showed another board."""

    def __init__(self, issue: Issue) -> None:
        super().__init__(issue.message)
        self.issue = issue


def _unresolved(why: str) -> _Refused:
    return _Refused(Issue(
        "probe.part-unresolved", "error",
        f"tan does not know where this board keeps its boot list: {why}. {_SDK_HINT}"))


def _check_part(sku: str, part: str | None) -> None:
    if part and not part.startswith(br.ENSEMBLE):
        raise _Refused(Issue(
            "probe.board-unsupported", "error",
            f"`tan probe boot-list` is only for E1M AEN boards, but the build is for "
            f"{sku or 'a board'} with the chip {part}. Use --build-root with a build for the "
            "connected board, or run the command outside this project."))


def _region(run: pc._Run) -> AtocRegion:
    """From the module that the build names, else from all E1M AEN modules in the metadata,
    which must agree."""
    sku, stated = run.part
    if not sku:
        _check_part(sku, stated)
    sdk = resolve_metadata_sdk_root(run.where[1], run.where[0])
    folder = os.path.join(str(sdk), "metadata", "e1m_modules") if sdk else ""
    if sku:
        preset = som_preset(os.path.join(folder, f"{sku}.yaml")) if folder else None
        silicon = (preset or {}).get("silicon")
        _check_part(sku, pp.manifest_part(sku, silicon if isinstance(silicon, str) else None, stated))
        presets = {sku: preset} if preset else {}
    else:
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        found = {n[:-5]: som_preset(os.path.join(folder, n)) for n in names if n.endswith(".yaml")}
        presets = {n: p for n, p in found.items()
                   if p and str(p.get("silicon")).startswith(br.ENSEMBLE)}
    if not presets:
        raise _unresolved(f"there is no usable alp-sdk metadata for {sku or 'the E1M AEN modules'}")
    try:
        return br.board_region({n: p.get("memory_map") for n, p in presets.items()})
    except AtocRegionError as err:
        raise _unresolved(str(err)) from err


def boot_list(run: pc._Run) -> pc._Result:
    try:
        region = _region(run)
    except _Refused as err:
        return pc._stop(run, err.issue, rc=ExitCode.VALIDATION_FAILURE)
    except pp.PartConflict as err:
        return pc._stop(run, pc._prepare_issue(err))
    bad = pc.read_gate(run)
    if bad:  # nothing attached
        return _unreadable(run, region, bad)
    seen = _Seen()
    try:
        table, _a32 = read_boot_list(partial(_ask, run, seen), run.pre, run.options, region)
    except _Refused as err:
        return _unreadable(run, region, err.issue)
    except NotRead as err:
        changed = str(err) == report.CHANGED
        attached = None if changed else run.report["attached"]["ap"]
        # After a failed read, a missing state of the core only repeats that J-Link could not read.
        more = _warning(seen) if changed or seen.doubt and seen.doubt.halt_helps else []
        return _unreadable(run, region, Issue(
            "probe.read-failed", "error", pc.with_stuck_port(str(err), attached)), *more)
    return _show(run, region, table, seen)


@dataclass
class _Seen:
    """The first reason to doubt what the sessions read, and `--halt` for a dump (`probe_live.halt_option`)."""

    doubt: live.Doubt | None = None
    option: str | None = None


def _warning(seen: _Seen) -> list[Issue]:
    return [] if seen.doubt is None else [
        Issue("probe.read-unreliable", "warning", live.list_warning(seen.doubt))]


def _unreadable(run: pc._Run, region: AtocRegion, issue: Issue, *more: Issue) -> pc._Result:
    run.report["bootList"] = report.list_data(AtocTable(UNREADABLE, issue.message), region)
    return pc._stop(run, issue, *more)


def _session_issue(run: pc._Run, res: js.SessionResult) -> Issue:
    issue = pc.session_issue(run, res, "The boot list could not be read", True)
    if res.refused or res.message() is not None:
        return issue
    return replace(issue, message=f"{issue.message.rstrip('.')}. {report.CHECK_AND_REPEAT}")


def _ask(run: pc._Run, seen: _Seen, label: str, script: str, **job: Any) -> js.SessionResult:
    """One session of `read_boot_list`; the board and the core are checked in each."""
    res = pc.session(run, label, live.with_samples(run.pre, script), **job)
    bad = pc.attach_issue(run, res.facts) if res.ok else _session_issue(run, res)
    if bad:
        raise _Refused(bad)
    doubt = probe_live.look(run, label, res)
    if doubt and not seen.doubt:
        seen.doubt, seen.option = doubt, probe_live.halt_option(run, res)
    return res


def _show(run: pc._Run, region: AtocRegion, table: AtocTable, seen: _Seen) -> pc._Result:
    run.report["bootList"] = report.list_data(table, region)
    warning = _warning(seen)
    said = [f"probe boot-list: {i.message}" for i in warning]
    if table.state == EMPTY:
        return pc._finish(run, ExitCode.SUCCESS, [report.EMPTY_LINE, *said], *warning)
    entries = report.entry_lines(table)
    if table.state == OK:
        return pc._finish(run, ExitCode.SUCCESS, entries + report.ok_lines(table) + said, *warning)
    message = report.bad_list_message(table, region, run.core) if seen.doubt is None else live.bad_list(
        seen.doubt, live.dump_command(region.mram_start, region.end - region.mram_start, seen.option))
    if table.state not in (DAMAGED, UNKNOWN_FORMAT):
        return pc._stop(run, Issue("probe.read-failed", "error", message), *warning)
    issue = (Issue("probe.boot-list-damaged", "error", message) if table.state == DAMAGED
             else Issue("probe.boot-list-unknown-format", "error", message))
    head = [f"probe boot-list: {message}", *(["The list has these entries:"] if entries else [])]
    return pc._finish(run, ExitCode.RUNTIME_FAILURE, head + entries, issue, *warning)
