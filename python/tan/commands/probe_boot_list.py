# SPDX-License-Identifier: Apache-2.0
"""`tan probe boot-list` (tan-cli#1696): which programs an E1M-AEN board starts, read from the
boot list (ATOC) in its MRAM. It can restart a board whose M55 cores are off: tan sends no
write, halt or reset, but J-Link can reset the board when it finds no core.

Three J-Link sessions: the chip ID without a CPU attach, so that another board is refused
before any `connect`; the 16-byte trailer; the package and the trailer again. The last two
attach like `tan probe read` and check the chip ID once more. `tan.core.boot_list_read` says
what is read and why."""
from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import probe_cmd as pc
from tan.commands.build_output import resolve_metadata_sdk_root
from tan.core import boot_list_read as br
from tan.core import boot_list_report as report
from tan.core import jlink_session as js
from tan.core import probe_dump as pd
from tan.core import probe_plan as pp
from tan.core.atoc_region import AtocRegion, AtocRegionError
from tan.core.atoc_table import DAMAGED, EMPTY, OK, UNKNOWN_FORMAT, UNREADABLE, AtocTable, parse_atoc
from tan.core.flow_d_report import hex_addr
from tan.core.som_schema_version import is_supported_som_schema_version
from tan.core.system_manifest import SystemManifestError, load_yaml_document
from tan.envelope import Issue
from tan.exit_codes import ExitCode

_SDK_HINT = "Pass --sdk-root with the path of an alp-sdk checkout and run the command again."


class _Refused(Exception):
    """Nothing may be read; no J-Link was started."""

    def __init__(self, issue: Issue) -> None:
        super().__init__(issue.message)
        self.issue = issue


def _unresolved(why: str) -> _Refused:
    return _Refused(Issue(
        "probe.part-unresolved", "error",
        f"tan does not know where this board keeps its boot list: {why}. {_SDK_HINT}"))


def _preset(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            root = load_yaml_document(fh.read())
    except (OSError, UnicodeDecodeError, SystemManifestError):
        return None
    usable = isinstance(root, dict) and is_supported_som_schema_version(root.get("schema_version"))
    return root if usable else None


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
        preset = _preset(os.path.join(folder, f"{sku}.yaml")) if folder else None
        silicon = (preset or {}).get("silicon")
        _check_part(sku, pp.manifest_part(sku, silicon if isinstance(silicon, str) else None, stated))
        presets = {sku: preset} if preset else {}
    else:
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        found = {n[:-5]: _preset(os.path.join(folder, n)) for n in names if n.endswith(".yaml")}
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
    first = _first_trailer(run, region)
    if isinstance(first, Issue):
        return _unreadable(run, region, first)
    directory = tempfile.mkdtemp(prefix="tan-boot-list-")
    try:
        table = _package(run, region, first, os.path.join(directory, "region.bin"))
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return _unreadable(run, region, table) if isinstance(table, Issue) else _show(run, region, table)


def _unreadable(run: pc._Run, region: AtocRegion, issue: Issue) -> pc._Result:
    run.report["bootList"] = report.list_data(AtocTable(UNREADABLE, issue.message), region)
    return pc._stop(run, issue)


def _read_failed(why: str) -> Issue:
    return Issue("probe.read-failed", "error",
                 f"The boot list could not be read: {why}. {report.CHECK_AND_REPEAT}")


def _session_issue(run: pc._Run, res: js.SessionResult) -> Issue:
    issue = pc.session_issue(run, res, "The boot list could not be read", True)
    if res.refused or res.message() is not None:
        return issue
    return replace(issue, message=f"{issue.message.rstrip('.')}. {report.CHECK_AND_REPEAT}")


def _first_trailer(run: pc._Run, region: AtocRegion) -> bytes | Issue:
    address, count = br.trailer_address(region), br.TRAILER_BYTES // 4
    res = pc.session(run, "trailer", pp.read_script(run.pre, address, count))
    if not res.ok:
        return _session_issue(run, res)
    bad = pc.attach_issue(run, res.facts)
    if bad:
        return bad
    words = res.facts.words(address, count)
    if words is None:
        return _read_failed(f"J-Link could not read the memory at {hex_addr(address)}")
    return br.trailer_bytes(words)


def _package(run: pc._Run, region: AtocRegion, first: bytes, staged: str) -> AtocTable | Issue:
    """The second read, decoded. The trailer must be the same before, in and after it."""
    address, length = br.read_range(first, region)
    speed = int(run.options[run.options.index("-speed") + 1])
    res = pc.session(
        run, "bootList", br.list_script(run.pre, staged, region, address, length),
        options=pd.dump_options(run.options),
        timeout_s=pd.dump_timeout_s(length, speed, js.time_limit_s(js.Kind.READ)),
        work_s=pd.dump_timeout_s(length, speed, 0.0),
        prepare=lambda: fc._unlink(staged),  # never use what a crashed try left behind
    )
    if not res.ok:
        return _session_issue(run, res)
    bad = pc.attach_issue(run, res.facts)
    if bad:
        return bad
    try:
        with open(staged, "rb") as fh:
            data = fh.read()
    except OSError:
        data = None
    last = res.facts.words(br.trailer_address(region), br.TRAILER_BYTES // 4)
    problem = pd.size_problem(length, None if data is None else len(data))
    if problem or data is None or last is None or res.facts.memory_error or res.facts.core_error:
        return _read_failed(problem or f"J-Link could not read the memory from {hex_addr(address)} on")
    if not br.same_list(first, data, br.trailer_bytes(last)):
        return Issue("probe.read-failed", "error", report.CHANGED)
    return report.judge(parse_atoc(data, address, region), data, address)


def _show(run: pc._Run, region: AtocRegion, table: AtocTable) -> pc._Result:
    run.report["bootList"] = report.list_data(table, region)
    if table.state == EMPTY:
        return pc._finish(run, ExitCode.SUCCESS, [report.EMPTY_LINE])
    entries = report.entry_lines(table)
    if table.state == OK:
        return pc._finish(run, ExitCode.SUCCESS, entries + report.ok_lines(table))
    message = report.bad_list_message(table, region)
    if table.state not in (DAMAGED, UNKNOWN_FORMAT):
        return pc._stop(run, Issue("probe.read-failed", "error", message))
    issue = (Issue("probe.boot-list-damaged", "error", message) if table.state == DAMAGED
             else Issue("probe.boot-list-unknown-format", "error", message))
    head = [f"probe boot-list: {message}", *(["The list has these entries:"] if entries else [])]
    return pc._finish(run, ExitCode.RUNTIME_FAILURE, head + entries, issue)
