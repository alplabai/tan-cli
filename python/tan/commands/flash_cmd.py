# SPDX-License-Identifier: Apache-2.0
"""`tan flash` -- walk `build/system-manifest.yaml` and program every slice +
helper MCU onto attached hardware in `boot_order`.

Port of `crates/tan-cli/src/commands/flash/mod.rs`: the IO half only. Every
argv, decision and message is pure in `tan.core.flash_plan`; this module
resolves paths, probes PATH, spawns subprocesses and materialises the J-Link
Commander temp file.

**Per-entry rc convention**, mirroring `alp_flash._flash_entry` exactly:
`0` success / clean-dry-run / clean-skip-via-flag, `-1` silently skipped (no
`flash_method` / tools missing under `--skip-missing-tools` / an unresolved
`TBD` in `flash_args` / a `flash_policy` this run may not invoke, **#611**),
`>0` failed -- including an `output_artefact`/
`firmware_path` that is the unresolved `TBD` sentinel rather than a path
(**#222**: a `TBD` in `flash_args` skips, a `TBD` artefact fails).
`failed` counts only `rc > 0`; skipped
entries never count. Within rc 0, `status` further distinguishes a real/dry-run
`ok` from a `planned` entry -- the confirm gate declining a REAL write, nothing
programmed -- so a `--format json` consumer cannot mistake a no-op for a
completed flash (**I-30**: this used to report byte-identical to a real write).

**This command writes to hardware.** Two rules follow, and neither is style:

* Nothing but the single JSON envelope may reach stdout under `--format json`.
  Every spawned tool's output is CAPTURED in JSON mode (never inherited), and
  the human transcript goes to stderr.
* No exception may escape. A raw traceback is an empty stdout, and the
  extension then renders nothing at all with no error on either side. The guard
  in `flash` catches everything and reports `flash.internal-failure`; every
  helper it calls on its recovery path is chosen to be incapable of raising.

**Workspace venv + west topdir (tan-cli#289/#59/#61).** Rust resolves a
workspace venv (`venv_bin_dir`, so a GUI-launched editor's PATH-less `west` is
still found) and the west workspace topdir (`west_workspace_dir`, which
becomes each child's cwd so `west flash` can see alp-sdk's out-of-tree
runners). Both are resolved once per run in [`_run`] and threaded through
[`_Context`]: `venv_bin` widens the required-tool gate ([`_tool_available`])
and rewrites the spawned program to the venv's own copy
([`_programs_resolved_in_venv`]), and `workspace` becomes every spawned
child's cwd. The search itself is shared, not duplicated, with
`tan.commands.build.execute` -- both consume `tan.core.venv`.

**No spawn in this file ever gets a bare `argv[0]` (tan-cli#567).** The
required-tool gate ([`_tool_available`]) walks `$PATH` by hand specifically so
the current directory cannot supply a probe/programmer -- and then every spawn
below used to hand `subprocess` the bare identity, which on Windows is resolved
by `CreateProcess` (`lpApplicationName=NULL`), whose documented search order
puts *the current directory for the parent process* ahead of `%PATH%`. tan's
cwd for a flash is the customer's project. [`_execute`] now resolves every
program position -- `argv[0]` AND the token after a `"|"` -- through the same
`tan.core.tool_lookup` the build path has used since tan-cli#510, hands the
result to `subprocess` as **`executable=`** (`lpApplicationName` on Windows,
where a non-NULL value means no search happens at all; `execv` on POSIX, which
leaves the child's own `argv[0]` alone so a tool's diagnostics still read
`dd: ...` and not `/usr/bin/dd: ...`), and refuses the entry outright rather
than spawning a name the current directory could satisfy
([`_unresolved_program_outcome`]). The read-only DPIDR preflight gets the same
treatment, for the stronger reason that it is what decides which board the
write is about to go to.
"""
from __future__ import annotations

import codecs
import contextlib
import dataclasses
import errno
import functools
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from collections.abc import Sequence
from typing import Any, Callable, Mapping

#: POSIX-only, and the ONE reason this file has a conditional import
#: (tan-cli#541). `pty`/`termios`/`fcntl` do not exist on Windows at all --
#: `import pty` there raises `ModuleNotFoundError: termios` -- and CPython
#: ships no equivalent: the Windows console-pty primitive is ConPTY
#: (`CreatePseudoConsole`), which the standard library does not expose. So the
#: live-console tee runs a real pty on POSIX (the child keeps its `isatty()`
#: and therefore its progress bar) and falls back to the plain pipes on
#: Windows. That fallback is a STATED difference, not a silent one -- see
#: [`_open_console_pty`] and `_spawn`'s docstring, and tan-cli#541's own
#: acceptance list, which asks for exactly that.
try:  # pragma: no cover -- the except arm is Windows-only
    import fcntl
    import pty
    import struct
    import termios
except ImportError:  # pragma: no cover -- Windows has none of the four
    fcntl = pty = struct = termios = None  # type: ignore[assignment]

import typer

from tan.commands.flash_mram_guard import mram_link_guard, slot0_address
from tan.core.block_busy import HostFs, unused_device_refusal
from tan.core.mram_link import CODE_NOT_MRAM_LINKED
from tan.core.link_refusal import RAM_RUN_ONLY_METHOD, ram_run_only_project_refusal
from tan.core.shapes import is_file as _is_file
from tan.commands.sdk_cmd import NO_SDK_NEXT_STEPS
from tan.core.sdk_discovery import (
    resolve_sdk_root_ladder,
    sdk_resolution_issues,
    sdk_search_summary,
)
from tan.core.system_manifest import manifest_candidates
from tan.core.dp_id import (
    _CONNECT_FAILED_TARGET_RE,
    _connect_failed_outright,
    _dp_id_matches,
    _dp_id_reported,
    _dp_id_value,
)
from tan.core.ram_preflight import flow_d_wording
from tan.core.raw_write import option_as_value
from tan.core.flash_plan import (
    ATOC_REPLACEMENT_PREVIEW_NOTE,
    DPIDR_GUARD_COVERAGE,
    FAIL,
    FLASH_POLICY_RECOVERY_ONLY,
    FLOW_D_METHOD,
    LINUX_MTD_METHOD,
    PIPE,
    SKIP,
    FlashInputs,
    FlashPlan,
    FlashPlanError,
    FlashTarget,
    FlowDShape,
    ManifestError,
    YOCTO_WIC_METHODS,
    _DEV_ROOT,
    _JLINK_BINARIES,
    COMPARED,
    CONFIRM_REMEDY,
    RAW_CONFIRM_REMEDY,
    atoc_replacement_acknowledged,
    atoc_replacement_refusal,
    backend_for,
    confirm_gate_note,
    display_argv,
    dpidr_preflight_possible,
    dpidr_preflight_unarmed,
    fa_bool_checked,
    fa_str,
    fa_str_checked,
    flash_args_has_tbd,
    flow_d_preflight_script,
    helper_flash_gate,
    is_pending,
    is_rust_absolute,
    parse_atoc_start_address,
    parse_system_manifest,
    check_co_slice_args,
    left_out_flow_d,
    merge_flow_d_targets,
    plan_flash_targets,
    registry_keys_debug,
    resolve_artefact_path,
    select_flash_method,
    tool_gate,
    validate_flow_d_preflight_args,
    validate_flow_d_shape,
    validate_identifier,
    _JLINK_SERIAL_DESTINATION,
)
from tan.commands.flash_atoc_guard import (
    WEST_FLASH,
    absolutise_build_dir,
    clear_stale_verdict,
    entries_taking_the_flag,
    guarded_failure_message,
    guarded_success,
    plan_atoc_guard,
)
from tan.core.atoc_guard import (
    NOT_APPLICABLE,
    REPLACE_ATOC_FLAG,
    UNGUARDED,
    ReplaceAtocDecision,
)
from tan.core.atoc_guard_messages import (
    ambiguous_replace_message,
    runner_setup_note,
    split_runner_setup_noise,
)
from tan.core.global_flags import accept_global_flags
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS,
    CODE_NOT_FOUND,
    CODE_VERIFY_FAILED,
    SYSFS_USB_DEVICES,
    USB_PATH_ENV,
    ProbeEnumerationError,
    ProbeSelection,
    enumerate_jlinks,
    is_valid_usb_path,
    probe_set,
    resolve_probe_selection,
    snapshot_drift,
    verify_listing,
)
from tan.core.subprocess_env import spawn_env
from tan.core.setools import (
    SetoolsUntrustedSourceError,
    check_device_config_location,
    untrusted_install_message,
    find_app_gen_toc,
    missing_tool_message,
    resolve_setools_dir,
    sign_slot0,
    unresolved_message,
)
from tan.core.atoc_replacement import (
    replacement_detail,
    resident_regions,
    resident_entries,
    written_entries,
)
from tan.core.jlink_binary import (
    ENV_OVERRIDE as JLINK_ENV,
    explicit_jdk_refusal,
    resolve_jlink,
    skipped_note,
)
from tan.core.jlink_session import SENTENCES as JLINK_SENTENCES, Cause as JlinkCause
from tan.core.flow_d_messages import (
    CHECK_THE_CHIP, FLOW_D as FLOW_D_WORDING, RESET_NOT_SEEN, STOP_CHECK, STOP_INCOMPLETE,
    STOP_JLINK, boot_check_unfinished, new_session_differs, new_session_unreadable, no_reset_note,
    readback_unfinished, write_differs,
)
from tan.core.flow_d_uptime import (
    UptimeProbe,
    load_uptime_probe,
    load_elf,
    uptime_evidence,
    uptime_script_lines,
)
from tan.core.flow_d_report import (
    SectorOverlapError,
    find_overlaps,
    VERIFICATION_CACHE,
    VERIFICATION_NOTE,
    VERIFICATION_READBACK,
    VERIFICATION_READBACK_NOTE,
    DHCSR_S_HALT,
    DHCSR_S_LOCKUP,
    dhcsr_in,
    dhcsr_confirms_reset,
    pcsr_in_ranges,
    pcsr_samples,
    dhcsr_core_running,
    probe_trouble,
    dpidr_in,
    nohalt_probe_script,
    planned_write,
    readback_script,
    reset_failures,
    sha256_of,
    combined_script,
    drop_reset_tail,
    VERIFICATION_INSESSION,
    VERIFICATION_INSESSION_NORESET_NOTE,
    VERIFICATION_INSESSION_NOTE,
    target_unreachable,
    transcript_tail,
)
from tan.core.setools_scratch import cleanup_scratch, family_mismatch, resolve_device_config
from tan.core.tool_lookup import resolve_program_positions, resolve_tool
from tan.core.venv import prepend_path, tool_in_venv, venv_bin_dir, west_workspace_dir
from tan.envelope import Envelope, Issue, Project, SdkInfo, emit
from tan.exit_codes import ExitCode
from tan.output_format import FORMAT_HELP, OutputFormat, resolve_format
from tan.core.shapes import is_sdk_root

#: Host view for the yocto_wic in-use check; tests swap it for a fake.
YOCTO_WIC_HOST_FS = HostFs()

#: `data.schemaVersion` -- the STRING "1", not the integer. Rust serializes it
#: as `&'static str` and the extension compares it as one.
_DATA_SCHEMA_VERSION = "1"

#: Seconds any single spawned flash tool may run before it is killed. A flash
#: tool that hangs (a probe mid-handshake, `dd` on a device that stopped
#: answering, `west flash` waiting on a serial prompt that will never come) must
#: not hang `tan` forever: I-23's scar is a CI job that runs to the runner's own
#: timeout with no output at all. Generous -- a real MRAM/eMMC write is seconds
#: to minutes, and a wrongly-short timeout would abort a write MID-FLIGHT, which
#: on a bootloader partition is worse than waiting.
#:
#: tan-cli#519/#522 review, MINOR 1: NOT the whole wall-clock bound on a
#: live-console `_spawn` call. After the kill (or the child's own exit),
#: `_spawn` still joins its two `_Tee` drain threads -- see `_DRAIN_JOIN_S`'s
#: own comment -- so the real ceiling on a single flash entry is this value
#: PLUS up to `2 * _DRAIN_JOIN_S`, not this value alone.
_FLASH_TIMEOUT_S = 900.0

#: The read-only DPIDR preflight is a connect-and-quit; it must not inherit the
#: write timeout.
_PREFLIGHT_TIMEOUT_S = 60.0

#: First line of every J-Link Commander script tan writes (tan-cli#1312).
_DISABLE_FW_UPDATE = "exec DisableAutoUpdateFW\n"


#: Seconds to wait for the pipeline's stderr reader after both children are gone
#: (`_Drain`). Bounded, not indefinite: the reader is what carries the
#: decompressor's diagnosis into the outcome (tan-cli#401), but a `tan` that
#: hangs on a thread rather than reporting a flash result would be the worse
#: trade -- both children have already exited by every path that joins it.
#:
#: `_Tee` (tan-cli#519/#522) reuses this SAME constant for the identical
#: reason, but `_spawn` joins TWO of them -- `out_tee.text()` and
#: `err_tee.text()`, one per stream -- so the real overrun past a `_spawn`
#: caller's own `timeout` is bounded by UP TO `2 * _DRAIN_JOIN_S`, not one
#: `_DRAIN_JOIN_S`: worst case both tees straggle behind a lingering
#: grandchild in sequence. Measured: `timeout=3` -> 4.00s; `timeout=2` ->
#: 6.01s. Still bounded and still the better trade than an unbounded join,
#: but a reader of `_FLASH_TIMEOUT_S` alone would not learn a `tan flash`
#: timeout is really `timeout + up to 2 * _DRAIN_JOIN_S` from this constant
#: on its own -- see `_Tee.join`'s own docstring for where that bound is
#: actually spent.
_DRAIN_JOIN_S = 2.0

#: tan-cli#732: the ONE `flash_method` spelling this module still recognises
#: by name after removing the backend it used to dispatch to (`plan_swd_probe`,
#: `tan.core.flash_plan.SWD_PROBE_METHOD` -- also deleted). Not re-registered
#: in `_REGISTRY`: kept here only so `_flash_entry`'s unknown-backend refusal
#: can name the removal and the replacement path explicitly for a manifest
#: still carrying it, rather than folding it into the generic "no registered
#: backend" message every OTHER unrecognised method gets.
_REMOVED_SWD_PROBE_METHOD = "swd_probe"

#: Reserved `flash_method`: a slice with no known flash recipe (tan-cli#1370).
NO_FLASH_METHOD = "none"


@dataclass
class _Entry:
    """One entry's result in the envelope `data.entries[]`."""

    kind: str
    id: str
    method: str | None
    status: str
    rc: int
    message: str
    #: tan-cli#520 REVIEW (design point): set on a CONFIRMED, real write whose
    #: `flash_args.expect_dpidr` was absent -- i.e. the wrong-board preflight
    #: genuinely did not run for this write, not merely that it ran and
    #: passed. `_run` reads this to append its own
    #: `flash.dpidr-preflight-unarmed` warning `Issue` alongside this entry's
    #: `ok` one. NOT part of the envelope contract -- `as_dict()` never emits
    #: it, only `_run`'s own `issues` list reads it.
    #:
    #: tan-cli#609: which methods can set it is `DPIDR_GUARD_COVERAGE`'s
    #: answer -- Flow D today, generalised off a single hardcoded method by
    #: #609 (originally `swd_probe`'s J-Link arm alone, #520) -- the AEN
    #: dispatches Flow D, so this stayed False for every real MRAM write and
    #: the envelope carried no signal at all before #609.
    preflight_unarmed: bool = False
    #: tan-cli#611: set when a `flash_policy: recovery_only` helper was let
    #: through by `--helper <id> --recover`. The write itself is legitimate --
    #: it is the bricked-device path the policy exists to keep reachable -- but
    #: it is also the one write a customer performs on a device that is already
    #: broken, so `_run` appends a `flash.recovery-flash-armed` warning `Issue`
    #: (and the matching text line) saying what was armed. NOT part of the
    #: envelope contract -- `as_dict()` never emits it, like the two above.
    recovery_armed: bool = False
    #: tan-cli#1252: set on the one refusal that must NOT report the generic
    #: `flash.entry-failed` -- a confirmed Flow D write whose whole-ATOC
    #: replacement was never acknowledged. `_run` reads it to pick
    #: `flash.atoc-replacement-unacknowledged` instead, so a `--format json`
    #: consumer can tell "this manifest/flag combination was refused, and one
    #: flag answers it" from any other failed entry -- every flash refusal
    #: shares rc 1 / `status: failed`, so the CODE is the only channel that
    #: distinguishes them. NOT part of the envelope contract -- `as_dict()`
    #: never emits it, like the two above.
    atoc_unacknowledged: bool = False
    #: tan-cli#1267: set when `west flash` failed and the `alif_flash`
    #: runner's own verdict says its pre-burn ATOC guard refused the write, so
    #: `_run` reports `flash.atoc-guard-refused` rather than
    #: `flash.entry-failed`. NOT part of the envelope contract, like the above.
    atoc_guard_refused: bool = False
    #: tan-cli#1426: west's runner-loading warnings taken out of a refusal's
    #: message; `_run` reports them as `flash.runner-setup-warnings`. NOT part
    #: of the envelope contract, like the above.
    runner_setup_noise: tuple[str, ...] = ()
    #: tan-cli#1267: a `--replace-atoc` / unguarded-runner disclosure and its
    #: `tan.core.atoc_guard` kind, which `_run` maps to an issue code.
    atoc_warning: str | None = None
    atoc_warning_kind: str | None = None
    #: tan-cli#1267: the ATOC sections a successful guarded write put there
    #: (the verdict's `allowed`), so `_run` can tell a LATER entry's refusal
    #: that the entry it would delist was written earlier in the same run.
    atoc_sections_written: tuple[str, ...] = ()
    #: tan-cli#1312: the J-Link selection this entry ran (or would run) under,
    #: echoed in the envelope as `probe` -- present only when a probe selector
    #: was given or at least one J-Link was visible, so a run with neither
    #: keeps the pre-#1312 entry shape byte for byte.
    probe: dict[str, Any] | None = None
    #: tan-cli#1312: the `flash.probe-*` suffix (`ambiguous` / `not-found` /
    #: `selector-conflict`) when this entry refused on probe selection. Read by
    #: `_run`, never emitted by `as_dict()`.
    probe_refusal: str | None = None
    #: tan-cli#1320: the `flash_method` the manifest DECLARES, set only when it
    #: differs from the resolved `method` this entry ran under (Flow D upgrade
    #: of a `zephyr_west_flash` slice). Emitted as `methodDeclared`.
    method_declared: str | None = None
    #: tan-cli#1322: the full REGISTERED issue code a refusal carries when it must
    #: not report the generic `flash.entry-failed` (`flash.device-config-missing`).
    #: Read by `_run`, never emitted by `as_dict()`.
    issue_code: str | None = None
    #: tan-cli#1321: the write itself landed and `verifybin` passed, but J-Link's
    #: own transcript says the PIN reset did not. `_run` appends a
    #: `flash.jlink-reset-unconfirmed` warning. Never emitted by `as_dict()`.
    reset_unconfirmed: bool = False
    #: tan-cli#1343 review: a preview that did not run `app-gen-toc` because the
    #: SETOOLS install came only from the manifest. `_run` appends an `info`
    #: `flash.preview-sign-skipped`. Never emitted by `as_dict()`.
    preview_sign_skipped: bool = False
    #: tan-cli#1313: `--ram-console` was asked for but the ELF has no `ram_console_buf`
    #: (a UART-console build). `_run` appends a `flash.ram-console-symbol-missing`
    #: warning. Never emitted by `as_dict()`.
    ram_console_missing: bool = False
    #: tan-cli#1436: the warning text when the `--watch` transcript lacked some samples.
    #: `_run` appends `flash.ram-watch-incomplete`. Never emitted by `as_dict()`.
    ram_watch_incomplete: str | None = None
    #: tan-cli#1693: the `probe.*` notes about J-Link of a `--ram` run, for `ram_warnings`.
    jlink_notes: tuple[Issue, ...] = ()
    #: tan-cli#1372: a `--ram` run that loaded (or, under --dry-run, would load) the image.
    #: `_run` appends an `info` `flash.ram-debugger-detach-clears-trcena`. Never emitted
    #: by `as_dict()`.
    trcena_note: bool = False
    #: tan-cli#1372: the experimental hold session ran (`TAN_FLASH_RAM_HOLD=1`); the TRCENA
    #: info issue then says the clear happens at session close, after the wait.
    trcena_hold: bool = False
    #: tan-cli#1343 review: the device configuration names another Alif family than
    #: this slice's J-Link part profile (the warning text). `_run` appends a
    #: `flash.device-config-mismatch` warning.
    device_config_warning: str | None = None
    #: The device config in question is SETOOLS' own stock file, whose metadata is
    #: known stale for the E8: `_run` then reports `info`, not a warning.
    device_config_is_stock: bool = False
    #: Additive envelope blocks (`setools`, ...) -- ONE dict shared with the
    #: run, because some of it (`setools.scratchRemoved`) is only known after
    #: the entry has been built, when its scratch tree is torn down.
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "id": self.id}
        # ABSENT, not null, when the entry never resolved a method -- Rust's
        # `skip_serializing_if = "Option::is_none"`. Verified against the oracle
        # on the `update_channel` helper, whose entry carries no `method` key.
        if self.method is not None:
            out["method"] = self.method
        out["status"] = self.status
        out["rc"] = self.rc
        out["message"] = self.message
        if self.method_declared is not None:
            out["methodDeclared"] = self.method_declared
        if self.probe is not None:
            out["probe"] = self.probe
        out.update(self.extra)
        return out


@dataclass
class _Outcome:
    """What a spawn produced: success, plus -- in capture mode only -- the output
    the SINGLE spawn collected, so the failure message reuses it instead of
    re-running the hardware-programming tool (which would re-flash the device on
    a first-attempt failure)."""

    success: bool
    stdout: str = ""
    stderr: str = ""
    returncode: int = -1
    captured: bool = False
    #: tan-cli#1712: `started` is false when the program certainly never ran; `timed_out` when
    #: tan stopped waiting (a program behind a wrapper may still run).
    started: bool = True
    timed_out: bool = False


def _abs_join(*parts: str) -> str:
    """`Path::join` on a native string, WITHOUT normalisation.

    `os.path.join`, never `pathlib`: Rust's `cwd.join(".")` keeps the `.`
    component and the envelope's `data.buildRoot` ships it (verified against the
    shipped binary: `...\\app\\.\\build` for the default `app_path` of `.`).
    `Path.cwd() / "."` silently drops it, so the two implementations would
    disagree on the default invocation -- the most common one there is."""
    return os.path.join(*parts)


def workspace_root(project: str | None = None) -> str:
    """`util.rs::cli_workspace_root` -- the CWD, joined with the GLOBAL
    `--project` flag.

    **Not `app_path`.** Rust anchors both `project.*` and SDK discovery on
    `cli_workspace_root(g)`, which is the cwd joined with the GLOBAL `--project`
    flag; `app_path` is the flash-local positional and feeds ONLY `build_root`.
    They coincide on the default `tan flash .` and diverge the moment anyone runs
    `tan flash app`: the oracle then reports `project.root` = cwd and looks for
    the SDK beside the CWD, while an app_path-anchored port reports `cwd/app` and
    hunts for the SDK a level too deep -- verified on both, and invisible to any
    test that only ever passes `.`.

    `project` is joined via `os.path.join`, mirroring `build_cmd.build`'s
    `Path(os.path.join(str(cwd), project))` -- an absolute `--project` value
    replaces the cwd outright, same as `os.path.join`'s own rule.

    **Cannot raise.** `os.getcwd()` throws `FileNotFoundError` when the working
    directory has been deleted underneath the process -- entirely reachable, since
    a flash normally follows a build and a cleanup script can remove the tree in
    between. This function is called from OUTSIDE the exception guard (the guard's
    own recovery path reports `project`), so a throw here would be the port's
    recurring double fault: the guard cannot report an envelope because building
    the envelope is what failed. `"."` is the honest fallback -- a relative root
    in the envelope is a visibly odd value, which is strictly better than an empty
    stdout.
    """
    try:
        cwd = os.getcwd()
    except OSError:
        return "."
    return os.path.join(cwd, project) if project else cwd


def _resolve_project(root: str, board_yaml: str | None) -> Project:
    """`(project.root, project.boardYaml)`, both posix.

    `board.yaml`'s existence is NOT checked by the join below, matching
    `project.rs::resolve_board_yaml_path` -- it names where one WOULD live. The
    `Project.resolved` call at the end is the seam that checks (tan-cli#236):
    `project.boardYaml` is `null`, not this joined path, from a scratch
    directory holding no `board.yaml` at all.

    Every step is wrapped: `os.path.abspath` calls `getcwd()` for a relative
    input and therefore inherits `workspace_root`'s deleted-cwd failure mode, and
    this runs OUTSIDE the exception guard. See `workspace_root` for why a throw
    here is unrecoverable rather than merely wrong.
    """
    try:
        resolved_root = os.path.abspath(root)
        configured = board_yaml or "board.yaml"
        resolved = (
            configured if os.path.isabs(configured) else os.path.join(resolved_root, configured)
        )
    except (OSError, ValueError):
        return Project(root=None, board_yaml=None)
    return Project.resolved(
        resolved_root.replace("\\", "/"), resolved.replace("\\", "/")
    )


@dataclass(frozen=True)
class _SdkResolution:
    """The local shape both `_resolve_sdk` and [`resolve_sdk_root_ladder_safe`]
    return -- a named result, not a growing tuple (the same reasoning
    `tan.core.sdk_discovery.SdkRootResolution` documents): a fact one caller needs
    (`foreign_global_default_for`, tan-cli#464) must not force every field
    before it to be re-counted by position.

    `tier` is always a real tier string, never Python `None` -- `"none"` is
    the oracle's own spelling for "nothing resolved" (`project_pin_issue`
    interpolates it into its message; a bare `None` would have read
    "falling through to the None tier instead")."""

    path: str | None
    tier: str
    broken_project_pin: str | None = None
    foreign_global_default_for: str | None = None


def _resolve_sdk(sdk_root: str | None, workspace_root: str) -> _SdkResolution:
    """`util.rs::resolve_sdk_root`:
    `--sdk-root` (terminal) > the project's own `.alp/sdk-path` pin > the
    machine-global default (`~/.alp/sdk-default`) > the wide positional walk --
    the oracle's closed five-value `SdkSourceTier` (`SdkRootFlag`, `ProjectPin`,
    `GlobalDefault`, `Discovery`, `None`); no `ALP_SDK_ROOT` tier (tried and
    reverted -- the oracle only ever WRITES that variable into a build
    slice's env, never reads it back for discovery; the project-pin tier
    already makes `tan init && tan build` compose without it).

    `--sdk-root` is TERMINAL and returned AS GIVEN when it holds the loader
    marker, else the whole command fails (I-31): a bad path must fail loudly
    rather than silently fall through to a lower tier and build/flash against a
    different SDK. The pin/global-default/positional-walk tiers are
    best-effort -- previously skipped here entirely (this port had no writer
    for the pointer files when this comment was written; `tan init` writes
    `.alp/sdk-path`, so skipping them silently ignored it).

    `.broken_project_pin` (tan-cli#263 review): `None` on the `--sdk-root`
    branch (nothing to fall through from), else whatever
    [`resolve_sdk_root_ladder_safe`] carried through. Same for
    `.foreign_global_default_for` (tan-cli#464)."""
    if sdk_root is not None:
        return _SdkResolution(sdk_root if _is_sdk_root(sdk_root) else None, "sdkRootFlag")
    return resolve_sdk_root_ladder_safe(workspace_root)


#: tan-cli#408: one implementation, in `tan.core.shapes`, imported under the
#: private name this module's call site already uses. The guard against
#: `OSError`/`ValueError` that lived here moved with it, deliberately -- see
#: `is_sdk_root`'s own docstring for why a pre-flight probe must not raise.
_is_sdk_root = is_sdk_root


def resolve_sdk_root_ladder_safe(workspace_root: str) -> _SdkResolution:
    """`tan.core.sdk_discovery.resolve_sdk_root_ladder(None, ...)`, made incapable of
    raising -- an unreadable `.alp/sdk-path` pin, an unreadable global-default
    pointer (`~/.alp/sdk-default`), or an unreadable ancestor on the
    positional walk must not become a traceback in a command whose whole job
    is to report an envelope."""
    try:
        resolution = resolve_sdk_root_ladder(None, Path(workspace_root))
    except (OSError, ValueError):
        return _SdkResolution(None, "none")
    found = resolution.path
    if found is None:
        # `resolution.tier` is already "none" here -- carried through, not
        # dropped, so a broken pin with no working fallback still names a
        # real tier in `project_pin_issue`'s message.
        return _SdkResolution(None, resolution.tier, resolution.broken_project_pin)
    return _SdkResolution(
        str(found),
        resolution.tier,
        resolution.broken_project_pin,
        resolution.foreign_global_default_for,
    )


def _tool_available(tool: str, venv_bin: Path | None = None) -> bool:
    """A tool counts as available when it is on PATH **or** provided by the
    west-capable workspace venv (`venv_bin`, when one resolved), mirroring
    Rust's `tool_available` (tan-cli#289/#59): `west` is the case that
    matters -- `tan bootstrap` installs it INSIDE the venv, and a
    GUI-launched editor's PATH never has it. `tool_lookup.resolve_tool` walks
    `$PATH` by hand rather than using `shutil.which`, which on Windows probes
    the CURRENT DIRECTORY first -- a project checked out with its own
    `openocd.exe` at its root would otherwise be reported as this host's
    tooling and then SPAWNED against attached silicon.

    **This is the GO/NO-GO gate only, and it answers a bool** -- which is
    exactly why tan-cli#567 was possible: the resolved path this walk produces
    was computed and thrown away, and `_execute` then handed the platform the
    bare identity the gate had just protected. The gate stays a bool (its
    consumer, `flash_plan.tool_gate`, asks a yes/no question about a whole
    `requires` list); the SPAWN now does its own resolution through the SAME
    `tool_lookup` module, so the two can no longer disagree about what runs.
    See [`_execute`], which does that resolution.

    tan-cli#532: the walk itself is no longer `doctor_cmd.on_path`'s private
    copy but the shared one -- three of the five hand-rolled implementations
    that issue enumerates now share a single definition."""
    try:
        if resolve_tool(tool, os.environ).resolved is not None:
            return True
    except (OSError, ValueError):
        pass
    return venv_bin is not None and tool_in_venv(venv_bin, tool) is not None


# ── spawning ────────────────────────────────────────────────────────────────


def _open_console_pty(sink):
    """A pty for the live-console tee, as `(master_reader, slave_fd)` -- or
    `None` to keep the plain `subprocess.PIPE` pair (tan-cli#541).

    **Why a pty at all.** `_Tee` gave the child `subprocess.PIPE` for both
    streams so the transcript could be read (tan-cli#522 needs it in DEFAULT
    text mode). A pipe is not a terminal, so the CHILD's own
    `stdout.isatty()`/`stderr.isatty()` flipped `True` -> `False`. Measured on
    a real pty, same invocation: `origin/dev  child sees stdout_isatty=True
    stderr_isatty=True`; with the pipe tee, `stdout_isatty=False
    stderr_isatty=False`. `pyocd flash`, `west flash` and `openocd` all gate
    their `\\r`-redrawn progress bar and their colour on `isatty()`, so a
    bench operator watching a multi-minute Alif MRAM write lost
    the live progress indicator the previous release showed -- and a write
    that shows no progress reads as hung, which is the operator-perception
    problem tan-cli#388/#522 are about, arriving from a third direction. A
    pty is a terminal AND readable, so it buys the transcript back without
    costing the child its tty.

    `None` -- i.e. keep today's pipes -- in three cases, each deliberate:

    * `sink` is not a terminal. tan piped to a file, or under CI, is the case
      where the pipe path is already RIGHT: the operator has no terminal to
      redraw on, the tool's non-interactive rendering is what should land in
      the log, and handing the child a pty there would inject escape codes
      and `\\r` runs into a file nobody watches. tan-cli#541's own acceptance
      asks for this explicitly ("behaviour when tan is not attached to a
      terminal is unchanged from today").
    * Windows, where `pty`/`termios`/`fcntl` do not exist -- see the guarded
      import at the top of this module for why there is no equivalent to
      reach for, and note that this is a STATED platform difference: a
      Windows operator keeps the pipe behaviour, progress bar included in
      whatever form the tool picks for a pipe.
    * `pty.openpty()` itself failing (a container with no `/dev/ptmx`, the
      host out of pty slaves). A flash must still run there; falling back to
      the pipes costs the progress bar, not the write.

    The caller owns both fds: it must `os.close(slave_fd)` once the child has
    inherited it (otherwise the parent's own copy holds the write end open and
    the reader never sees EOF), and the reader is closed by [`_Tee`] reaching
    EOF plus process teardown, exactly as for a pipe."""
    if pty is None:
        return None
    try:
        if not sink.isatty():
            return None
    except (OSError, ValueError, AttributeError):
        return None
    try:
        master_fd, slave_fd = pty.openpty()
    except OSError:
        return None
    _shape_console_pty(master_fd, slave_fd, sink)
    return os.fdopen(master_fd, "rb"), slave_fd


def _shape_console_pty(master_fd: int, slave_fd: int, sink) -> None:
    """Make the new pty behave like the terminal it is standing in for: no
    `\\n` -> `\\r\\n` translation on the way out, no echo, and tan's OWN
    window size (tan-cli#541).

    `ONLCR` off because this pty's output is not going to a terminal directly
    -- it is read by [`_Tee`] and written through `sys.stderr` to the REAL
    terminal, whose own line discipline supplies the carriage return. Left on,
    every `\\n` the child wrote would reach the captured transcript as
    `\\r\\n`, and `str.splitlines()` (`_capture_tail`, and every consumer of
    `outcome.stdout`) would then be reading a transcript that differs from the
    pipe path's for no reason a caller can see.

    `TIOCSWINSZ` because a tool that renders a progress bar asks the terminal
    how wide it is; a fresh pty answers 0x0, and a bar sized to zero columns
    is worse than no bar. Copied from `sink`'s own size so the child draws to
    the width the operator is actually looking at.

    Every step is best-effort: none of them is worth failing a flash over, and
    a pty that could not be shaped still delivers the `isatty()` this function
    exists for."""
    try:
        attrs = termios.tcgetattr(slave_fd)
        attrs[1] &= ~termios.ONLCR  # oflag
        attrs[3] &= ~termios.ECHO  # lflag
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
    except (OSError, ValueError, termios.error):
        pass
    try:
        size = os.get_terminal_size(sink.fileno())
        fcntl.ioctl(
            master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", size.lines, size.columns, 0, 0)
        )
    except (OSError, ValueError, AttributeError):
        pass


def _close_console_pty(reader, slave_fd: int | None) -> None:
    """Drop both ends of a pty the spawn never got to use (the `Popen` raised).
    Best-effort on both, so a failure closing one still closes the other."""
    if reader is not None:
        try:
            reader.close()
        except (OSError, ValueError):
            pass
    if slave_fd is not None:
        try:
            os.close(slave_fd)
        except OSError:
            pass


def _tee_text(tee) -> str:
    """A tee's transcript, or `""` for the stream a pty run does not have.

    A pty is ONE device: the child's stdout and stderr are the same fd, so the
    live-console branch builds a single [`_Tee`] there and leaves the stderr
    one `None` (tan-cli#541). Everything the child said lands in
    `_Outcome.stdout`; `.stderr` stays empty. Both downstream consumers
    already read it that way -- `_capture_tail` falls back to `stdout` when
    `stderr` is blank, and `_flow_d_reset_qualified_message` concatenates the
    two before searching -- which is why the merge needs no consumer change,
    only this note saying which field a pty run fills."""
    return tee.text() if tee is not None else ""


def _spawn(
    argv,
    capture: bool,
    timeout: float,
    venv_bin: Path | None = None,
    workspace: str | None = None,
    executable: str | None = None,
    extra_env: dict[str, str] | None = None,
    no_stdin: bool = False,
) -> _Outcome:
    """One process. Captured in JSON mode (the output is kept for the failure
    message and never re-spawned), TEED to stderr in text mode -- streamed live
    to the console AND collected, so a transcript-dependent qualification
    (`_flow_d_reset_qualified_message`, tan-cli#522) has the same evidence to
    read regardless of `--format`.

    In text mode the child's stdout is redirected to **stderr**, not inherited:
    stdout is the envelope channel for this process even when this run is not
    using it, and a flash tool that prints to stdout would otherwise put
    non-envelope bytes there. Rust can inherit safely because its text path
    never writes an envelope at all; here the same process object owns both.

    tan-cli#522 review, MAJOR 1: `outcome.stdout`/`.stderr` used to be empty
    in EVERY text-mode branch of this function -- the wrapped-console branch
    (`sink is None`) captured the full transcript via `capture_output=True`
    and then only ever `print()`-replayed it, throwing the strings away
    before they reached the `_Outcome`; the live-console branch (`sink` real)
    handed the child's stdout fd straight to `subprocess.run(stdout=sink)`,
    an OS-level redirect this process never saw a byte of. Both are fixed
    below: the wrapped-console branch now threads its already-captured
    `proc.stdout`/`.stderr` through; the live-console branch replaces the OS-
    level redirect with [`_Tee`] on a `Popen`, which forwards each chunk to
    the console as it arrives (the same "streams live" guarantee this
    function always promised) while also accumulating it. (tan-cli#519/#522
    review round 3: the FIRST version of `_Tee`, shipped in the round this
    docstring was written, did not actually keep that promise -- it read the
    child's TEXT-mode stream in fixed 4096-*character* chunks, which blocks
    until that many characters have been decoded or EOF, so a slowly
    dribbling child produced no console output for over a second at a time,
    measured. `_Tee` now reads the raw binary pipe with `read1`, which
    returns as soon as the OS has ANY bytes ready, and decodes them itself
    -- see [`_Tee`]'s own docstring.)

    tan-cli#541: on POSIX, when `sink` is a REAL terminal, that live-console
    branch now tees through a **pty** rather than a pipe. The pipe tee cost
    the child its own `isatty()`, and `pyocd`/`west`/`openocd` all gate their
    `\\r`-redrawn progress bar on exactly that -- so a bench operator watching
    a multi-minute write lost the progress indicator the previous release
    showed. Three consequences a caller should know: the child's stdout and
    stderr are the SAME device there, so the whole transcript lands in
    `_Outcome.stdout` and `.stderr` stays `""` (see [`_tee_text`] -- both
    downstream consumers already read it that way); the transcript now
    contains whatever `\\r` and ANSI the tool chose to draw for a terminal
    (harmless -- `--format json` never reaches this branch, since
    `capture=json_mode`); and on Windows, on a non-terminal `sink` (tan
    piped to a file, or CI), or on a host that cannot allocate a pty, the
    pipes are kept UNCHANGED. See [`_open_console_pty`] for each case.

    `venv_bin` (tan-cli#289/#59), when given, is prepended onto the child's
    PATH; [`_child_env`] (tan-cli#992) otherwise hands the child a restored
    copy of this process's own environment rather than `None`, so `TERM`
    (and `COLUMNS`/`LINES`, when the operator exports them) still reaches a
    child now spawned onto a pty exactly as inheritance would have -- tan
    never synthesises a `TERM`, so a child sees the operator's own or none
    at all, the same value it saw under fd inheritance before the tee
    existed.
    `workspace` (tan-cli#289/#61), when given, becomes the child's cwd, so
    `west flash` can see alp-sdk's out-of-tree runners.
    """
    env = {**_child_env(venv_bin), **(extra_env or {})}
    try:
        if capture:
            proc = subprocess.run(
                list(argv),
                executable=executable,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                cwd=workspace,
                # tan-cli#1312: a read-only probe listing must never wait on,
                # or be steered by, tan's own stdin.
                stdin=subprocess.DEVNULL if no_stdin else None,
            )
            return _Outcome(
                success=proc.returncode == 0,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                returncode=proc.returncode,
                captured=True,
            )
        sink = _stderr_sink()
        if sink is None:
            # stderr has no OS-level handle to hand a child (a pytest/embedded
            # capture object). Capture and REPLAY instead of failing the spawn:
            # a flash must still run when the console is wrapped, it just cannot
            # stream live.
            proc = subprocess.run(
                list(argv),
                executable=executable,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=env,
                cwd=workspace,
            )
            if proc.stdout:
                print(proc.stdout, end="", file=sys.stderr)
            if proc.stderr:
                print(proc.stderr, end="", file=sys.stderr)
            return _Outcome(
                success=proc.returncode == 0,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                returncode=proc.returncode,
            )
        # tan-cli#541: a PTY when `sink` is a real terminal, so the child
        # keeps its own `isatty()` (and therefore its progress bar and its
        # colour) while this process still reads the transcript tan-cli#522
        # needs. `None` -- Windows, a non-terminal `sink` (piped/CI), or a
        # host that could not allocate one -- keeps the pipes below exactly
        # as they are today. See `_open_console_pty` for each case.
        console_pty = _open_console_pty(sink)
        reader, slave_fd = console_pty if console_pty is not None else (None, None)
        try:
            # BINARY, not `text=True` (tan-cli#519/#522 review round 3,
            # MAJOR 1): `_Tee` reads and decodes the raw pipe itself, in
            # chunks bounded by BYTES ready, not characters decoded -- see
            # its docstring for why a `text=True` stream defeated the whole
            # "live" point of this branch. Unchanged by the pty: `slave_fd`
            # is a raw fd, which is binary by construction.
            #
            # stdin is NOT redirected either way. The child inherits tan's
            # own, exactly as before this branch existed -- a pty for stdin
            # would be a second behaviour change (a tool prompting on it
            # would read EOF from a pty nobody writes to) and tan-cli#541
            # asks only about the OUTPUT streams.
            proc = subprocess.Popen(  # noqa: S603 -- argv comes from the pure planner
                list(argv),
                executable=executable,
                stdout=slave_fd if slave_fd is not None else subprocess.PIPE,
                stderr=slave_fd if slave_fd is not None else subprocess.PIPE,
                env=env,
                cwd=workspace,
            )
        except OSError as err:
            _close_console_pty(reader, slave_fd)
            return _Outcome(
                success=False, stderr=f"could not spawn: {err}", captured=capture, started=False)
        if slave_fd is not None:
            # The child has its own dup now. This copy MUST go, or the pty's
            # write end never closes, the reader never sees EOF, and the tee
            # spends its full `_DRAIN_JOIN_S` on every single spawn.
            os.close(slave_fd)
        out_tee = _Tee(reader if reader is not None else proc.stdout, sink)
        # One device, one tee (see `_tee_text`): a pty conflates the child's
        # two streams, so there is no second stream to read here.
        err_tee = None if reader is not None else _Tee(proc.stderr, sink)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            # `Popen.wait`'s own `TimeoutExpired` carries no output (unlike
            # `subprocess.run(capture_output=True)`'s) -- built by hand here so
            # the shared handler below sees the same shape either way.
            raise subprocess.TimeoutExpired(
                list(argv), timeout, output=_tee_text(out_tee), stderr=_tee_text(err_tee)
            ) from None
        return _Outcome(
            success=proc.returncode == 0,
            stdout=_tee_text(out_tee),
            stderr=_tee_text(err_tee),
            returncode=proc.returncode,
        )
    except subprocess.TimeoutExpired as exc:
        return _Outcome(
            success=False,
            stderr=_timeout_stderr(exc, timeout),
            captured=capture,
            timed_out=True,
        )
    except OSError as err:
        # The tool vanished between the gate and the spawn, is a DIRECTORY, or
        # is not executable. All three are ordinary host states, not tan bugs,
        # so they become a failed entry rather than reaching the outer guard.
        # Any other error may also come from a program that already runs.
        return _Outcome(
            success=False, stderr=f"could not spawn: {err}", captured=capture,
            started=err.errno not in (errno.ENOENT, errno.EACCES, errno.ENOTDIR, errno.ENOEXEC))


def _timeout_stderr(exc: subprocess.TimeoutExpired, timeout: float) -> str:
    """The timeout report, with whatever the child managed to print BEFORE the
    kill folded in ahead of the sentence that names the failure.

    `subprocess.TimeoutExpired` carries `.stdout`/`.stderr` from a
    `capture_output=True` spawn -- both the JSON-mode branch and the
    wrapped-console text-mode branch of `_spawn` use one -- and this used to
    be discarded outright, keeping only the generic sentence (tan-cli#487,
    defect 4's wrapped-console half): the two `print()` replay lines in that
    branch exist to show the operator what the tool said before a kill, and a
    `TimeoutExpired` raises PAST them, straight to this handler, so on a
    wrapped console (a pytest/embedded capture object with no OS-level
    stderr handle) a multi-GB `.wic` write killed mid-transfer used to report
    only `flash command failed` with no hint a truncated image is now on the
    card. The third spawn variant (live console, [`_Tee`]-backed) used to have
    no output here either -- `Popen.wait`'s own `TimeoutExpired` carries none
    -- but `_spawn` now builds one BY HAND from what the tees had already
    collected before the kill (tan-cli#522 review, MAJOR 1), so this handler
    sees the same shape on all three spawn variants and needs no branch of
    its own to tell them apart.

    `_text`, not a bare `isinstance(chunk, str)` check: measured,
    `subprocess.TimeoutExpired.stdout`/`.stderr` are `bytes` even when the
    spawn itself passed `text=True` -- the decode `subprocess.run` normally
    applies never runs on the exception's own partial-output attributes
    (a `Popen.communicate()`-timeout quirk, not a tan bug), so a naive `str`
    check silently dropped every real capture here.

    The sentence goes LAST, same reasoning as `_spawn_pipeline`'s sibling
    `_timed_out_stderr`: `_capture_tail` keeps the final four non-empty
    lines, and the sentence is the one that names this failure mode.
    """
    lines: list[str] = []
    for chunk in (exc.stdout, exc.stderr):
        lines.extend(line for line in _text(chunk).splitlines() if line.strip())
    lines.append(f"timed out after {timeout:.0f}s and was killed")
    return "\n".join(lines)


def _stderr_sink():
    """`sys.stderr` when it has a real OS handle a child can inherit, else `None`.

    **A DELIBERATE divergence from the oracle.** Rust's text path calls
    `cmd.status()`, which INHERITS stdio, so a flash tool's stdout lands on
    tan's stdout. Here a child's stdout is routed to STDERR instead. Both are
    safe today -- Rust's text mode writes nothing to stdout either
    (`main.rs::emit` uses `eprintln!`) -- but in this process stdout is the
    envelope channel and the redirect makes that unconditional rather than true
    only as long as nobody adds a stdout write to the text path. Visible only to a
    caller doing `tan flash > log` in TEXT mode; `--format json` captures on both
    sides and is byte-identical (43 diffed cases).

    NOT the only divergence this file carried from the Rust oracle: before
    the oracle was retired (`crates/` deleted in 2883cdf), `plan_flash_targets`
    (`tan.core.flash_plan.TargetPlan.refused_skipped`) already treated a
    `status: skipped` slice/helper, or one declared `os: "off"` in
    `board.yaml` (tan-cli#699), as a warning that alone never fails the run,
    where the Rust `plan_flash_targets` had no such bucket and refused (and
    failed) either shape exactly like any other non-`ok` status. See
    `TargetPlan.refused_skipped` for the
    reasoning; there is no longer a second implementation to diff against.
    """
    try:
        sys.stderr.fileno()
    except (OSError, ValueError, AttributeError):
        return None
    return sys.stderr


@dataclass(frozen=True)
class _Half:
    """One process of a two-process pipeline, once it is over: the program a
    reader knows it by, the code it exited with (`None` when it was killed before
    it reported one), and everything it said on stderr."""

    program: str
    returncode: int | None
    stderr: str


def _program_label(argv) -> str:
    """The half's program as the reader knows it -- `gunzip`, not the absolute
    path `_programs_resolved_in_venv` may have rewritten `argv[0]` into
    (tan-cli#401/#289). A bare basename because this label goes into a failure
    message that already has four lines to spend."""
    argv = list(argv)
    return os.path.basename(argv[0]) if argv else "?"


def _half_lines(half: _Half, *, captured: bool) -> list[str]:
    """One attributed section: an `<program> exited rc=<n>:` header over the
    half's own non-empty stderr lines.

    A half that both SUCCEEDED and said nothing contributes no section at all --
    a header alone for a clean `dd` is noise in a four-line window. A half that
    FAILED always gets its header even when it printed nothing, because "it
    exited 9 and said nothing" is then the entire diagnosis available, and
    dropping it would leave the message reading as if only the other half spoke
    (tan-cli#401) -- PROVIDED `captured` is true, i.e. this half's stderr was
    actually piped and read (`_spawn_pipeline` only does that when
    `capture=True`). tan-cli#487 review finding 5: in an UNCAPTURED
    (text-mode) pipeline NEITHER half's stderr is ever piped -- both
    processes inherit stdio instead -- so "it exited 9 and said nothing" is
    not a diagnosis there, it is an artifact of never having listened, and a
    body-less header for it produced a dangling `"<program> exited rc=1:"`
    with nothing following. (tan-cli#519/#522 review, MAJOR 1: this pipeline
    case is the ONE ordinary text-mode failure shape that still, genuinely,
    leaves `outcome.stderr` empty -- `_spawn`'s single-tool branches no
    longer do, now that they [`_Tee`]/capture-and-replay the child's
    transcript in every mode; see `_execute_message`'s own docstring, which
    used to make that claim unconditionally.)"""
    body = [line for line in half.stderr.splitlines() if line.strip()]
    if not body and (half.returncode == 0 or not captured):
        return []
    rc = "unknown" if half.returncode is None else half.returncode
    return [f"{half.program} exited rc={rc}:", *body]


def _pipeline_stderr(left: _Half, right: _Half, *, captured: bool) -> str:
    """Both halves' stderr, attributed, with the failing halves LAST.

    Ordering is the whole point (tan-cli#401). `_capture_tail` keeps only the
    last four non-empty lines of this text, and `dd status=progress` fills three
    of them on every single run whether it wrote a good image or a truncated one
    -- so folding the decompressor's stderr in anywhere but the end would still
    leave `data.entries[].message` reading `0+61 records in | 0+1 records out |
    3997696 bytes transferred`, which is what #401 measured. Among two failing
    halves the LEFT one goes last: it is upstream, so it is the cause and the
    right half's failure is its consequence. A healthy pipeline keeps the
    natural left-to-right reading order.

    `captured` (tan-cli#487 review finding 5): threaded straight through to
    [`_half_lines`] -- see its docstring."""
    ok = [half for half in (left, right) if half.returncode == 0]
    failed = [half for half in (right, left) if half.returncode != 0]
    lines = [line for half in (*ok, *failed) for line in _half_lines(half, captured=captured)]
    return "\n".join(lines) + "\n" if lines else ""


def _pipeline_returncode(left_rc: int | None, right_rc: int | None) -> int:
    """The code the entry reports for the pipeline: the FIRST non-zero of the two
    halves, left first.

    Reporting only the right half's code -- what this did until tan-cli#401 --
    means a `.wic.gz` that died in `gunzip` is reported as `returncode=0`,
    because `dd` happily exits 0 after writing whatever short stream it was fed.
    `None` (a half killed before it reported a code) is not a zero and never
    becomes one: with no honest code to report the pipeline reports `-1`, the
    same sentinel `_Outcome` defaults to. Pure."""
    for rc in (left_rc, right_rc):
        if rc:
            return rc
    return 0 if left_rc is not None and right_rc is not None else -1


class _Tee:
    """One BINARY `Popen` child stream (stdout or stderr), read to EOF on a
    background thread -- forwarding every chunk to `sink` AS it arrives (so a
    live console still sees the child's output as it happens, unchanged from
    before this class existed) while also accumulating it, so the caller has
    the same transcript a `--format json` capture would have produced
    (tan-cli#522 review, MAJOR 1: `_flow_d_reset_qualified_message` needs a
    transcript to qualify Flow D's reset claim against, and text mode's own
    `_spawn` branch had none at all).

    `stream.read1(n)` on the raw pipe, not `TextIOWrapper.read(n)` (this
    class's OWN first version, and not [`_Drain`]'s single blocking `.read()`
    either): `read1` returns as soon as the OS has ANY bytes ready, up to `n`.
    A bounded read on a *text*-mode stream does NOT have that property -- it
    blocks until it has decoded `n` CHARACTERS or hit EOF, silently reading
    and buffering as many underlying chunks as that takes (tan-cli#519/#522
    review round 3, MAJOR 1: measured against a child dribbling one line
    every 20ms, `TextIOWrapper.read(4096)` delivered nothing to the console
    for over a second at a time -- the exact "capture, then replay after the
    child exits" shape this class exists to avoid on the live-console path
    (the `sink is None` branch of `_spawn` already does that replay
    deliberately; this is the OTHER branch, where a real console is present
    and can show output as it is produced)). `Popen` is spawned WITHOUT
    `text=True` for this branch specifically so this class can read the raw
    bytes and decode them itself, incrementally
    (`codecs.getincrementaldecoder`), so a multi-byte UTF-8 sequence split
    across two `read1` calls is never corrupted or double-counted.

    Two independent threads (one per stream, both writing to the same `sink`)
    means the console's stdout/stderr interleaving is no longer OS-arbitrated
    the way direct fd inheritance was -- each thread's own chunks stay in
    order with themselves, but the two streams may interleave differently
    than before. Both still land on the SAME console, visibly, in real time.

    That is the ONE console-visible change this class was believed to make.
    There was a SECOND, tan-cli#519/#522 review round 3 found only after
    measuring on a real pty: `subprocess.PIPE` means the CHILD's own
    `stdout.isatty()`/`stderr.isatty()` reported `False`, where direct fd
    inheritance (the pre-`_Tee` behaviour) let them report `True` on a real
    terminal. Measured: same invocation, real pty --
    `origin/dev  child sees  stdout_isatty=True   stderr_isatty=True`;
    `pipe tee   child sees  stdout_isatty=False  stderr_isatty=False`.
    `pyocd flash` / `west flash` / `openocd` gate their own `\r`-updated
    progress bar and colour output on `isatty()`, so on a real terminal an
    operator lost the live progress indicator for a multi-minute Alif
    write -- console output was still complete and still live line-by-line,
    but the CHILD renders it differently once it can no longer see a tty of
    its own, and a write that shows no progress reads as hung.

    **FIXED, tan-cli#541.** This class is unchanged -- it still reads one
    binary stream -- but `_spawn` no longer always hands it a pipe: on POSIX,
    when the console `sink` is a real terminal, it hands it the MASTER end of
    a `pty.openpty()` pair whose SLAVE is the child's stdout and stderr, so
    the child sees a tty again and keeps its own rendering. See
    [`_open_console_pty`] for the three cases that still get a pipe (Windows,
    a non-terminal `sink`, a host that cannot allocate a pty) and [`_tee_text`]
    for the one shape change that follows: a pty is one device, so a pty run
    builds ONE tee, not two, and the whole transcript lands in
    `_Outcome.stdout`.

    `join`'s default timeout is `_DRAIN_JOIN_S`, the SAME bound [`_Drain`]
    uses and for the identical reason (tan-cli#519/#522 review round 3,
    BLOCKER): a grandchild the killed child leaves behind (a backgrounded
    `sleep 20 &` inside a shell script `_spawn` ran) still holds this pipe's
    write end open after `proc.kill()`/`proc.wait()` return -- `kill()` reaps
    only the direct child -- so the read loop below never sees EOF until that
    OTHER process exits too. An unbounded `join()` here is what made
    `_FLASH_TIMEOUT_S` toothless: `proc.wait(timeout=...)` returned on
    schedule but the subsequent `.text()` call blocked past it, measured
    hanging past an outer kill entirely on the TimeoutExpired path. A `tan`
    that hangs on a thread rather than reporting a flash result would be the
    worse trade -- the exact sentence `_Drain.join`'s own docstring already
    uses for this same class of problem.

    tan-cli#519/#522 review, MINOR 1: `_DRAIN_JOIN_S` alone documents ONE
    stream's bound. `_spawn` calls [`text`] on TWO `_Tee`s (stdout's and
    stderr's), one after the other, so the real overrun past `_spawn`'s own
    `timeout` is up to `2 * _DRAIN_JOIN_S`, not one -- a straggling
    grandchild can make BOTH joins spend their full bound in sequence.
    Measured: `_spawn(..., timeout=3)` -> 4.00s; `timeout=2` -> 6.01s.
    Bounded and still the right trade, but see `_DRAIN_JOIN_S`'s own comment
    for why that bound alone understates it by 2x."""

    def __init__(self, stream, sink) -> None:
        self._chunks: list[str] = []
        self._stream = stream
        self._sink = sink
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        try:
            for raw in iter(lambda: self._stream.read1(65536), b""):
                chunk = self._decoder.decode(raw)
                if chunk:
                    self._chunks.append(chunk)
                    self._write(chunk)
        except (OSError, ValueError):
            # A PIPE signals EOF with `b""` and never lands here; a PTY
            # MASTER raises `OSError(EIO)` instead, once the last holder of
            # the slave side closes it (tan-cli#541). That is this loop's
            # normal, expected end on the pty path, not an error -- which is
            # why the final decoder flush moved into the `finally` below: left
            # inside the `try`, an EIO would have skipped it and silently
            # dropped a multi-byte character straddling the very last read.
            pass
        finally:
            tail = self._decoder.decode(b"", final=True)
            if tail:
                self._chunks.append(tail)
                self._write(tail)

    def _write(self, chunk: str) -> None:
        try:
            self._sink.write(chunk)
            self._sink.flush()
        except UnicodeEncodeError:
            # The DECODED chunk is a well-formed `str` (the incremental UTF-8
            # decoder above already replaced anything malformed); this is the
            # SINK's own narrower encoding rejecting a character it can
            # represent, not a decode failure. Re-encoded with a lossy
            # fallback instead of losing the whole chunk (tan-cli#519/#522
            # review round 3, MINOR): the bare `except (OSError, ValueError):
            # pass` below used to catch this too -- `UnicodeEncodeError` is a
            # `ValueError` subclass -- discarding the WHOLE 4KiB chunk from
            # the console, including whatever clean ASCII lines shared it.
            try:
                encoding = getattr(self._sink, "encoding", None) or "utf-8"
                self._sink.write(chunk.encode(encoding, "backslashreplace").decode(encoding))
                self._sink.flush()
            except (OSError, ValueError):
                pass
        except (OSError, ValueError):
            # The console went away mid-write (a closed pipe, a torn-
            # down pytest capture). Keep reading and accumulating --
            # the transcript this thread is building still matters
            # even when nobody can watch it live any more.
            pass

    def join(self, timeout: float | None = _DRAIN_JOIN_S) -> None:
        self._thread.join(timeout=timeout)

    def text(self) -> str:
        """Everything this stream said, joined. Joins first ([`_Drain.text`]'s
        own reasoning): reading `_chunks` while the thread may still be
        appending is exactly the read that could observe a partial list.
        Bounded (see `join`'s own docstring): a straggling grandchild still
        holding this pipe open means `_chunks` may be incomplete when this
        returns -- the same tradeoff `_Drain.text` already makes, for the
        same reason."""
        self.join()
        return "".join(self._chunks)


class _Drain:
    """The left half's stderr, read to EOF on a background thread for the
    pipeline's lifetime.

    Creating that pipe without reading it is a silent hang mid-write to a real
    block device: once the decompressor writes more than the OS pipe buffer its
    `write()` blocks forever, it never reaches EOF on stdout, dd's `read()`
    blocks too, and the `wait()` never returns. So the read has to be concurrent
    with the write, which is why it is a thread and not a `.read()` at the end.

    `stream` is `None` in text mode, where the child's stderr is inherited and
    streams straight to the terminal -- there is nothing here to drain, and
    [`text`] answers `""`."""

    def __init__(self, stream) -> None:
        self._chunks: list[bytes] = []
        self._stream = stream
        started = threading.Thread(target=self._read, daemon=True) if stream is not None else None
        self._thread = started
        if started is not None:
            started.start()

    def _read(self) -> None:
        try:
            self._chunks.append(self._stream.read() or b"")
        except (OSError, ValueError):
            # A stream closed underneath the reader. Whatever it had already
            # collected still gets reported; raising here would only kill a
            # daemon thread nobody is watching.
            pass

    def join(self) -> None:
        """Wait for the reader, briefly. Bounded because this also runs on the
        pipeline's cleanup path, where the child may be unkillable (a `dd` in
        uninterruptible IO) and `tan` must still return an outcome."""
        if self._thread is not None:
            self._thread.join(timeout=_DRAIN_JOIN_S)

    def text(self) -> str:
        """Everything the half said, decoded. Joins first: reading `_chunks`
        while the thread may still be appending is exactly the read that made
        the drained bytes look empty and invited dropping them (tan-cli#401)."""
        self.join()
        return _text(b"".join(self._chunks))


def _spawn_pipeline(
    left,
    right,
    capture: bool,
    timeout: float,
    venv_bin: Path | None = None,
    workspace: str | None = None,
    left_executable: str | None = None,
    right_executable: str | None = None,
) -> _Outcome:
    """A decompress -> dd pipeline: wire the decompressor's stdout into dd's
    stdin. Fails when EITHER process fails, and reports the first non-zero of
    their two codes ([`_pipeline_returncode`]).

    BOTH halves' stderr reaches the outcome, each attributed to the program that
    said it ([`_pipeline_stderr`]). Until tan-cli#401 the decompressor's stderr
    was drained (it has to be, see [`_Drain`]) and then thrown away, and the
    outcome carried `dd`'s stderr and `dd`'s rc alone: a `.wic.gz` truncated in
    transit was reported to the extension as `0+61 records in | 0+1 records out |
    3997696 bytes transferred in 0.003888 secs` with `returncode=0`, while
    `gunzip: <image>.wic.gz: unexpected end of file` -- the one line that ends
    the investigation -- had been read by `tan` and dropped. The entry status was
    right and the cause was wrong, which is worse than useless here: the reader
    blames the card or the target and re-runs the flash, writing a partial image
    onto a real block device a second time.

    `venv_bin`/`workspace`: see [`_spawn`] -- the same PATH-prepend/cwd
    threading, applied to BOTH halves of the pipeline (tan-cli#289/#59/#61).
    """
    env = _child_env(venv_bin)
    deadline = time.monotonic() + timeout
    try:
        first = subprocess.Popen(  # noqa: S603 -- argv comes from the pure planner
            list(left),
            executable=left_executable,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture else None,
            env=env,
            cwd=workspace,
        )
    except OSError as err:
        return _Outcome(success=False, stderr=f"could not spawn: {err}", captured=capture)

    drain = _Drain(first.stderr)
    left_label, right_label = _program_label(left), _program_label(right)
    try:
        try:
            second = subprocess.Popen(  # noqa: S603 -- as above
                list(right),
                executable=right_executable,
                stdin=first.stdout,
                stdout=subprocess.PIPE if capture else _stderr_sink(),
                stderr=subprocess.PIPE if capture else None,
                env=env,
                cwd=workspace,
            )
        except OSError as err:
            return _Outcome(success=False, stderr=f"could not spawn: {err}", captured=capture)
        # Close OUR handle on the pipe so the decompressor sees a real EOF when
        # dd exits; otherwise this process keeps the read end open and `first`
        # can block forever on a full buffer.
        if first.stdout is not None:
            first.stdout.close()
        try:
            out, err_text = second.communicate(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _terminate(second)
            _terminate(first)
            killed = _Half(left_label, first.returncode, drain.text())
            return _Outcome(
                success=False,
                stderr=_timed_out_stderr(killed, timeout, captured=capture),
                captured=capture,
            )
        try:
            left_rc: int | None = first.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _terminate(first)
            left_rc = None
        # The drain is joined HERE, before the outcome is built -- not only in
        # the `finally` below, which runs too late to contribute anything to it.
        left_half = _Half(left_label, left_rc, drain.text())
        right_half = _Half(right_label, second.returncode, _text(err_text))
        rc = _pipeline_returncode(left_rc, second.returncode)
        return _Outcome(
            success=rc == 0,
            stdout=_text(out),
            stderr=_pipeline_stderr(left_half, right_half, captured=capture),
            returncode=rc,
            captured=capture,
        )
    finally:
        _terminate(first)
        drain.join()


def _timed_out_stderr(left: _Half, timeout: float, *, captured: bool) -> str:
    """The timeout report, with whatever the decompressor managed to say BEFORE
    it and the sentence itself LAST.

    Last because `_capture_tail` keeps the final four non-empty lines and the
    sentence is the one that names this failure mode; first-half output because
    a `gunzip` that printed a diagnosis and then wedged is a different bench
    problem from one that went quiet, and #401's lesson is that captured stderr
    is never thrown away.

    `captured`: threaded through to [`_half_lines`] for the same reason
    [`_pipeline_stderr`] does -- in text mode `left`'s stderr was never piped
    (it inherited stdio), so a body-less `rc=unknown` header ahead of the
    sentence would claim a diagnosis this process never actually captured."""
    return "\n".join(
        [*_half_lines(left, captured=captured), f"timed out after {timeout:.0f}s and was killed"]
    ) + "\n"


def _terminate(proc) -> None:
    """Best-effort kill of a still-running child. Never raises: it runs on the
    pipeline's cleanup path, and a `finally` that throws would replace a real
    outcome with a traceback."""
    try:
        if proc.poll() is None:
            proc.kill()
    except (OSError, ValueError):
        pass


def _text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw)


def _spawn_jlink(
    argv,
    script: str,
    capture: bool,
    timeout: float,
    venv_bin: Path | None = None,
    workspace: str | None = None,
    executable: str | None = None,
    extra_env: dict[str, str] | None = None,
    no_stdin: bool = False,
    script_prefix: str = "tan-flash-",
) -> _Outcome:
    """Materialise the Commander script to a temp file, append its path as the
    final `-CommanderScript` argument, spawn, and remove the temp file.

    `newline=""` on the write: `Path.write_text`/a text-mode handle translates
    every `\\n` to `os.linesep`, so on Windows this file would silently become
    CRLF (**I-27**). A J-Link Commander script is line-oriented and a stray `\\r`
    lands inside the `loadbin <path>, <addr>` argument.

    The temp file is removed in a `finally` even on a timeout or a spawn error --
    it carries the flash addresses, and a leaked one in the system temp dir is
    both a mess and a small information leak.
    """
    path = None  # stays None when a full disk or no temp folder stops `mkstemp`
    try:
        handle, path = tempfile.mkstemp(prefix=script_prefix, suffix=".jlink")
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as fh:
            # tan-cli#1312: these probes are clones, and a SEGGER firmware
            # update written to a clone is unrecoverable. `exec
            # DisableAutoUpdateFW` opens no emulator, so it is safe as line 1
            # of every script tan hands JLinkExe (listing, preflight, write).
            fh.write(_DISABLE_FW_UPDATE + script)
    except OSError as err:
        if path is not None:
            _unlink(path)
        return _Outcome(
            success=False,
            stderr=f"could not write the J-Link Commander script: {err}",
            captured=capture,
            started=False,
        )
    try:
        # `extra_env` only when given: every pre-#1312 call (and the test
        # doubles that stand in for `_spawn`) keeps the exact old call shape.
        extra: dict[str, Any] = {"extra_env": extra_env} if extra_env else {}
        if no_stdin:
            extra["no_stdin"] = True
        return _spawn([*argv, path], capture, timeout, venv_bin, workspace, executable, **extra)
    finally:
        _unlink(path)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _programs_resolved_in_venv(argv: list[str], venv_bin: Path | None) -> list[str]:
    """Rewrite every PROGRAM position in `argv` -- `argv[0]`, plus the token
    right after a `"|"` pipeline separator -- to its absolute venv path when
    the venv provides that program, mirroring Rust's
    `programs_resolved_in_venv` (tan-cli#289/#59). Arguments are never
    touched, an already-absolute program is left alone, and a tool the venv
    does not provide keeps its bare name so PATH resolution stays in charge.
    Pure.

    `is_rust_absolute`, not `os.path.isabs`: `flash_plan.py`'s own convention
    (see its docstring) exists precisely because `os.path.isabs` answers
    differently for a rooted-but-driveless Windows path across supported
    Python versions (3.13 changed it) -- this argv-rewrite must not disagree
    with the oracle, or with itself between interpreters on the same host.
    """
    if venv_bin is None:
        return list(argv)
    out: list[str] = []
    is_program = True
    for arg in argv:
        if is_program and not is_rust_absolute(arg):
            out.append(tool_in_venv(venv_bin, arg) or arg)
        else:
            out.append(arg)
        is_program = arg == PIPE
    return out


def _child_env(venv_bin: Path | None) -> dict[str, str]:
    """The `env=` every spawn in this module hands its child -- this is the
    flash path, so this is the highest-stakes call site [`spawn_env`]
    (tan-cli#992) exists to protect: a flash tool binding the wrong bundled
    `liblzma`/`libssl`/`libusb`/`libz` under a frozen `tan` is not a build
    failure, it is unpredictable behaviour on the path that programs a
    customer's board.

    Always an explicit dict -- never `None` (tan-cli#992 dropped the
    pre-existing "`None` means inherit" shortcut precisely because plain
    inheritance is the leak): [`spawn_env`]'s own restored copy of
    `os.environ`, with the venv's bin dir prepended onto PATH when one is in
    play.

    One definition, called by [`_spawn`], [`_spawn_pipeline`] and
    [`_resolution_env`], rather than the same expression written out three
    times: tan-cli#567's whole shape is a lookup and a spawn that drifted into
    disagreeing, and the env is the other half of what they must agree on."""
    env = spawn_env()
    if venv_bin is None:
        return env
    return prepend_path(env, venv_bin)


def _resolution_env(venv_bin: Path | None) -> dict[str, str]:
    """The environment a child spawned with this `venv_bin` will actually see
    -- the ONE thing `argv[0]` may be resolved against (tan-cli#567/#510).

    [`_child_env`] itself, which (tan-cli#992) no longer ever returns `None`:
    resolving against a different PATH than the child gets is precisely how
    tan-cli#510's MAJOR 2 let an approved tool and a spawned tool be two
    different files."""
    return _child_env(venv_bin)


def _unresolved_program_outcome(program: str, venv_bin: Path | None, capture: bool) -> _Outcome:
    """The refusal for a plan whose program is on neither PATH nor the venv.

    **Refused, never spawned bare (tan-cli#567).** "Not on PATH and not in the
    workspace venv" leaves exactly one place `CreateProcess` could still find
    something by that name: the current directory -- the customer's project.
    Handing the OS the bare name at that point is not "letting the OS report a
    clean not-found", it is asking the project directory to supply the binary
    that writes to the board. So this becomes a failed entry instead, with the
    searched PATH named the same way `tool_lookup.resolve_tool`'s `missingTool`
    refusal names it (tan-cli#510's acceptance: a refusal a customer can act on
    without a support ticket).

    On POSIX this replaces a message, not an outcome: `execvp` never searched
    the current directory, so the same plan already failed here -- with
    `could not spawn: [Errno 2] No such file or directory: 'dd'`. The `could
    not spawn:` prefix is kept so both read the same way in
    `data.entries[].message`.

    **Defence in depth, not a hole being plugged** -- correcting this fix's own
    first telling, that the `gunzip`/`xz`/`dd` halves of a `.wic.gz` pipeline
    reach the spawn "with no tool gate in front of them at all". False in both
    halves, measured: `dd` IS declared (`_REGISTRY["yocto_wic"].requires ==
    ('bmaptool', 'dd')`, same for `yocto_wic_to_sd_or_emmc`) so `tool_gate`
    covers it, and `plan_yocto_wic` `which`-checks `gunzip`/`gzip`/`xz` itself
    through the callable this module hands it ([`_tool_available`], the same
    walk) -- `plan_yocto_wic(inp, which=lambda t: t in ("dd",))` raises
    `FlashPlanError` and never returns a plan for this function to see.

    What is left is the window between plan time (gate, planner) and spawn time
    (here): a tool removed, a `PATH` rewritten or a venv torn down in between --
    as would a backend naming a program its `requires` never declares and its
    planner never `which`-es (`xspi_flashwriter` already: `requires=()`, argv[0]
    `flash-writer-scif`, unreachable only because its confirmed arm raises).
    `--skip-missing-tools` is about the declared list, not about this."""
    searched = resolve_tool(program, _resolution_env(venv_bin)).searched
    venv_note = (
        " and the workspace venv does not provide it"
        if venv_bin is not None
        else " (no workspace venv resolved for this run)"
    )
    return _Outcome(
        success=False,
        stderr=(
            f"could not spawn: `{program}` was not found -- searched {searched}"
            f"{venv_note}. Refusing to hand the bare name to the OS: on Windows "
            "that lets the current directory supply the binary (tan-cli#567)."
        ),
        captured=capture,
    )


def _execute(
    plan: FlashPlan,
    capture: bool,
    venv_bin: Path | None = None,
    workspace: str | None = None,
    probe_guard: "_ProbeGuard | None" = None,
    jlink_exe: str | None = None,
    script_prefix: str | None = None,
    timeout_s: float | None = None,
) -> _Outcome:
    """Spawn the plan: a pipeline (a `"|"` token), a J-Link plan (temp Commander
    script), or a plain single process.

    `venv_bin`/`workspace` (tan-cli#289/#59/#61): the run-wide west-capable
    workspace venv bin dir and west workspace topdir, resolved once in
    [`_run`]. `argv[0]` (and the post-`"|"` token) is rewritten to the venv's
    own copy when it provides one ([`_programs_resolved_in_venv`]); the venv
    only joins the child's PATH when a program was ACTUALLY resolved there
    (mirroring the oracle's `on_path = if argv == plan.argv { None } else {
    venv_bin }`) -- a plan naming only absolute/non-venv tools must not have
    its PATH silently rewritten for no reason.

    **tan-cli#567: every remaining PROGRAM position is then pinned to an
    absolute path via `executable=`, and a plan whose program does not resolve
    is REFUSED rather than spawned.** The venv rewrite above only ever covered
    tools the venv itself provides, so `west`, a host-PATH
    `openocd`/`pyocd`/`JLinkExe`, and both halves of the `gunzip | dd` image
    pipeline all reached `subprocess.run`/`Popen` as bare names -- and a bare
    `argv[0]` on Windows is resolved by `CreateProcess`
    (`lpApplicationName=NULL`), whose documented search order consults *the
    current directory for the parent process* BEFORE `%PATH%`. tan's cwd for a
    flash is the customer's project. So a project carrying its own
    `openocd.exe`/`dd.exe` at its root got that binary spawned against attached
    silicon, having passed a tool gate that had carefully looked at `%PATH%`
    and nowhere else. #510 closed exactly this on the build path; this is the
    write path, where the consequence is a wrong image on a customer's board.

    **`executable=`, NOT an `argv[0]` rewrite -- and the oracle is why.** #510
    fixed the build spawn by replacing `argv[0]` with the resolved path
    (`[resolved_tool, *spawn_args]`). Doing the same here is measurably wrong:
    a spawned tool prints ITS OWN `argv[0]` in its diagnostics, so
    `test_a_real_spawn_diffs_including_the_captured_failure_tail` went red with
    `data.entries[].message` reading `yocto_wic[c1]: /usr/bin/dd: failed to
    open ...` where the frozen oracle envelope says `dd: failed to open ...`.
    That is a customer-visible envelope regression AND an absolute-host-path
    leak into a message the VS Code extension renders. `executable=` is the
    mechanism that was wanted all along: on POSIX it is `execv(resolved,
    args)`, so the child keeps the `argv[0]` the plan named; on Windows it
    fills `lpApplicationName`, and a non-NULL `lpApplicationName` means
    `CreateProcess` performs NO SEARCH AT ALL -- strictly stronger than handing
    it a resolved name it would still have parsed. `args` therefore stays
    byte-identical to what the oracle spawns, and `_program_label`'s basename
    for a pipeline half is unchanged.

    The ORDER matters and is not interchangeable: `on_path_bin` is decided by
    the VENV rewrite alone, before the PATH resolution runs. Deciding it after
    would prepend the venv to the child's PATH whenever ANY program resolved to
    an absolute path -- i.e. almost always -- which is the "must not have its
    PATH silently rewritten for no reason" rule above, inverted. And the PATH
    resolution is done against the env the child will ACTUALLY get
    ([`_resolution_env`]), never `os.environ` when those differ: resolving
    against one environment and spawning into another is tan-cli#510's own
    MAJOR 2, and it would reintroduce the same check/spawn disagreement one
    call up.
    """
    argv = list(plan.argv)
    if plan.jlink_script is not None:
        # tan-cli#1336: the J-Link tool is NEVER resolved from the project venv --
        # see `tan.core.jlink_binary`. One resolution for the whole run.
        exe = jlink_exe
        if exe is None:
            # Never re-resolve here: the caller resolved ONCE and a missing binary is a
            # refusal (tan-cli#1348 review).
            return _Outcome(
                success=False, stderr=_NO_TRUSTED_JLINK, captured=capture, started=False)
        extra_env = None
        if probe_guard is not None:
            refusal = _probe_guard_refusal(probe_guard, exe, None, workspace)
            if refusal is not None:
                return _Outcome(success=False, stderr=refusal, captured=capture)
            extra_env = probe_guard.env()
        extra = {"extra_env": extra_env} if extra_env else {}
        if script_prefix:
            extra["script_prefix"] = script_prefix
        return _spawn_jlink(
            argv, plan.jlink_script, capture, timeout_s or _FLASH_TIMEOUT_S, None, workspace, exe,
            **extra,
        )
    # `spawned` is what the child's own `argv` will be -- the oracle's argv,
    # venv rewrite included. `resolved` is the same list with each PROGRAM
    # position replaced by its absolute location; only its program entries are
    # ever read, and only as `executable=`.
    spawned = _programs_resolved_in_venv(argv, venv_bin)
    on_path_bin = venv_bin if spawned != argv else None
    resolved, unresolved = resolve_program_positions(
        spawned, _resolution_env(on_path_bin), PIPE
    )
    if unresolved is not None:
        return _unresolved_program_outcome(unresolved, on_path_bin, capture)
    if PIPE in spawned:
        cut = spawned.index(PIPE)
        return _spawn_pipeline(
            spawned[:cut],
            spawned[cut + 1 :],
            capture,
            _FLASH_TIMEOUT_S,
            on_path_bin,
            workspace,
            resolved[0],
            resolved[cut + 1],
        )
    return _spawn(spawned, capture, _FLASH_TIMEOUT_S, on_path_bin, workspace, resolved[0])


#: Terminal control sequences a tool emits ONLY because it can see a tty:
#: CSI (`\x1b[31m` colour, `\x1b[K` erase-line, `\x1b[1G` cursor-move,
#: `\x1b[?25l` hide-cursor), OSC (`\x1b]0;title\x07`, terminated by BEL or
#: ST), and the two-character escapes (`\x1bM`, `\x1b7`). Stripped from the
#: message only -- never from what is streamed live to the console, where they
#: are exactly what the operator should see (tan-cli#541 review, MAJOR 2).
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-Z\\-_]"  # two-character escapes
)


def _console_lines(text: str) -> list[str]:
    """The lines a TERMINAL would be showing after `text` was drawn on it --
    the input `_capture_tail` actually wants (tan-cli#541 review, MAJOR 2).
    Pure.

    Two things `str.splitlines()` gets wrong for a transcript that came off a
    pty, and got wrong the moment tan-cli#541 gave the child a tty back:

    * **It splits on `\\r`.** A `\\r`-redrawn progress bar -- which is what
      `pyocd`/`west`/`openocd` draw once they can see a terminal, and the
      whole reason #541 exists -- is ONE line on the screen and N lines to
      `splitlines()`. Measured on the pty path before this fix, three of
      `_capture_tail`'s four slots went to redraws of the same bar
      (`'[40%] writing image | [70%] writing image | [100%] writing image |
      Error: could not connect to target'`) and pushed the tool's actual
      diagnosis out. Split on `\\n` alone and keep only the segment after the
      LAST `\\r`, and the bar costs one slot showing its final state, which is
      what the operator was looking at. (`splitlines()` also splits on `\\v`,
      `\\f`, `\\x1c`-`\\x1e`, `\\x85`, `\\u2028`/`\\u2029` -- none of which
      end a line on a terminal either, and any of which can appear verbatim in
      a binary-ish tool dump.)
    * **It leaves the escapes in.** `data.entries[].message` and the text-mode
      `FAIL:` line are strings a customer reads and a `--format json` consumer
      may store or re-render; measured, a raw `\\x1b[31m` shipped inside one.

    **`\\r\\n` is a LINE ENDING; a bare `\\r` is a redraw.** The two have to be
    told apart BEFORE the collapse above, or the collapse eats the whole
    transcript on Windows (tan-cli#575 review). A Windows child writes `\\r\\n`,
    and the live-console tee reads the raw pipe and decodes it itself
    (`_Tee`) rather than letting `text=True` translate -- so every `\\r\\n` the
    tool wrote reaches here intact. Split on `\\n`, and each row then ENDS in
    `\\r`; the segment after that last `\\r` is the empty string, every row is
    dropped by the blank test below, and `_capture_tail` returns nothing but
    the bare `exited rc=N`. Measured on the shipped source before this fix:
    `_console_lines('Error: could not connect to target\\r\\n')` -> `[]`. That
    is not a test artefact -- it blanks the flash failure diagnosis for every
    Windows operator, which is the exact surface tan-cli#541's MAJOR 2 exists
    to protect. So the carriage return that belongs to the TERMINATOR is
    stripped first, and only what is left is read for redraws.

    `rstrip("\\r")` rather than removing exactly one, because a redraw is only
    ever observable when content FOLLOWS the `\\r`: trailing carriage returns
    drew nothing, so they can erase nothing. That also settles the last
    segment, which has no `\\n` after it and so no terminator to strip --
    a transcript that ends mid-row (`'Error: ...\\r'`, a tool killed on
    `_FLASH_TIMEOUT_S` just after returning the cursor, or a bar's final
    `\\r` with the newline still unwritten) keeps the row the terminal is
    still showing, where reading it as an erasure would throw away the
    diagnosis of the very run that failed.

    Deliberately NOT a terminal emulator: no cursor-position model, no
    scrollback. It collapses `\\r` runs and drops escape sequences, which is
    the whole of the damage a progress bar does to a captured transcript."""
    lines = []
    for raw in text.split("\n"):
        # The `\r` of a `\r\n` terminator (and any trailing one that drew
        # nothing) is not a redraw -- strip it before looking for redraws.
        row = raw.rstrip("\r")
        # After the last `\r`: what the redraws finally left on that row.
        drawn = _ANSI_ESCAPE_RE.sub("", row.rsplit("\r", 1)[-1]).rstrip()
        if drawn.strip():
            lines.append(drawn)
    return lines


def _capture_tail(outcome: _Outcome) -> str | None:
    """The failure tail from the ALREADY-captured output -- a pure read, no
    second spawn. The last 4 non-empty lines joined by " | ", or `None` when the
    process actually succeeded.

    Lines as a TERMINAL would show them ([`_console_lines`]), not as
    `str.splitlines()` finds them: since tan-cli#541 handed the child a pty,
    the transcript can carry the `\\r` redraws and the colour a tool only
    emits for a tty, and both were reaching the customer-visible string.

    **stderr-first is preserved where the streams still exist, and is
    deliberately not reconstructed where they do not.** A pty is ONE device by
    construction -- that is what makes it a terminal -- so a pty run's whole
    transcript arrives in `.stdout` with `.stderr` empty (see [`_tee_text`])
    and this preference has nothing to choose between. tan-cli#541 review,
    MAJOR 2 asked whether that loss is acceptable; the answer, measured rather
    than asserted:

    * The reported harm was a bar displacing the diagnosis, and that was the
      `\\r` split above, not the merge -- with it fixed the bar costs ONE slot
      and the measured 3-line diagnosis arrives whole (`'[100%] writing image
      | Error: flash algo timed out |   target reported SWD fault at
      0x08000000 |   the image on the device may be partial'`, against dev's
      `'Error: flash algo timed out | ...'`). What is left is one line of TRUE
      context -- how far the write got before it failed.
    * The residual loss is bounded and one-sided: only a diagnosis longer than
      three lines loses its OLDEST line, and only on a terminal.
    * Splitting it back apart is not free. Giving the child two ptys would
      restore the preference but would hand it two DIFFERENT terminals, would
      re-interleave the two streams through two reader threads instead of the
      child's own write order, and -- the load-bearing one -- would cost a
      positional transcript reading its chronological ordering (tan-cli#540
      review, MAJOR 1, on the now-removed `swd_probe` backend's own
      write-verification reading: whether a halt failure came before or after
      the load was the entire distinction between a failed write and a benign
      busy core). Trading a correct flash verdict for a fourth line of tail is
      the wrong way round.
    * And the preference is not uniformly a win even where it survives: it
      picks stderr over stdout whenever stderr is non-blank, so a tool whose
      real diagnosis goes to stdout and whose stderr carries only a
      deprecation notice is reported by the notice. The merged transcript
      shows the diagnosis.

    The PIPE path is untouched: two streams, `.stderr` preferred exactly as
    before."""
    if outcome.success:
        return None
    return _join_tail(_captured_lines(outcome), outcome.returncode)


def _captured_lines(outcome: _Outcome) -> list[str]:
    """The captured transcript as a terminal shows it, stderr preferred (see
    [`_capture_tail`])."""
    text = outcome.stderr
    if not text.strip():
        text = outcome.stdout
    return _console_lines(text)


def _join_tail(lines: list[str], returncode: int) -> str:
    tail = lines[-4:]
    if not tail:
        return f"exited rc={returncode}"
    return " | ".join(tail)


def _execute_message(outcome: _Outcome, method: str, entry_id: str) -> str:
    """In JSON mode reuse the output already captured by the single spawn (never
    re-run the flash); in text mode the child already streamed, so report the
    rc-style summary -- UNLESS `outcome` itself carries a TAN-AUTHORED
    diagnosis (tan-cli#487, defect 4).

    `outcome.captured` alone used to gate this: true only in JSON mode, so in
    text mode -- the default human invocation of the one command that writes
    hardware -- `_spawn`'s `timed out ... and was killed`/`could not spawn:
    <err>`, `_spawn_pipeline`'s `_timed_out_stderr`, and `_spawn_jlink`'s
    `could not write the J-Link Commander script: <err>` were all composed
    and then discarded, reported as a bare `flash command failed` even though
    every one of them populates `outcome.stderr` regardless of mode.

    tan-cli#519/#522 review, MAJOR 1: an ORDINARY text-mode failure -- the
    child streamed straight to the console and then exited non-zero, with no
    tan-authored diagnosis at all -- used to leave BOTH `stderr`/`stdout`
    empty unconditionally, so this always fell through to the bare `flash
    command failed` sentence. That is no longer true for `_spawn`'s two
    single-tool branches (the wrapped-console capture-and-replay branch, and
    the live-console branch now [`_Tee`]s instead of only streaming): both
    populate `outcome.stdout`/`.stderr` with the child's own transcript in
    EVERY mode now, so an ordinary text-mode failure whose child printed a
    diagnosis on stderr/stdout (`Error: could not connect to target`, say)
    now surfaces that diagnosis here too, in place of the old generic
    sentence -- a CUSTOMER-VISIBLE change to the exact string
    `data.entries[].message` (and the text-mode `FAIL:` line) reports for
    every `_spawn`-backed method (`alif_mram_jlink`, `alif_setools`,
    `west_flash`, ...), declared in this change's own CHANGELOG entry. The
    bare fallback
    now survives only for a child that truly prints nothing (both streams
    genuinely empty) and for `_spawn_pipeline`'s UNCAPTURED text-mode path,
    which pipes neither half's stderr at all and so still reaches
    `_Outcome.stderr == ""` unconditionally -- see [`_half_lines`]'s own
    docstring for that narrower, still-true case."""
    if outcome.captured or outcome.stderr.strip() or outcome.stdout.strip():
        tail = _capture_tail(outcome)
        if tail:
            return f"{method}[{entry_id}]: {tail}"
    return f"{method}[{entry_id}]: flash command failed"


#: The exact tail `plan_alif_mram_jlink` always appends to `ok_message` -- see its
#: own `f"...; {COMPARED}; PIN-reset"` lines (tan-cli#1321, #1712: `verifybin` compares
#: with J-Link's flash CACHE, it is no chip readback). Matched
#: verbatim so the qualification below is a targeted substring swap, not a
#: re-derivation of the message shape. The markers that trigger it are
#: `flow_d_report.RESET_FAILURE_MARKERS` (tan-cli#522, #1321).
_FLOW_D_VERIFIED_AND_RESET = f"; {COMPARED}; PIN-reset"
_FLOW_D_VERIFIED_ONLY = f"; {COMPARED}; {RESET_NOT_SEEN}"
#: tan-cli#1445: `--no-reset`. Honest about what tan can and cannot promise: J-Link's `exit`
#: has been seen to resume the core even without a reset command (bench, tan-cli#1458).
_FLOW_D_NO_RESET = (
    f"; {COMPARED}; --no-reset: no reset command was sent, but J-Link's exit may resume the "
    "core (the board is not held in reset)"
)
#: tan-cli#1453: the halt failed but a non-halting DHCSR read proved the core ran.
_FLOW_D_VERIFIED_BOOTED = (
    f"; {COMPARED}; boot proven, PIN reset not (the image booted after the write: {{witness}})"
)
_FLOW_D_VERIFIED_NOHALT = f"; {COMPARED}; PIN-reset (boot confirmed without a halt: {{witness}})"


def _flow_d_reset_qualified_message(ok_message: str, outcome: _Outcome) -> str:
    """Downgrade Flow D's claimed `PIN-reset` to what the transcript actually
    shows (tan-cli#522).

    `plan_alif_mram_jlink` composes `ok_message` at PLAN time, before the
    write has run -- it has no transcript to consult, so it reports the
    INTENDED outcome ("verified and PIN-reset") unconditionally. The write
    itself is genuinely fine here (`outcome.success` is `True`, `verifybin`
    passed), but a busy-resident image can keep the core running straight
    through `VC_CORERESET`, so the reset half did not take even though
    JLinkExe still exits 0 -- the identical message otherwise reports every
    run alike, whether the reset landed or the transcript ended in three
    lines of J-Link errors. `data.entries[].message` is what a `--format
    json` consumer renders as the outcome of the flash (the same surface
    tan-cli#402/#487 fixed for the device/address halves of this message),
    so an operator reading it cannot tell the two apart -- and on this board
    the reset is what would have started the freshly-written image.

    Scoped to a substring match on the CAPTURED transcript
    (`outcome.stdout`/`.stderr` -- see `_Outcome`/`_spawn`). tan-cli#522
    review, MAJOR 1: this used to be populated ONLY under `--format json`'s
    single-spawn capture, so in text mode -- the default human invocation --
    this was a silent no-op and the qualification never reached the operator
    reading the console, even though JLinkExe's own transcript streamed
    straight past them there too. `_spawn`'s live-console branch now TEES
    that same transcript (streamed live to the console AND collected, via
    [`_Tee`]) instead of only streaming it, so `outcome.stdout`/`.stderr` are
    populated in every mode and this function needs no mode split of its
    own. Not a general transcript-scraping layer: this reads only the one
    tail `plan_alif_mram_jlink` always appends, and only for
    `FLOW_D_METHOD`.

    tan-cli#519/#522 review, NIT (residual risk, not fixed): the transcript
    this reads is [`_Tee.text`]'s bounded join, which can be INCOMPLETE if a
    grandchild the killed child leaves behind still holds the pipe open past
    `_DRAIN_JOIN_S` -- see that method's own docstring. Should that bound
    ever truncate a real JLinkExe transcript mid-halt-failure, the marker
    substring search above finds nothing and this function falls through to
    `return ok_message` UNCHANGED -- the OPTIMISTIC `"; verified and
    PIN-reset"` claim, the exact wrong claim tan-cli#522 exists to stop. No
    plausible JLinkExe repro for this was constructible during this review
    (a 24 MB transcript drains through the tee in ~0.13s, far under the
    2s/4s bound), so this is documented risk, not a reproduced defect."""
    if _FLOW_D_VERIFIED_AND_RESET not in ok_message:
        return ok_message
    if not reset_failures(outcome.stdout + outcome.stderr):
        return ok_message
    return ok_message.replace(_FLOW_D_VERIFIED_AND_RESET, _FLOW_D_VERIFIED_ONLY)


#: `ALP_FLASH_REQUIRE_DPIDR=1` (tan-cli#589) -- the env spelling, matching the
#: `ALP_FLASH_FORCE=1` idiom this same command already reads for its confirm
#: gate (`_run`), so a bench/factory harness arms both the same way.
REQUIRE_DPIDR_ENV = "ALP_FLASH_REQUIRE_DPIDR"


def _dpidr_unarmed_advisory(entry_id: str, method: str | None) -> str:
    """The `flash.dpidr-preflight-unarmed` warning text for one entry (tan-cli
    #520, generalised off the method by tan-cli#609). Pure.

    The method NAMES ITSELF here rather than a single backend's string being
    hardcoded: #609 measured an AEN Flow D write emitting no advisory at all,
    and the fix that makes it emit one must not then mislabel it as some other
    backend's write. `swd_probe` (removed by tan-cli#732) was the original
    hardcoded spelling; this renders byte-for-byte what it rendered for that
    backend -- the only difference is which entries reach it.

    The remedy clause is keyed off the method because a future second backend
    could need a different ARMED shape, the way `swd_probe` once did (its own
    `expect_dpidr` armed alone, off the already-resolved write device,
    `FlashPlan.preflight_device` -- no `jlink_device` pairing). Flow D pairs
    `expect_dpidr` with `flash_args.jlink_device`, the LIVE-CORE attach
    profile, which is a different field from `jlink_flash_device` (the
    write-time MRAM-loader profile that arms Flow D itself) -- telling an AEN
    operator to set only `expect_dpidr` would earn them a half-armed refusal
    from `validate_flow_d_preflight_args` on the next run.
    """
    remedy = (
        "Set flash_args.expect_dpidr AND flash_args.jlink_device (the live-core "
        "attach profile, not jlink_flash_device) to arm it."
        if method == FLOW_D_METHOD
        else "Set flash_args.expect_dpidr to arm it."
    )
    return (
        f"{entry_id}: {method} wrote with no flash_args.expect_dpidr set -- "
        "the read-only SW-DP ID preflight did not run, so a cloned/shared "
        f"probe serial could still have reached the wrong board. {remedy}"
    )


def _require_dpidr_gate(
    method: str, entry_id: str, flash_args: Any, preflight_device: str | None
) -> str | None:
    """The `ALP_FLASH_REQUIRE_DPIDR=1` decision for one entry: a refusal
    message, or `None` to proceed. Pure. The CALLER checks
    `ctx.require_dpidr` -- this answers only "is this write guarded".

    Scoped by `DPIDR_GUARD_COVERAGE`, not by a `method ==` literal (tan-cli
    #609), so the strict switch and the default advisory cover exactly the
    same methods and cannot drift apart the way they had before #609: the
    advisory was wired to a single hardcoded method (`swd_probe`, removed by
    tan-cli#732) and #607 wired the switch to the same one after it, leaving
    the AEN's customer MRAM path outside both.

    `armed` is written as `possible and not <the advisory's own predicate>`
    rather than as a second reading of `flash_args`, for the same reason the
    #520 call site hoisted its arm test to a single local: two spellings of
    "is the guard up" silently disagreeing is how a refusal fires on a guarded
    write, or stays silent on an unguarded one. An entry where a preflight is
    IMPOSSIBLE is never `armed`, so it refuses too -- with different
    remediation, see `_require_dpidr_refusal`. No registered backend today
    reaches that branch (`swd_probe`'s openocd/pyocd arm was the one that
    could); it stays reachable for a future split-arm backend.
    """
    if not DPIDR_GUARD_COVERAGE.get(method, False):
        return None
    possible = dpidr_preflight_possible(method, preflight_device)
    armed = possible and not dpidr_preflight_unarmed(method, flash_args, preflight_device)
    if armed:
        return None
    return _require_dpidr_refusal(method, entry_id, possible)


def _require_dpidr_refusal(method: str, entry_id: str, preflight_possible: bool) -> str:
    """The refusal text for a write that `ALP_FLASH_REQUIRE_DPIDR=1` demands a
    wrong-board guard for and that has none (tan-cli#589; generalised past a
    single hardcoded method by tan-cli#609). Pure.

    **Why the conditional #589 asks for cannot be implemented as written.**
    #589 asks for `flash.dpidr-preflight-unarmed` to become a refusal "for
    boards whose metadata declares a SW-DP ID". There is no such second
    declaration to read: `flash_args.expect_dpidr` IS the declaration, so
    "declares an ID" and "is armed" are the same predicate and the conditional
    collapses. What remains is a choice of DEFAULT, and there are three
    options, not two (tan-cli#590 REVIEW, MAJOR 3 -- an earlier version of
    this docstring listed only the first two and read as though opt-in were
    the only workable design; it is not):

    * **Advisory by default** (what ships). An `issues[]` warning does not
      stop a write, so on its own it did not answer #589's near-miss -- which
      happened on an UNATTENDED bench run, where nobody reads warnings between
      the plan and the write. Hence the switch below.
    * **Refuse always, no override.** No shipped alp-sdk preset carries a
      SW-DP ID today (measured: `expect_dpidr` appears nowhere under
      `metadata/**`) and tan is forbidden from deriving one, so this refuses
      100% of real writes with no way out. That is not defensible.
    * **Refuse by default WITH a documented override** (e.g. an
      `ALP_FLASH_ALLOW_UNGUARDED=1`, or reusing the existing
      `ALP_FLASH_FORCE`). This one refuses NOBODY: the refusal text is itself
      the discovery mechanism, delivered at the one moment the operator is
      looking. It is strictly stronger than the shipped default for the
      customer path -- a bricked-device recovery is a real, maintainer-
      confirmed scenario (a customer CAN flash, to recover a bricked device,
      with Alp Lab-supplied binaries), and such a customer will never have
      read a bench doc to know an env var exists.

    The shipped default is the FIRST, and the reason is scope rather than
    design: #589's actual incident is a bench host, where the switch is set
    once and is sufficient, and tan-cli#610 endorses exactly this shape while
    the SW-DP ID is unverified -- arming anything by default before that value
    is settled would refuse writes against an ID nobody can source.
    Refuse-with-override is the better end state for the customer path and is
    recorded as a follow-up, not dismissed.

    An env var rather than a flag deliberately -- a per-invocation flag is
    forgotten precisely on the run that needed it, and this is a property of
    the host, not of the command.

    **Scope: every method tan can run the preflight for** -- today Flow D
    (`alif_mram_jlink`) alone, read off `DPIDR_GUARD_COVERAGE` rather than a
    `method ==` literal (tan-cli#609). #589 shipped this switch scoped to
    `swd_probe` (removed by tan-cli#732), matching the advisory's own scope at
    the time; #609 then measured that the advisory never reached the AEN at
    all, so the Alif MRAM write -- the genuinely CUSTOMER-facing flash path --
    sat outside
    both halves of the guard. Widening the switch with the advisory, off one
    shared table, is what stops the next backend inheriting the same silence.
    It changes nothing for anyone who has not set the env var: the switch is
    opt-in and defaults off.

    **Where the Flow D refusal fires matters.** `_flash_entry` calls this for
    Flow D from the same early point tan-cli#512 hoisted Flow D's preflight
    to -- ahead of the SETOOLS auto-sign, which is itself a real write into
    the customer's SETOOLS install (`app-gen-toc` REWRITES
    `build/app-package-map.txt`).

    **The `preflight_possible=False` branch below is a general fallback, not
    dead prose.** No registered backend reaches it today: Flow D is J-Link by
    construction and always `preflight_possible`. `swd_probe`'s openocd/pyocd
    arm was the one case where an armed preflight was not merely absent but
    IMPOSSIBLE (the DPIDR read is a JLinkExe-only primitive), so that arm had
    no wrong-board guard AND no advisory either -- the quietest case of the
    two, and the exact failure #589 measured (the probe resolved to a device
    that was a different SoC on a different, unreserved board). The branch
    stays for a future backend with a comparable split arm.

    `preflight_possible` is `dpidr_preflight_possible`'s answer for this
    entry, threaded in rather than recomputed, so the branch a customer READS
    is the same one the gate DECIDED on. `method` prefixes the message; the
    only wording specific to a covered method today is Flow D's paired
    remedy, since `expect_dpidr` alone would earn an AEN manifest a
    half-armed refusal on its next run."""
    if preflight_possible:
        remedy = (
            "flash_args.expect_dpidr to this board's SW-DP IDR AND "
            "flash_args.jlink_device to its live-core attach profile (Flow D pairs "
            "the two; jlink_flash_device is the write-time loader, not this)"
            if method == FLOW_D_METHOD
            else "flash_args.expect_dpidr to this board's SW-DP IDR"
        )
        return (
            f"{method}[{entry_id}]: {REQUIRE_DPIDR_ENV}=1 is set and "
            "flash_args.expect_dpidr is not -- refusing to write with no wrong-board "
            "guard. The read-only SW-DP ID preflight is the only check that the probe "
            "reached the intended board: JLinkExe selects a probe by serial alone, and "
            f"a cloned or shared serial cannot be told apart without it. Set {remedy}, "
            f"or unset {REQUIRE_DPIDR_ENV} to accept an unguarded write."
        )
    return (
        f"{method}[{entry_id}]: {REQUIRE_DPIDR_ENV}=1 is set, but this run is taking "
        "the openocd/pyocd path, which has no SW-DP ID preflight of its own -- "
        "refusing to write with no wrong-board guard. OpenOCD's `adapter usb location` "
        "selects a probe but never confirms which board is on the other end of the SWD "
        "cable. Ensure a SEGGER J-Link is on PATH (and flash_args.use_openocd/use_pyocd "
        "are not forcing this path), add flash_args.jlink_device and set "
        f"flash_args.expect_dpidr, or unset {REQUIRE_DPIDR_ENV} to accept an unguarded "
        "write."
    )


# ── per-entry dispatch ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Context:
    sku: str
    build_root: str
    sdk_root: str
    dry_run: bool
    skip_missing_tools: bool
    force_confirm: bool
    capture: bool
    #: The west-capable workspace venv's bin dir, when one resolves
    #: (tan-cli#289/#59). `None` on CI, an activated venv, or the contract
    #: harness -- every spawn/gate below then behaves exactly as before.
    venv_bin: Path | None = None
    #: The west workspace topdir (holding `.west/`), when one resolves
    #: (tan-cli#289/#61) -- becomes every spawned child's cwd so `west
    #: flash` can see alp-sdk's out-of-tree runners. `None` keeps the old
    #: app-dir cwd, matching the oracle exactly.
    workspace: str | None = None
    #: `--setools-dir` (tan-cli#368) -- the HIGHEST-precedence SETOOLS
    #: source, ahead of `SETOOLS_DIR` and `flash_args.setools_dir`; see
    #: `tan.core.setools.resolve_setools_dir`. `None` when the flag was not
    #: given, in which case resolution falls through to the other two exactly
    #: as before.
    setools_dir: str | None = None
    #: `ALP_FLASH_REQUIRE_DPIDR=1` (tan-cli#589) -- the OPT-IN strict half of
    #: the wrong-board guard. Default `False`, i.e. every existing invocation
    #: behaves byte-for-byte as before and an unarmed write keeps the
    #: `flash.dpidr-preflight-unarmed` advisory. When set, an unarmed write on
    #: any method the guard covers (`DPIDR_GUARD_COVERAGE` -- Flow D today,
    #: not the single hardcoded `swd_probe` #589 shipped it scoped to)
    #: REFUSES before anything spawns, and before Flow D's SETOOLS auto-sign
    #: mutates anything -- see [`_require_dpidr_refusal`] for the whole
    #: argument and [`_require_dpidr_gate`] for the decision itself.
    require_dpidr: bool = False
    #: `--recover` (tan-cli#611) -- the operator's half of the deliberate action
    #: that reaches a `flash_policy: recovery_only` helper. Inert on its own:
    #: `helper_flash_gate` also requires `helper_filter` to name the entry, so a
    #: whole-manifest run cannot sweep a recovery helper in.
    recover: bool = False
    #: The run's `--helper NAME`, or `None` (tan-cli#611). Already applied by
    #: `plan_flash_targets` as a target FILTER; carried here as well because the
    #: recovery gate needs to know the run was narrowed to ONE named entry, which
    #: a filtered target list alone cannot say (a manifest with a single helper
    #: yields the same list unfiltered).
    helper_filter: str | None = None
    #: `--atoc-unqueryable` (tan-cli#1252) -- the CLI half of the whole-ATOC
    #: acknowledgement, OR-ed with `flash_args.atoc_unqueryable` at the one
    #: Flow D site that decides. Default `False`, so every existing invocation
    #: behaves as before EXCEPT a confirmed Flow D write, which now refuses
    #: until one of the two spellings acknowledges it. Deliberately has no
    #: environment-variable half, unlike `force_confirm`/`require_dpidr` --
    #: see `flash_plan.atoc_replacement_acknowledged` for why.
    atoc_unqueryable: bool = False
    #: `--replace-atoc` (tan-cli#1267) -- Flow A's override of the `alif_flash`
    #: runner's own pre-burn ATOC guard. Never OR-ed with, aliased to or
    #: implied by `atoc_unqueryable` above, and CLI-only: no manifest key and
    #: no env var (see `tan.core.atoc_guard`'s module docstring).
    replace_atoc: bool = False

    #: `--probe-serial` / `--probe-usb-path` (tan-cli#1312): override
    #: `flash_args.jlink_serial` for this run; see `tan.core.jlink_probe`.
    probe_serial: str | None = None
    probe_usb_path: str | None = None
    #: `--no-device-config` (tan-cli#1322): sign an app-only ATOC with no `DEVICE`
    #: entry. Default `False` -- the DEVICE entry is part of every auto-signed ATOC.
    no_device_config: bool = False
    #: The project (application) directory -- one of the two places a manifest-named
    #: `setools_device_config` may live (tan-cli#1344).
    project_dir: str | None = None
    #: `--ram` / `--ram-console` / `--wait` (tan-cli#1313): AEN Flow C, a RAM-run that
    #: never writes MRAM -- see `tan.commands.flash_ram`.
    ram: bool = False
    ram_console: bool = False
    ram_wait: float = 1.5
    #: tan-cli#1643: a `--ram-console` that ends `RESULT FAIL` fails the entry. Off only for
    #: `tan model run --device`, which reads the console verdict itself.
    ram_result_gate: bool = True
    #: `--watch` specs (tan-cli#1436), raw; parsed and refused in `flash_ram`.
    ram_watch: tuple[str, ...] = ()
    #: `--raw <file>@<addr>` specs (tan-cli#1446), raw; parsed and refused in `flash_raw`.
    raw: tuple[str, ...] = ()
    #: `--assume-he` (tan-cli#1354): proceed when the attached-core check cannot confirm
    #: the M55-HE (ambiguous/unreadable ITCM). A documented risk, never the default.
    assume_he: bool = False
    #: `--readback` (tan-cli#1321): after a Flow D write, re-read every written
    #: region in a FRESH J-Link session and compare sha256.
    readback: bool = False
    #: `--no-reset` (tan-cli#1445): Flow D sends no reset/run commands after the write.
    no_reset: bool = False
    #: `--target-host` / `--partition` (tan-cli#1314): the `linux_mtd` backend's ssh host
    #: override and the partition the operator expects (must agree with the manifest).
    target_host: str | None = None
    target_partition: str | None = None
    #: `--jlink PATH` (tan-cli#1336): the explicit J-Link binary, a CLI input.
    jlink_path: str | None = None
    #: Read-only J-Link enumeration, injectable so tests never touch real USB.
    #: `None` resolves to the module's `enumerate_jlinks` at call time.
    enumerate_probes: Callable[[], Any] | None = None
    #: tan-cli#1509: manifest `alif_mram_jlink` slices a lone ATOC write leaves out.
    left_out_slices: tuple[str, ...] = ()
    #: tan-cli#1712: `(entry, why)` for each entry that stops the run (`flash_write_guard`).
    stopped_by: list[tuple[str, str]] = field(default_factory=list)


def _flow_d_probe_selection(
    flash_args: Any, ctx: _Context
) -> tuple[Any, ProbeSelection | None, Any]:
    """tan-cli#1312: resolve which J-Link a Flow D entry will use, BEFORE
    anything (SETOOLS sign, preflight, write) happens. Returns the `flash_args`
    to carry on with (the selected serial substituted for `jlink_serial`), the
    selection, and the enumeration snapshot the spawn-time TOCTOU check compares
    against. `(flash_args, None, None)` when `flash_args` is not a mapping
    (shape validation reports that)."""
    if not isinstance(flash_args, dict):
        return flash_args, None, None
    try:
        manifest_serial = fa_str_checked(flash_args, "jlink_serial", False)
        if manifest_serial is not None:
            validate_identifier(
                manifest_serial, "jlink_serial", destination=_JLINK_SERIAL_DESTINATION
            )
    except FlashPlanError:
        return flash_args, None, None  # the shape check reports the malformed key
    if ctx.probe_serial is not None:
        try:
            validate_identifier(
                ctx.probe_serial, "--probe-serial", destination=_JLINK_SERIAL_DESTINATION
            )
        except FlashPlanError as err:
            return flash_args, ProbeSelection(
                None, None, "cli-serial", None,
                refusal_code=CODE_NOT_FOUND, refusal=str(err),
            ), None
    try:
        probes = (ctx.enumerate_probes or enumerate_jlinks)()
    except ProbeEnumerationError as err:
        return flash_args, ProbeSelection(
            None, ctx.probe_usb_path, "unpinned", None,
            refusal_code=CODE_NOT_FOUND,
            refusal=(
                f"cannot read the USB device tree reliably ({err}); refusing rather than "
                "guessing which J-Link is attached."
            ),
        ), None
    selection = resolve_probe_selection(
        probes,
        cli_serial=ctx.probe_serial,
        cli_usb_path=ctx.probe_usb_path,
        manifest_serial=manifest_serial,
    )
    if selection.refusal_code is None and selection.serial is not None:
        if selection.serial != manifest_serial:
            flash_args = {**flash_args, "jlink_serial": selection.serial}
    return flash_args, selection, probe_set(probes)


def _probe_echo(selection: ProbeSelection | None, ctx: _Context) -> dict[str, Any] | None:
    """The envelope's `probe` echo -- `None` (key absent) only when no selector
    was given and an enumerable host showed no J-Link, preserving the pre-#1312
    shape there."""
    if selection is None:
        return None
    given = ctx.probe_serial is not None or ctx.probe_usb_path is not None
    if not given and selection.visible == 0 and selection.refusal_code is None:
        return None
    out = selection.as_dict()
    out["sysfsRoot"] = SYSFS_USB_DEVICES if ctx.enumerate_probes is None else "injected"
    return out


@dataclass
class _ProbeGuard:
    """What the spawn-time probe verification needs (tan-cli#1312). Mutable on
    purpose: `tripped` carries the refusal text back to the call site that must
    report it as `flash.probe-ambiguous`, and `echo` is the entry's `probe`
    dict, annotated once a verification passes."""

    selection: ProbeSelection
    snapshot: Any
    enumerate_probes: Callable[[], Any] | None
    echo: dict[str, Any] | None
    tripped: str | None = None
    #: `ambiguous` or `verify-failed` -- which `flash.probe-*` code `tripped` is.
    tripped_code: str | None = None
    #: A verification just passed and nothing has run since -- the DPIDR
    #: preflight may reuse it instead of listing the emulators a second time.
    fresh: bool = False
    #: Temp-file prefix for the guard's own `ShowEmuList` script (`tan probe`: `tan-probe-`).
    script_prefix: str | None = None
    #: How the J-Link binary was found (`resolve_jlink().source`), for the
    #: `--probe-usb-path` hint in an ambiguous verdict. `None` where unknown.
    jlink_source: str | None = None
    #: When a list, each `ShowEmuList` spawn's `(script, outcome)` is appended for the
    #: caller's transcript (`tan probe`, tan-cli#1606). `None`: not recorded.
    listings: list | None = None
    #: Called when a listing runs into the time limit (tan-cli#1712).
    on_time_limit: Callable[[], None] | None = None

    def env(self) -> dict[str, str] | None:
        """`TAN_PROBE_USB_PATH`, for a wrapper to cross-check its mask."""
        usb_path = self.selection.usb_path
        return {USB_PATH_ENV: usb_path} if usb_path else None


def _probe_guard_refusal(
    guard: _ProbeGuard,
    program: str,
    venv_bin: Path | None,
    workspace: str | None,
    *,
    reuse_fresh: bool = False,
) -> str | None:
    """Immediately before a JLinkExe spawn: re-enumerate (TOCTOU) and run the
    SAME JLinkExe read-only (`ShowEmuList`, same env, stdin closed) -- the run
    must succeed and exactly one emulator must carry the selected serial, bound
    to the selected USB path when the serial is shared. `None` to proceed;
    else the refusal, with its `flash.probe-*` code in `guard.tripped_code`."""
    if reuse_fresh and guard.fresh:
        guard.fresh = False  # the pre-sign gate passed a moment ago; nothing ran since
        return None
    guard.fresh = False
    guard.tripped = guard.tripped_code = None
    code, msg, isolation = _guard_verdict(guard, program, venv_bin, workspace)
    if code is None:
        if guard.echo is not None and isolation is not None:
            guard.echo["isolation"] = isolation
        return None
    guard.tripped, guard.tripped_code = msg, code
    return msg


def _guard_verdict(
    guard: _ProbeGuard, program: str, venv_bin: Path | None, workspace: str | None
) -> tuple[str | None, str | None, str | None]:
    try:
        drift = snapshot_drift(guard.snapshot, (guard.enumerate_probes or enumerate_jlinks)())
    except ProbeEnumerationError as err:
        return CODE_VERIFY_FAILED, f"cannot read the USB device tree reliably ({err}); refusing to write.", None
    if drift is not None:
        return CODE_VERIFY_FAILED, drift, None
    if is_rust_absolute(program):
        # tan-cli#1336: the run's trusted J-Link, used verbatim -- no venv rewrite.
        spawned, on_path_bin, resolved, unresolved = [program], None, [program], None
    else:
        spawned = _programs_resolved_in_venv([program], venv_bin)
        on_path_bin = venv_bin if spawned != [program] else None
        resolved, unresolved = resolve_program_positions(spawned, _resolution_env(on_path_bin))
    if unresolved is not None:
        return (
            CODE_VERIFY_FAILED,
            f"the J-Link binary `{unresolved}` could not be resolved to verify the "
            "selected probe; refusing to write.",
            None,
        )
    extra = {"extra_env": guard.env()} if guard.env() else {}
    if guard.script_prefix:
        extra["script_prefix"] = guard.script_prefix
    outcome = _spawn_jlink(
        [spawned[0], "-NoGui", "1", "-CommanderScript"], "ShowEmuList\nexit\n", True,
        _PREFLIGHT_TIMEOUT_S, on_path_bin, workspace, resolved[0], no_stdin=True, **extra,
    )
    if guard.listings is not None:
        guard.listings.append(("ShowEmuList\nexit\n", outcome))
    if outcome.timed_out and guard.on_time_limit is not None:
        guard.on_time_limit()
    if not outcome.success or outcome.returncode != 0:
        tail = (outcome.stderr.strip() or outcome.stdout.strip())[-300:]
        return (
            CODE_VERIFY_FAILED,
            f"the read-only J-Link listing did not complete cleanly (rc "
            f"{outcome.returncode}: {tail or 'no output'}); a partial listing proves "
            "nothing about which probe would be opened. This J-Link session was not started.",
            None,
        )
    code, msg, isolation = verify_listing(
        guard.selection.serial, guard.selection.usb_path, guard.selection.candidates,
        f"{outcome.stdout}\n{outcome.stderr}",
    )
    return code, _usb_path_hint(code, msg, guard, program), isolation


def _usb_path_hint(code: str | None, msg: str | None, guard: _ProbeGuard, program: str) -> str | None:
    """tan-cli#1591: the operator already passed --probe-usb-path, so an ambiguous
    verdict also says which J-Link tan ran and what the option needs."""
    if code != CODE_AMBIGUOUS or guard.selection.usb_path is None:
        return msg
    origin = f" ({guard.jlink_source})" if guard.jlink_source else ""
    return (
        f"{msg} tan resolved the J-Link binary `{program}`{origin}, which did not "
        f"attest isolation to {guard.selection.usb_path}: --probe-usb-path needs a "
        "masking wrapper first on PATH (or passed as --jlink) that hides the other "
        "probes and prints TAN_PROBE_ISOLATED_USB_PATH."
    )


_NO_TRUSTED_JLINK = JLINK_SENTENCES[JlinkCause.JLINK_MISSING]


def _no_jlink_message(
    jlink_path: str | None, project_dir: str | None = None, *, origin: str = "--jlink"
) -> str:
    """Why `resolve_jlink(jlink_path)` found nothing: the named binary is a JDK's `jlink`
    (tan-cli#1694; `origin` is where the name came from), or there is no trusted J-Link at
    all, with the `JLink.exe` tan skipped on PATH, if any."""
    refusal = explicit_jdk_refusal(jlink_path, origin=origin)
    note = skipped_note(jlink_path, project_dir=project_dir)
    return refusal or f"{_NO_TRUSTED_JLINK} {note}".rstrip()


def _jlink_program(venv_bin: Path | None, jlink_exe: str | None = None) -> str:
    """The binary `plan_alif_mram_jlink` will pick: its own first-available
    pick over the same `_JLINK_BINARIES` and the same PATH-or-venv test."""
    return jlink_exe or _JLINK_BINARIES[0]


def _probe_selector_unsupported(
    targets: list[FlashTarget], ctx: _Context
) -> list[tuple[_Entry, str]]:
    """tan-cli#1312: `--probe-serial` / `--probe-usb-path` only mean something to
    Flow D. An entry that would flash through any other method (`west flash`
    picks its own probe) is refused, for the WHOLE run and before any write,
    rather than silently ignoring a selector the operator relied on."""
    if ctx.probe_serial is None and ctx.probe_usb_path is None:
        return []
    out: list[tuple[_Entry, str]] = []
    for t in targets:
        if not t.flash_method or flash_args_has_tbd(t.flash_args):
            continue
        if helper_flash_gate(t, recovery_armed=ctx.recover, helper_filter=ctx.helper_filter):
            continue
        method = select_flash_method(t) or t.flash_method
        if method == FLOW_D_METHOD:
            continue
        msg = (
            f"{t.kind} '{t.id}' flashes via {method}, which does not honour "
            "--probe-serial / --probe-usb-path (only alif_mram_jlink does); refusing "
            "the whole run before any write rather than ignoring the selector."
        )
        out.append((_Entry(t.kind, t.id, method, "failed", 1, msg), msg))
    return out


def _west_cwd(ctx: _Context) -> str:
    """The cwd every flasher is spawned in: the west topdir when one
    resolved, else this process's own (`_spawn`'s `cwd=None`)."""
    return ctx.workspace if ctx.workspace is not None else os.getcwd()


def _west_candidates(targets: list[FlashTarget], ctx: _Context):
    """`(method, id, flash_args, artefact_path)` for every target that
    `_flash_entry` would dispatch to `zephyr_west_flash` -- resolved the same
    way it does, so the `--replace-atoc` count matches what would run."""
    for target in targets:
        if helper_flash_gate(target, recovery_armed=ctx.recover, helper_filter=ctx.helper_filter):
            continue
        method = select_flash_method(target) if target.flash_method else None
        artefact = target.output_artefact or target.firmware_path or ""
        if method != WEST_FLASH or not artefact or is_pending(artefact):
            continue
        yield (
            method,
            target.id,
            absolutise_build_dir(target.flash_args, _west_cwd(ctx)),
            resolve_artefact_path(artefact, ctx.build_root, ctx.sdk_root, _is_file),
        )


def _recovery_armed_for(target: FlashTarget, ctx: _Context) -> bool:
    """Did this target reach dispatch as an armed recovery flash?

    The same three-part condition `helper_flash_gate` lets through, stated once
    here so the `_Entry` flag and the gate cannot drift apart: the preset must
    declare `recovery_only`, the operator must have passed `--recover`, and the
    run must be narrowed to this entry by name."""
    return (
        (target.flash_policy or "").strip() == FLASH_POLICY_RECOVERY_ONLY
        and ctx.recover
        and ctx.helper_filter == target.id
    )


def _resolve_flow_d_atoc_address(flash_args: Any, build_root: str, sdk_root: str) -> Any:
    """Fill in `flash_args.atoc_address` from the `app-gen-toc` build report
    (`flash_args.atoc_map`, an `app-package-map.txt` path) when the manifest
    does not already carry one.

    **The ATOC address is a BUILD-TIME output, not a plan-time metadata fact.**
    `app-gen-toc` writes it fresh at signing time and the runbook says outright
    it shifts per build/config, so nothing under `metadata/**` can express it
    -- an earlier design here assumed it lived in metadata, which was wrong.
    Every bench script reads it the same way
    (`awk '/APP Package Start Address:/{print $NF}' app-package-map.txt |
    tail -1`); see `flash_plan.parse_atoc_start_address` for the byte-identical
    parse. This is the ONE place in `tan flash` that reads a file `plan_*`
    itself never touches -- kept here, not in `flash_plan`, because the module
    docstring is explicit that plan-building stays pure/no-IO.

    Leaves `flash_args` UNCHANGED -- and therefore lets `plan_alif_mram_jlink`
    raise its own, single required-field refusal -- whenever: `atoc_address` is
    already present (an explicit manifest value always wins over a parsed one),
    `atoc_map` is absent, or the map path does not resolve to a real file yet
    (the ordinary "signing has not run" case -- there is nothing to read, so
    `plan_alif_mram_jlink`'s own refusal is the right one).

    Raises `FlashPlanError`, naming the resolved path, when `atoc_map` WAS
    supplied and resolves to a real file but the file itself cannot be used --
    unreadable, or missing the `APP Package Start Address:` marker. Those are
    not "no map yet"; they are "found your map and could not get an address out
    of it", and falling through to `plan_alif_mram_jlink`'s generic
    "flash_args.atoc_address / flash_args.atoc are both required" refusal there
    would tell the user to redo a step they already did.
    """
    try:
        if fa_str_checked(flash_args, "atoc_address", True) is not None:
            return flash_args
    except FlashPlanError:
        return flash_args  # let plan_alif_mram_jlink raise the real refusal
    atoc_map = fa_str(flash_args, "atoc_map")
    if atoc_map is None:
        return flash_args
    map_path = resolve_artefact_path(atoc_map, build_root, sdk_root, _is_file)
    if not _is_file(map_path):
        return flash_args
    try:
        text = _read(map_path)
    except OSError as err:
        raise FlashPlanError(
            f"flash_args.atoc_map resolved to {map_path} but it could not be read "
            f"({err}) -- pass a readable app-package-map.txt, or set "
            "flash_args.atoc_address explicitly."
        ) from err
    address = parse_atoc_start_address(text)
    if address is None:
        raise FlashPlanError(
            f"flash_args.atoc_map resolved to {map_path}, but no 'APP Package "
            "Start Address:' line was found in it -- re-run the SETOOLS "
            "app-gen-toc step so the report is current, or set "
            "flash_args.atoc_address explicitly."
        )
    merged = dict(flash_args)
    merged["atoc_address"] = address
    return merged


def _resolve_flow_d_atoc_path(flash_args: Any, build_root: str, sdk_root: str) -> Any:
    """Resolve `flash_args.atoc` to an absolute path before it reaches
    `plan_alif_mram_jlink`, the same way `atoc_map` (above) and the entry's
    own `output_artefact` (`_flash_entry`, before `FlashInputs` is built)
    already are.

    **tan-cli#289 follow-up.** `atoc` was the one MRAM-write input
    `plan_alif_mram_jlink` read straight off `flash_args` with no resolution
    at all (`fa_str(fa, "atoc")`) -- it goes verbatim into the J-Link
    Commander script's `loadbin`/`verifybin` lines. #289 set the flash
    child's `cwd` to the west workspace topdir (`_run` -> `west_workspace_dir`
    -> `_Context.workspace`), which silently moved every OTHER relative
    input's resolution base off the tan process's own cwd; `atoc` alone kept
    resolving (at the OS level, at spawn time) against whatever that topdir
    happens to be, not `build_root`. This repo's own fixtures spell it as a
    relative `atoc: atoc.bin` in several places, and nothing in `docs/`
    tells an author it must be absolute -- so a relative `atoc` now risks
    writing a stale/foreign file to MRAM, or failing with a confusing
    not-found, purely because the west topdir differs from the build root.
    Resolving it here, at plan time and anchored on `build_root`/`sdk_root`
    exactly like `atoc_map`, removes the ambiguity outright.

    A missing/non-string `atoc` is left untouched: `fa_str` already reads
    that as `None`, and `plan_alif_mram_jlink` raises its own, clearer
    "flash_args.atoc ... required" refusal for it -- this must not turn that
    into a resolved `<build_root>/None` string.
    """
    atoc = fa_str(flash_args, "atoc")
    if atoc is None:
        return flash_args
    merged = dict(flash_args)
    merged["atoc"] = resolve_artefact_path(atoc, build_root, sdk_root, _is_file)
    return merged


def _resolve_flow_d_atoc_via_setools(
    flash_args: Any,
    shape: FlowDShape,
    ctx: _Context,
    entry_id: str,
    confirm: bool,
    *,
    stack: contextlib.ExitStack | None = None,
    report: dict[str, Any] | None = None,
    extras: Sequence[tuple[str, FlowDShape]] = (),
) -> tuple[Any, str | None]:
    """tan-cli#353's remaining half: when Flow D still has no `atoc`/
    `atoc_address` after the explicit-value and `atoc_map` resolutions above
    (`_resolve_flow_d_atoc_address`/`_resolve_flow_d_atoc_path`), sign one via
    SETOOLS instead of handing `plan_alif_mram_jlink`'s bare "both required"
    refusal to a customer who has never heard of `app-gen-toc`. Measured on
    real silicon (e1m-aen-evk-01, E8 AE822): that refusal is exactly what a
    fresh AEN801 manifest hits today, since alp-sdk's own emit carries only
    `flash_args.jlink_flash_device`.

    `shape` is `validate_flow_d_shape`'s result -- the caller (`_flash_entry`,
    tan-cli#366/#367) validates + resolves it BEFORE this function ever runs,
    so `shape.artefact` is ALREADY the raw `.bin` to hand `app-gen-toc`.

    **tan-cli#1325: the sign runs in a private scratch overlay of the SETOOLS
    install** (`tan.core.setools_scratch`), so it is side-effect-free on the
    customer's shared install and is done under `--dry-run` and an unconfirmed run
    too -- which is what lets the preview show the real ATOC placement
    (tan-cli#1318). It used to be skipped there (tan-cli#487, defect 5) precisely
    because it wrote `build/` in the shared install; that hazard no longer exists.
    **The trust boundary (tan-cli#1343/#1344):** only a SETOOLS install the OPERATOR
    named (`--setools-dir` / `$SETOOLS_DIR`) is ever executed. One named only by
    `flash_args.setools_dir` in the manifest (which a checkout controls) is never run:
    a preview skips the sign (`signSkipped`, `flash.preview-sign-skipped`) and a
    confirmed write raises `SetoolsUntrustedSourceError`
    (`flash.setools-untrusted-source`).
    The scratch tree is registered on `stack` for removal when the entry ends
    (J-Link reads the ATOC out of it), and described in `report["setools"]`
    (`dir`, `source`, `scratch`, `scratchRemoved`). `stack=None` -- a direct
    call -- leaves the scratch tree for the caller.

    Returns `(flash_args, note)`. `note` is `None` only on the path that never
    touched SETOOLS at all -- an already-resolved no-op (an explicit `atoc`/
    `atoc_map`, or `atoc_address` already present). Otherwise `flash_args`
    carries the scratch `atoc`/`atoc_address` and `note` names the SETOOLS
    install and scratch path.

    Raises `FlashPlanError` for: SETOOLS unresolved, resolved but not a real
    install, no `flash_args.slot0_load_address` to give `app-gen-toc` as its
    `mramAddress`, or the sign step itself failing -- the caller's existing
    `except FlashPlanError` arm reports it as the entry's `flash.entry-failed`
    message.

    **Only when the manifest points at NOTHING signing-related at all.** A
    customer who already supplied an explicit `atoc` (a blob they signed
    themselves) or `atoc_map` (pointing at their own `app-gen-toc` run) gets
    NONE of this -- `plan_alif_mram_jlink`'s own precise refusal is the right
    one for a path that did not fully resolve, not a fresh sign silently
    overriding what they already pointed tan at.
    """
    if fa_str(flash_args, "atoc") is not None or fa_str(flash_args, "atoc_map") is not None:
        return flash_args, None
    if fa_str_checked(flash_args, "atoc_address", True) is not None:
        return flash_args, None

    setools = resolve_setools_dir(flash_args, os.environ, ctx.setools_dir)
    if setools is None:
        raise FlashPlanError(
            unresolved_message(ctx.sku, fa_str(flash_args, "jlink_flash_device"))
        )
    app_gen_toc = find_app_gen_toc(setools.path)
    if app_gen_toc is None:
        raise FlashPlanError(missing_tool_message(setools))

    # `mramAddress` -- app-gen-toc's own placement for the app itself, distinct
    # from `atoc_address` (the SIGNED PACKAGE's placement, derived below from
    # its own build report). tan has no source for it besides this already-
    # documented Flow D key (`plan_alif_mram_jlink`'s optional
    # `slot0_load_address`, already extracted into `shape.app_address`) --
    # there is nothing to guess it from, so a manifest that omits it refuses
    # here rather than falling through to a confusing generic message.
    if shape.app_address is None:
        raise FlashPlanError(
            f"{FLOW_D_METHOD}: flash_args.slot0_load_address is required to auto-sign "
            "via SETOOLS (it becomes app-gen-toc's mramAddress) -- supply the app's "
            "real MRAM slot0 address, or sign by hand and set flash_args.atoc / "
            "flash_args.atoc_address yourself."
        )

    if not setools.operator_supplied and not (ctx.dry_run or not confirm):
        # tan-cli#1344: a CONFIRMED write does not execute a SETOOLS the project alone
        # named either -- the operator armed the write, not that binary.
        raise SetoolsUntrustedSourceError(untrusted_install_message(setools))
    if (ctx.dry_run or not confirm) and not setools.operator_supplied:
        # tan-cli#1343 review: a PREVIEW must not execute a binary the PROJECT picked.
        # `flash_args.setools_dir` lives in the manifest, which a checkout controls, so
        # app-gen-toc is only run for a preview when the operator named the install
        # (`--setools-dir` / `$SETOOLS_DIR`). A confirmed write does NOT sign with a
        # manifest-only install either: it was refused just above (tan-cli#1344).
        if report is not None:
            report["setools"] = {
                "dir": setools.path, "source": setools.source, "signSkipped": True,
            }
        return flash_args, (
            f"ATOC placement not computed; pass --setools-dir (or set SETOOLS_DIR) to "
            f"preview it -- the SETOOLS install here ({setools.path}) comes only from "
            "flash_args.setools_dir in the manifest, and a preview does not run a tool "
            "the project chose"
        )

    # tan-cli#1509: a co-slice with no slot0 address cannot be named in the ATOC.
    missing = next((i for i, sh in extras if sh.app_address is None), None)
    if missing is not None:
        raise FlashPlanError(
            f"{FLOW_D_METHOD}: flash_args.slot0_load_address is required for slice "
            f"'{missing}' to be signed into the same ATOC as '{entry_id}' (it becomes "
            "app-gen-toc's mramAddress)."
        )

    # tan-cli#1322: the DEVICE entry is part of the ATOC unless the operator opted
    # out. Resolved BEFORE the sign so a missing config refuses without spawning.
    device = None
    if not ctx.no_device_config:
        explicit = fa_str_checked(flash_args, "setools_device_config", False)
        if explicit is not None:
            explicit = resolve_artefact_path(explicit, ctx.build_root, ctx.sdk_root, _is_file)
            check_device_config_location(explicit, setools.path, ctx.project_dir)
        device = resolve_device_config(explicit, setools.path, entry_id=entry_id)

    block: dict[str, Any] = {
        "dir": setools.path,
        "source": setools.source,
        "scratch": None,
        "scratchRemoved": False,
        "deviceConfig": (
            {
                "included": True, "path": device.path, "source": device.source,
                "metadataDevice": device.metadata_device,
                "stock": device.source.startswith("the stock"),
            }
            if device is not None
            else {"included": False, "optOut": "--no-device-config"}
        ),
    }
    if device is not None:
        warning = family_mismatch(device.metadata_device, fa_str(flash_args, "jlink_flash_device"))
        if warning:
            block["deviceConfig"]["warning"] = warning
    if report is not None:
        report["setools"] = block

    def _on_scratch(path: str) -> None:
        # Registered BEFORE app-gen-toc runs (an interrupt mid-sign must not leak it).
        block["scratch"] = path
        if stack is not None:
            _register_scratch(stack, report if report is not None else {}, path)

    signed = sign_slot0(
        setools.path, app_gen_toc, shape.artefact, entry_id, shape.app_address,
        device_config=device, on_scratch=_on_scratch,
        extra_slices=[(i, sh.artefact, sh.app_address) for i, sh in extras],
    )
    if signed.shared_touched:
        block["sharedInstallTouched"] = list(signed.shared_touched)
    if report is not None:
        report["atoc"] = {
            "address": signed.atoc_address,
            "size": signed.atoc_size,
            "entries": [
                {"name": n, "objAddress": a} for n, a in signed.report.entries
            ],
        }
    merged = dict(flash_args)
    merged["atoc"] = signed.atoc_path
    merged["atoc_address"] = signed.atoc_address
    return merged, (
        f"signed {shape.artefact} with SETOOLS at {setools.path} (via "
        f"{setools.source}) in scratch copy {signed.scratch_dir} -> "
        f"{signed.atoc_path} @ {signed.atoc_address}"
    )


def _entry_head(kind: str, entry_id: str, method: str, declared: str | None) -> str:
    """`flash: slice 'm55_he' -> alif_mram_jlink (manifest declares
    zephyr_west_flash)` -- the resolved transport, plus the declared one when
    tan-cli#1320's Flow D selection upgraded it."""
    head = f"flash: {kind} '{entry_id}' -> {method}"
    if declared and declared != method:
        head += f" (manifest declares {declared})"
    return head


def _untrusted_setools_refusal(flash_args: Any, ctx: _Context) -> str | None:
    """The `flash.setools-untrusted-source` message when this entry would sign with a
    SETOOLS install only the manifest named on a CONFIRMED write, else `None`. Decided
    from the manifest and the operator's inputs alone (no spawn), so the caller can run
    it before the first J-Link process."""
    try:
        if (
            fa_str(flash_args, "atoc") is not None
            or fa_str(flash_args, "atoc_map") is not None
            or fa_str_checked(flash_args, "atoc_address", True) is not None
        ):
            return None  # nothing to sign
        confirm = ctx.force_confirm or bool(fa_bool_checked(flash_args, "confirm"))
    except FlashPlanError:
        return None  # a malformed value is reported by the shape checks
    if ctx.dry_run or not confirm:
        return None  # a preview skips the sign instead
    setools = resolve_setools_dir(flash_args, os.environ, ctx.setools_dir)
    if setools is None or setools.operator_supplied:
        return None
    return untrusted_install_message(setools)


def _flash_entry(
    target: FlashTarget,
    ctx: _Context,
    *,
    yocto_wic_stat: Callable[[str], os.stat_result] = os.stat,
    earlier_sections: Mapping[str, str] | None = None,
) -> tuple[int, _Entry, list[str]]:
    """Dispatch + run one target. Returns `(rc, entry, text-lines)`.

    tan-cli#1325: a Flow D SETOOLS sign runs in a private scratch overlay that
    must outlive the sign (J-Link reads the ATOC from it) and not outlive the
    entry. This wrapper owns that lifetime -- every return path of the body
    below, a raise included, removes the scratch tree -- and stamps the
    envelope's `setools.scratchRemoved` once it is gone.
    """
    report: dict[str, Any] = {}
    with contextlib.ExitStack() as scratch_stack:
        return _flash_entry_body(
            target, ctx, scratch_stack, report, yocto_wic_stat=yocto_wic_stat,
            earlier_sections=earlier_sections,
        )


def _register_scratch(
    stack: contextlib.ExitStack, report: dict[str, Any], scratch_dir: str
) -> None:
    """Tie `scratch_dir`'s removal to `stack` and record the outcome in the
    envelope's `setools` block when it happens."""

    def _remove() -> None:
        removed = cleanup_scratch(scratch_dir)
        block = report.get("setools")
        if isinstance(block, dict):
            block["scratchRemoved"] = removed

    stack.callback(_remove)


def _flash_entry_body(
    target: FlashTarget,
    ctx: _Context,
    scratch_stack: contextlib.ExitStack,
    report: dict[str, Any],
    *,
    yocto_wic_stat: Callable[[str], os.stat_result] = os.stat,
    earlier_sections: Mapping[str, str] | None = None,
) -> tuple[int, _Entry, list[str]]:
    """The body of [`_flash_entry`].

    `yocto_wic_stat` is the write-time block-device gate's `stat_fn`
    (`_yocto_wic_block_device_refusal`'s own parameter), threaded through
    here -- not called from anywhere else in this function -- purely so a
    test can reach the REAL dispatch path with an injected mode, exactly the
    way that helper's own direct-call tests already fake `st_mode`, without
    needing a literal `/dev/`-rooted regular file to exist on disk (`/dev/shm`
    is Linux-only tmpfs; neither macOS nor Windows have anywhere writable
    under a path lexically starting with `/dev/`, and `plan_yocto_wic`'s own
    `must start with /dev/` refusal -- oracle-pinned wording, see that
    function -- means the target STRING has to start with `/dev/` regardless
    of host, even though nothing here actually touches a real device). The
    real dispatch default (`os.stat`) is unchanged for every existing caller."""
    kind, entry_id = target.kind, target.id
    co_ids = tuple(c.id for c in target.co_slices)
    lines: list[str] = []

    # A `recovery_only` entry reaches dispatch ONLY when the operator both named
    # it and armed `--recover` -- exactly the condition `helper_flash_gate` lets
    # through, computed here so every `_Entry` this function builds carries the
    # flag. Set from here rather than at the write itself so the advisory rides
    # along even when the entry later skips or fails for an unrelated reason:
    # the fact worth reporting is that a recovery write was AUTHORISED, not that
    # one completed. False on every policy-declined path by construction.
    recovery = _recovery_armed_for(target, ctx)
    # tan-cli#1312: set by the Flow D selection below, read by `entry` so every
    # `_Entry` built after it carries the `probe` echo.
    probe_echo: dict[str, Any] | None = None
    probe_note = ""
    probe_guard: _ProbeGuard | None = None
    # tan-cli#1321: what the read-only DPIDR preflight read, for the `jlink` block.
    preflight_facts: dict[str, Any] = {}
    flow_d_writes: list[dict[str, Any]] = []
    flow_d_ranges: list[tuple[int, int]] = []
    flow_d_uptime: UptimeProbe | None = None
    # tan-cli#1509: the other slices signed into this entry's single ATOC.
    extras: list[tuple[str, FlowDShape]] = []

    def entry(
        method: str | None,
        status: str,
        rc: int,
        message: str,
        *,
        preflight_unarmed: bool = False,
        atoc_unacknowledged: bool = False,
        atoc_guard_refused: bool = False,
        runner_setup_noise: tuple[str, ...] = (),
        atoc_sections_written: tuple[str, ...] = (),
        probe_refusal: str | None = None,
        issue_code: str | None = None,
        reset_unconfirmed: bool = False,
        preview_sign_skipped: bool = False,
    ) -> _Entry:
        return _Entry(
            kind=kind, id=entry_id, method=method, status=status, rc=rc, message=message,
            preflight_unarmed=preflight_unarmed, recovery_armed=recovery,
            atoc_unacknowledged=atoc_unacknowledged, atoc_guard_refused=atoc_guard_refused,
            runner_setup_noise=runner_setup_noise,
            atoc_warning=guard.warning, atoc_warning_kind=guard.warning_kind,
            atoc_sections_written=atoc_sections_written,
            probe=probe_echo, probe_refusal=probe_refusal,
            method_declared=(
                target.flash_method
                if method and target.flash_method and target.flash_method != method
                else None
            ),
            extra=report,
            issue_code=issue_code,
            reset_unconfirmed=reset_unconfirmed,
            preview_sign_skipped=preview_sign_skipped,
            device_config_warning=report.get("setools", {}).get("deviceConfig", {}).get("warning"),
            device_config_is_stock=bool(
                report.get("setools", {}).get("deviceConfig", {}).get("stock")
            ),
        )

    # tan-cli#1267: decided once the method and artefact are known (below);
    # every entry returned before that carries no guard disclosure.
    guard = ReplaceAtocDecision()
    guard_build_dir = ""

    # tan-cli#611, THE HOIST. WHO may flash this entry is decided BEFORE
    # anything about HOW, so a helper the SoM preset declares non-customer is
    # declined whether or not it also carries a `flash_method`. Previously the
    # only such declaration (`update_channel`) was consulted exclusively inside
    # the `if not raw_method:` guard below -- so an entry declaring both had its
    # declaration silently dropped and was flashed like any other target, which
    # is worse than carrying no declaration at all.
    #
    # `entry(None, ...)`: the method is deliberately NOT reported for a policy
    # decline. `as_dict()` omits a `None` method entirely, matching the shape
    # the `update_channel` skip below has always emitted -- an entry nobody was
    # allowed to flash should not advertise the transport it would have used.
    policy_skip = helper_flash_gate(
        target, recovery_armed=ctx.recover, helper_filter=ctx.helper_filter
    )
    if policy_skip is not None:
        lines.append(policy_skip)
        return -1, entry(None, "skipped", -1, policy_skip), lines

    # No flash_method -> silent skip. A helper carrying `update_channel` instead
    # (the AEN cc3501e_otp, programmed over the bridge SPI) gets a clearer reason
    # than the generic one: it was never meant to be a customer flash target at
    # all, not just one whose wiring is unfinished.
    raw_method = target.flash_method or ""
    if not raw_method:
        channel = target.update_channel or ""
        if channel:
            msg = (
                f"flash: {kind} '{entry_id}' is Alp-OTA-updated (update_channel: "
                f"{channel}), not a customer flash target; skipping"
            )
        else:
            msg = f"flash: {kind} '{entry_id}' has no flash_method; skipping"
        lines.append(msg)
        return -1, entry(None, "skipped", -1, msg), lines

    # tan-cli#1370: `none` is the reserved "no flash recipe is known" method (a
    # plain `tan build --board` target no SoM preset names). The manifest schema
    # requires a flash_method on every slice, so this is how a slice says "skip
    # me" in a schema-valid way; same outcome as the no-flash_method skip above.
    if raw_method == NO_FLASH_METHOD:
        msg = (
            f"flash: {kind} '{entry_id}' has flash_method '{NO_FLASH_METHOD}' (no flash "
            "recipe is known for this board target); skipping"
        )
        lines.append(msg)
        return -1, entry(None, "skipped", -1, msg), lines

    # Flow D by default where the manifest armed it; Flow A otherwise. `method`
    # is what dispatches AND what the envelope reports, so a consumer can see
    # which transport actually ran. See `select_flash_method`.
    # The `or raw_method` tail is unreachable by construction (`raw_method` is
    # non-empty here, so `select_flash_method` cannot answer `None`) and is kept
    # only to keep the type honest without an `assert`, which `-O` strips.
    method = select_flash_method(target) or raw_method
    meta = backend_for(method)
    if meta is None:
        # tan-cli#732: `swd_probe` gets its own named refusal, not the generic
        # "no registered backend" one below -- a manifest reaching this line
        # with this exact method is either hand-authored against a doc that
        # predates the removal, or emitted by an alp-sdk checkout older than
        # alp-sdk#1439 (which stopped emitting `flash_method: swd_probe` on
        # every shipped preset). Either way the operator needs
        # the removal named and the actual replacement path pointed at, not
        # a bare "which has no registered backend" that reads like a typo.
        if method == _REMOVED_SWD_PROBE_METHOD:
            msg = (
                f"flash: {kind} '{entry_id}' declares flash_method '{method}', which "
                "tan-cli#732 removed -- this backend no longer exists. "
                "update_channel: alp_ota_spi_bridge is unchanged and still "
                "projected into this manifest when the preset declares it. tan has "
                "no built-in replacement for a LOCAL SWD write today -- see "
                "docs/setools.md."
            )
        elif method == RAM_RUN_ONLY_METHOD:
            # tan-cli#1350: an ITCM-linked image (board.yaml `diagnostics.link:
            # itcm`) is linked at 0x0; signing and writing it to MRAM slot0
            # would produce a broken image. Refuse, name the right command.
            msg = (
                f"flash: {kind} '{entry_id}' is linked for the M55-HE ITCM "
                "(board.yaml `diagnostics.link: itcm`) and cannot be written to MRAM -- "
                f"RAM-run it with `tan flash --ram --core {entry_id}`, or remove "
                "`diagnostics.link` and rebuild for a flash."
            )
        else:
            msg = (
                f"flash: {kind} '{entry_id}' uses flash_method '{method}' which has no "
                f"registered backend. Available: {registry_keys_debug()}"
            )
        lines.append(msg)
        return 1, entry(method, "failed", 1, msg), lines

    # A resolved backend with unresolved `flash_args` (the AEN801 cc3501e
    # helper's `mode: TBD, device: TBD`) is the SDK's documented pending
    # sentinel, not a flash failure: one helper whose args are not finalised must
    # never fail the whole run and block the resolved slices. Checked BEFORE
    # artefact resolution and dispatch so it skips cleanly under both `--dry-run`
    # and a real run.
    if flash_args_has_tbd(target.flash_args):
        msg = (
            f"flash: {kind} '{entry_id}' has an unresolved 'TBD' flash_arg (e.g. "
            "mode/device not finalised); skipping"
        )
        lines.append(msg)
        return -1, entry(method, "skipped", -1, msg), lines

    # The SIBLING of the check above, and the one #222 actually reports: an
    # `output_artefact`/`firmware_path` of `TBD` is not `flash_args`, so the
    # guard above never sees it -- and the emptiness guard below never fires,
    # because a `TBD` placeholder is the one thing that is not empty. It
    # therefore used to resolve to `<build_root>/TBD` and reach a real flasher:
    # a J-Link Commander script whose `loadfile` names it, `dd if=` it, `west
    # flash` a build dir derived from it. That is byte-for-byte the alp-sdk
    # `flash/mod.rs:307` sighting (`.filter(|s| !s.is_empty())`), one field over.
    #
    # FAILED, not skipped, and unlike the `flash_args` case above it fails under
    # `--dry-run` too. Three reasons, in order:
    #   * A dry run is the preview a bench trusts before arming a real write --
    #     reporting `ok` for a manifest that cannot possibly flash is the exact
    #     silent-success class this file guards everywhere else.
    #   * `flash_args: TBD` is a helper whose WIRING is unfinished, which must
    #     not block the resolved slices (hence its skip). An artefact of `TBD`
    #     is a target with no image at all -- there is nothing to program, and
    #     `""` in that same field already fails below.
    #   * `skipped` pushes no `issues[]` entry, so the extension would render a
    #     clean flash for a target that was never going to be written.
    # Ordered AFTER the `flash_args` check on purpose: the AEN801 `cc3501e_otp`
    # helper the issue reports carries BOTH, and it must keep skipping cleanly.
    pending = next(
        (v for v in (target.output_artefact, target.firmware_path) if is_pending(v)), None
    )
    if pending is not None:
        field = "output_artefact" if is_pending(target.output_artefact) else "firmware_path"
        msg = (
            f"flash: {kind} '{entry_id}' has {field}: '{pending}' -- the SDK's "
            "unresolved-placeholder sentinel, not a path. Refusing to resolve it "
            f"under the build root and flash '<build_root>/{pending.strip()}'. "
            "Build this target (or fill the field in) first."
        )
        lines.append(msg)
        return 1, entry(method, "failed", 1, msg), lines

    artefact = target.output_artefact or target.firmware_path or ""
    if not artefact:
        if not ctx.dry_run:
            msg = f"flash: {kind} '{entry_id}' has no output_artefact / firmware_path; can't flash."
            lines.append(msg)
            return 1, entry(method, "failed", 1, msg), lines
        artefact = f"<missing-artefact-for-{entry_id}>"
    artefact_path = resolve_artefact_path(artefact, ctx.build_root, ctx.sdk_root, _is_file)
    # tan-cli#1267: Flow A's whole-ATOC guard lives in alp-sdk's `alif_flash`
    # runner; tan decides here whether `--replace-atoc` reaches it, and
    # whether this entry's failure is checked against the runner's verdict.
    # Decided before the tool gate and the Flow D block, so a `--replace-atoc`
    # that does not apply is disclosed on every path either can return from.
    # A relative `flash_args.build_dir` is anchored on the cwd `west flash`
    # runs in (`_west_cwd`), so the argv and every guard file name one tree.
    entry_flash_args = (
        absolutise_build_dir(target.flash_args, _west_cwd(ctx))
        if method == WEST_FLASH
        else target.flash_args
    )
    guard, guard_build_dir = plan_atoc_guard(
        method, entry_id, entry_flash_args, artefact_path, ctx.sdk_root, ctx.replace_atoc
    )

    # tan-cli#289/#59: widen the required-tool gate (and every plan-builder's
    # own tool probe, below) with the resolved workspace venv -- a tool
    # counts as AVAILABLE when it is on PATH **or** provided by the venv,
    # never venv-only, so an explicit different tool the user put on PATH is
    # never treated as MISSING just because this widening exists.
    #
    # This governs only the go/no-go GATE. Which binary actually SPAWNS is a
    # separate, venv-preferring decision made later by
    # `_programs_resolved_in_venv`: a PATH tool IS rewritten to the venv's own
    # copy there whenever the venv provides one, PATH or no PATH -- matching
    # Rust's split between `tool_available` (PATH-or-venv) and
    # `programs_resolved_in_venv` (venv-preferring) at
    # `crates/tan-cli/src/commands/flash/mod.rs:521-546`. The port matches the
    # oracle; do not read the gate's PATH-or-venv rule as also governing argv[0].
    jlink_exe: str | None = None
    if method == FLOW_D_METHOD:
        # tan-cli#1336: resolved ONCE, from trusted locations only, and used by the
        # probe listing, the preflight, the write and the read-back alike.
        found = resolve_jlink(ctx.jlink_path, project_dir=ctx.project_dir)
        jlink_exe = found.path if found is not None else None
        report.setdefault("jlink", {}).update(
            {"binary": jlink_exe, "binarySource": found.source if found else None}
        )
        refusal = None if found or ctx.dry_run else explicit_jdk_refusal(ctx.jlink_path)
        if refusal is not None:
            # Also under --skip-missing-tools: the operator named the wrong program.
            message = f"flash: {kind} '{entry_id}' backend '{method}': {refusal}"
            lines.append(message)
            return 1, entry(method, "failed", 1, message), lines

        def available(tool: str) -> bool:
            if tool in _JLINK_BINARIES:
                return jlink_exe is not None
            return _tool_available(tool, ctx.venv_bin)
    else:
        available = functools.partial(_tool_available, venv_bin=ctx.venv_bin)
    gate = tool_gate(
        meta.requires, ctx.dry_run, ctx.skip_missing_tools, kind, entry_id, method,
        available,
    )
    if method == FLOW_D_METHOD and gate.outcome in (SKIP, FAIL):
        note = skipped_note(ctx.jlink_path, project_dir=ctx.project_dir)
        gate = replace(gate, message=f"{gate.message} {note}".rstrip())
    if gate.outcome == SKIP:
        lines.append(gate.message)
        return -1, entry(method, "skipped", -1, gate.message), lines
    if gate.outcome == FAIL:
        lines.append(gate.message)
        return 1, entry(method, "failed", 1, gate.message), lines

    # The absolutised `build_dir` only matters where the guard reads files under
    # it; an entry the guard does not cover keeps the manifest's own argv.
    flash_args = entry_flash_args if guard.guarded else target.flash_args
    if method == LINUX_MTD_METHOD:
        # tan-cli#1314: a multi-step ssh/scp deploy, not one argv; see flash_linux_mtd.
        from tan.commands.flash_linux_mtd import run_linux_mtd_entry

        lines.append(_entry_head(kind, entry_id, method, target.flash_method))
        return run_linux_mtd_entry(
            target, ctx, artefact_path=artefact_path, flash_args=flash_args,
            entry=entry, lines=lines, report=report,
        )
    # Set only on the Flow D SETOOLS-auto-sign path below, and only when THIS
    # run's own sign actually ran -- carried past the `if` block so the
    # eventual success message (tan-cli#373) can name which SETOOLS install
    # signed it, the same way `setools_note is not None` decides the
    # `--dry-run` early return just below.
    setools_note: str | None = None
    if method == FLOW_D_METHOD:
        # tan-cli#1348 review: refuse a manifest-only SETOOLS on a confirmed write BEFORE
        # anything spawns -- the read-only probe listing and DPIDR preflight included.
        untrusted = _untrusted_setools_refusal(flash_args, ctx)
        if untrusted is not None:
            lines.append(_entry_head(kind, entry_id, method, target.flash_method))
            lines.append(f"  FAIL: {untrusted}")
            return (
                1,
                entry(method, "failed", 1, untrusted,
                      issue_code="flash.setools-untrusted-source"),
                lines,
            )
        # tan-cli#1371: an ELF LOADed below the app's MRAM slot (an ITCM image) is refused
        # BEFORE anything spawns -- the probe listing, the SETOOLS sign and the write
        # alike -- whatever the manifest says (stale / hand-edited / direct call). Only the
        # shapes tan controls are checked (they need `slot0_load_address`); an
        # operator-supplied ATOC with no slot0 may carry a legitimate ITCM load entry.
        # Flow A (`west flash`, `alif_flash` runner) is NOT checked: it refuses a bad
        # reset vector itself and supports images linked at the ITCM global alias.
        slot0 = slot0_address(flash_args)
        unlinked = (
            mram_link_guard(artefact_path, entry_id, slot0=slot0) if slot0 is not None else None
        )
        if unlinked is not None:
            lines.append(_entry_head(kind, entry_id, method, target.flash_method))
            lines.append(f"  FAIL: {unlinked}")
            return (
                1,
                entry(method, "failed", 1, unlinked, issue_code=CODE_NOT_MRAM_LINKED),
                lines,
            )
        # tan-cli#1312: probe selection is the FIRST decision about a Flow D
        # entry -- ahead of the SETOOLS sign, the preflight and the write, and
        # it applies under `--dry-run` too (a preview that would refuse is not
        # reported ok). Enumeration is read-only.
        flash_args, selection, snapshot = _flow_d_probe_selection(flash_args, ctx)
        probe_echo = _probe_echo(selection, ctx)
        if probe_echo is not None and selection is not None:
            probe_note = f" ({selection.describe()})"
        if selection is not None and selection.refusal_code is None:
            # Pinned -> verify the serial. Unpinned on a host that cannot
            # enumerate -> verify there is exactly ONE emulator at all.
            if selection.serial is not None or selection.visible is None:
                probe_guard = _ProbeGuard(
                    selection, snapshot, ctx.enumerate_probes, probe_echo,
                    jlink_source=found.source if found else None,
                    on_time_limit=lambda: ctx.stopped_by.append((entry_id, STOP_JLINK)),
                )
        if selection is not None and selection.refusal_code is not None:
            lines.append(_entry_head(kind, entry_id, method, target.flash_method))
            lines.append(f"  FAIL: {selection.refusal}")
            return (
                1,
                entry(method, "failed", 1, selection.refusal or "",
                      probe_refusal=selection.refusal_code),
                lines,
            )
        # FOUR things happen to `flash_args`/its shape before dispatch, in an
        # order tan-cli#366/#367's review fixed: the ATOC address may need
        # resolving from a build artefact rather than arriving on the
        # manifest already (`_resolve_flow_d_atoc_address`; a
        # supplied-but-unusable `atoc_map` raises there rather than silently
        # deferring to `plan_alif_mram_jlink`'s generic refusal, caught here
        # the same way); the ATOC blob path itself is anchored on
        # `build_root`/`sdk_root` (`_resolve_flow_d_atoc_path`) before it can
        # reach the Commander script unresolved; EVERYTHING ELSE about the
        # entry's shape that does NOT depend on `atoc`/`atoc_address` --
        # `jlink_flash_device`, and (when armed) the slot0 artefact's own
        # ELF-sibling-`.bin` resolution -- is validated NOW, via
        # `validate_flow_d_shape`, the SAME function `plan_alif_mram_jlink`
        # itself calls, so there is exactly one definition of "does this
        # artefact resolve" (#367); the DPIDR preflight args are validated
        # now too, for the same plan-time-not-real-write-time reason `tan
        # flash --dry-run` needs any of this validated at all; and only THEN,
        # tan-cli#353's remaining half, does SETOOLS sign one from scratch
        # (`_resolve_flow_d_atoc_via_setools`) when the first two leave
        # `atoc`/`atoc_address` still absent.
        #
        # **#366: this order is the fix.** A malformed/half-armed manifest
        # used to be caught only by `meta.build`/`validate_flow_d_preflight_
        # args` FURTHER DOWN -- both unreachable from the `setools_note`
        # early-return below, so a `--dry-run` whose `SETOOLS_DIR` happened to
        # resolve reported `ok:true` for a manifest that would refuse a real
        # (or SETOOLS-less) run outright. Validating first means that early
        # return can only ever fire for an entry that has already passed
        # everything checkable without `atoc`/`atoc_address`.
        try:
            flash_args = _resolve_flow_d_atoc_address(flash_args, ctx.build_root, ctx.sdk_root)
            flash_args = _resolve_flow_d_atoc_path(flash_args, ctx.build_root, ctx.sdk_root)
            shape = validate_flow_d_shape(flash_args, artefact_path, _is_file)
            extras.extend(_co_slice_shapes(target, ctx))
            validate_flow_d_preflight_args(flash_args)
            resident_entries(flash_args)  # tan-cli#1322: a malformed list refuses now
            # tan-cli#487, defect 5: the SAME confirm gate `plan_alif_mram_
            # jlink` itself applies to the real MRAM write must ALSO cover
            # the SETOOLS auto-sign below -- see `_resolve_flow_d_atoc_via_
            # setools`'s own docstring for why an unconfirmed real run must
            # not sign for real just because it is not ALSO `--dry-run`.
            confirm = ctx.force_confirm or bool(fa_bool_checked(flash_args, "confirm"))
            # tan-cli#512: the read-only DPIDR preflight must run BEFORE the
            # SETOOLS auto-sign, not after -- `_resolve_flow_d_atoc_via_
            # setools` is itself a real write into the customer's SETOOLS
            # install (`app-gen-toc` REWRITES `build/app-package-map.txt`
            # rather than appending, destroying any prior accumulated sign
            # record), and the wrong-board case this preflight exists to
            # catch is exactly the one where nothing should have been
            # written yet. Measured on real E1M-AEN801 silicon: a wrong-
            # board `expect_dpidr` correctly aborted the MRAM write with
            # slot0 byte-identical, but the SETOOLS install had already been
            # mutated by the sign that ran first.
            #
            # Gated on the SAME `not (ctx.dry_run or not confirm)` condition
            # `_resolve_flow_d_atoc_via_setools`'s own real-sign branch uses
            # (identically, `plan_alif_mram_jlink` computes this as
            # `planning_only` for the OLD call site below) -- a preview or an
            # unconfirmed run gets no preflight probe either, matching the
            # previous call site's behaviour exactly. The preflight reads
            # only `expect_dpidr`/`jlink_device`/`jlink_serial`/`jlink_speed`
            # off `flash_args` (`flow_d_preflight_script`) -- none of which
            # `_resolve_flow_d_atoc_via_setools` touches (it only ever adds
            # `atoc`/`atoc_address`) -- so running it against `flash_args` as
            # it stands here, before the sign, is behaviourally identical to
            # running it after for every case except the one this fixes.
            if not ctx.dry_run and confirm:
                # tan-cli#1312: the spawn-time probe verification runs here
                # FIRST (and again before the preflight and the write) so a
                # shared-serial refusal lands before the SETOOLS sign mutates
                # anything either.
                if probe_guard is not None:
                    guard_refusal = _probe_guard_refusal(
                        probe_guard, _jlink_program(ctx.venv_bin, jlink_exe), None, ctx.workspace
                    )
                    if guard_refusal is None:
                        probe_guard.fresh = True
                    if guard_refusal is not None:
                        lines.append(_entry_head(kind, entry_id, method, target.flash_method))
                        lines.append(f"  FAIL: {guard_refusal}")
                        return (
                            1,
                            entry(method, "failed", 1, guard_refusal,
                                  probe_refusal=probe_guard.tripped_code),
                            lines,
                        )
                # tan-cli#609: the strict switch's Flow D site. It has to be
                # HERE, not at the shared one further down, for exactly the
                # reason #512 hoisted the preflight to this point: the
                # SETOOLS auto-sign a few lines below is itself a real write
                # into the customer's SETOOLS install, and a refusal that
                # fires after it has already run is a refusal that did not
                # prevent the mutation. `preflight_device=None` is Flow D's
                # shape -- it has no openocd/pyocd arm to be on, so its read
                # device comes from `flash_args.jlink_device` (paired) rather
                # than from an already-resolved write device.
                if ctx.require_dpidr:
                    refusal = _require_dpidr_gate(method, entry_id, flash_args, None)
                    if refusal is not None:
                        lines.append(_entry_head(kind, entry_id, method, target.flash_method))
                        lines.append(f"  FAIL: {refusal}")
                        return 1, entry(method, "failed", 1, refusal), lines
                # tan-cli#1252 (porting alp-sdk#2025). A Flow D `loadbin` of
                # the ATOC REPLACES the whole table, and Flow D has no
                # SE-UART channel to enumerate what is resident first -- so
                # every resident boot entry this ATOC does not name is
                # delisted, and the SES's own "[SES] ATOC ok" says nothing
                # about it. Upstream made the three bench scripts refuse
                # (exit 8) without `--atoc-unqueryable` for exactly this;
                # tan's equivalent lives HERE, with the same placement
                # argument tan-cli#512 made for the preflight above: the
                # SETOOLS auto-sign a few lines down is itself a real write
                # into the customer's SETOOLS install, so a refusal that
                # fires after it is a refusal that did not prevent the
                # mutation. It is also why this cannot live in
                # `plan_alif_mram_jlink`, which only runs after that sign.
                #
                # ORDER: after the `ALP_FLASH_REQUIRE_DPIDR` gate above, so a
                # run with neither answered reports the WRONG-BOARD refusal
                # first -- writing the right table to the wrong board is the
                # worse of the two, and delisting is moot if the probe is on
                # someone else's silicon. Both fire before anything spawns.
                #
                # Reached only under `not ctx.dry_run and confirm`, the
                # enclosing condition: a preview stays a preview and instead
                # carries `ATOC_REPLACEMENT_PREVIEW_NOTE`, so the operator
                # reads what arming means before they arm it.
                if not atoc_replacement_acknowledged(flash_args, ctx.atoc_unqueryable):
                    refusal = (
                        f"{atoc_replacement_refusal(method, entry_id)} "
                        + replacement_detail(
                            written_entries(entry_id, *co_ids, device_config=not ctx.no_device_config),
                            resident_entries(flash_args),
                            device_config=not ctx.no_device_config,
                            left_out=ctx.left_out_slices,
                        )
                    )
                    lines.append(_entry_head(kind, entry_id, method, target.flash_method))
                    lines.append(f"  FAIL: {refusal}")
                    return (
                        1,
                        entry(method, "failed", 1, refusal, atoc_unacknowledged=True),
                        lines,
                    )
                preflight_inputs = FlashInputs(
                    artefact=artefact_path,
                    flash_args=flash_args,
                    core_id=entry_id,
                    sku=ctx.sku,
                    dry_run=ctx.dry_run,
                    force_confirm=ctx.force_confirm,
                )
                from tan.commands import flash_write_guard as write_guard

                refusal = write_guard.check_id(
                    preflight_inputs, ctx, probe_guard, jlink_exe, preflight_facts, report)
                if refusal is not None:
                    lines.append(_entry_head(kind, entry_id, method, target.flash_method))
                    lines.append(f"  FAIL: {refusal}")
                    tripped = probe_guard is not None and probe_guard.tripped == refusal
                    return (
                        1,
                        entry(method, "failed", 1, refusal,
                              probe_refusal=probe_guard.tripped_code if tripped else None),
                        lines,
                    )
                if preflight_facts.get("dpidr"):
                    # Kept in the envelope even if a later step refuses (bench round 7).
                    report.setdefault("jlink", {}).update(
                        {"dpidr": preflight_facts["dpidr"], "dpidrSource": "preflight"}
                    )
            flash_args, setools_note = _resolve_flow_d_atoc_via_setools(
                flash_args, shape, ctx, entry_id, confirm,
                stack=scratch_stack, report=report, extras=extras,
            )
            if report.get("setools", {}).get("signSkipped"):
                note = f"{setools_note}. {ATOC_REPLACEMENT_PREVIEW_NOTE}{probe_note}"
                lines.append(_entry_head(kind, entry_id, method, target.flash_method))
                lines.append(f"  {note}")
                return (
                    0,
                    entry(method, "ok" if ctx.dry_run else "planned", 0, note,
                          preview_sign_skipped=True),
                    lines,
                )
            flow_d_writes = _flow_d_writes(flash_args, shape, extras)
            elf_path = os.path.splitext(shape.artefact)[0] + ".elf"
            main_elf = load_elf(elf_path)
            flow_d_ranges = _flow_d_image_ranges(shape, main_elf)
            flow_d_uptime = load_uptime_probe(main_elf, elf_path)
            for _extra_id, extra in extras:
                flow_d_ranges += _flow_d_image_ranges(
                    extra, load_elf(os.path.splitext(extra.artefact)[0] + ".elf")
                )
            # tan-cli#1343 review: the loader rewrites whole 16 KiB sectors, so a write
            # that reaches into another write's first sector (or a resident entry the
            # new ATOC does not rewrite) would erase it. Refused before anything is
            # written -- under --dry-run too.
            rewritten = {e["name"] for e in report.get("atoc", {}).get("entries", ())} or set(
                written_entries(entry_id, *co_ids, device_config=not ctx.no_device_config)
            )
            # A resident region that starts exactly where a write does IS that write's
            # predecessor and is REPLACED by it, whatever its name (the bench's
            # `ALP-HE@0x80010000` vs tan's `m55_he`): a legitimate re-flash.
            write_starts = {int(w["address"], 16) for w in flow_d_writes if w.get("address")}
            overlaps = find_overlaps(
                flow_d_writes,
                [
                    r for r in (resident_regions(flash_args) or ())
                    if r[0] not in rewritten and r[1] not in write_starts
                ],
            )
            if overlaps:
                raise SectorOverlapError(
                    f"{FLOW_D_METHOD}[{entry_id}]: refusing -- " + "; ".join(overlaps)
                    + ". The loader rewrites whole 16 KiB sectors and fills the rest with "
                    "0xFF, so these writes would erase each other. Move the app or the ATOC, "
                    "or fix flash_args.slot0_load_address / atoc_address."
                )
        except FlashPlanError as err:
            msg = str(err)
            lines.append(_entry_head(kind, entry_id, method, target.flash_method))
            lines.append(f"  FAIL: {msg}")
            # `code`: a registered refusal code the error carries
            # (tan-cli#1322's `flash.device-config-missing`), else the generic one.
            return (
                1,
                entry(method, "failed", 1, msg, issue_code=getattr(err, "code", None)),
                lines,
            )

    inputs = FlashInputs(
        artefact=artefact_path,
        flash_args=flash_args,
        core_id=entry_id,
        sku=ctx.sku,
        dry_run=ctx.dry_run,
        force_confirm=ctx.force_confirm,
        extra_apps=tuple((i, sh.artefact, sh.app_address) for i, sh in extras),
    )
    try:
        plan = meta.build(inputs, available)
    except FlashPlanError as err:
        msg = str(err)
        lines.append(_entry_head(kind, entry_id, method, target.flash_method))
        lines.append(f"  FAIL: {msg}")
        return 1, entry(method, "failed", 1, msg), lines

    lines.append(_entry_head(kind, entry_id, method, target.flash_method))

    if guard.append:
        # After `meta.build`, before the preview below, so `--dry-run` shows it.
        plan = replace(plan, argv=(*plan.argv, REPLACE_ATOC_FLAG))

    if method == FLOW_D_METHOD and ctx.no_reset and plan.jlink_script:
        # tan-cli#1445: no RSetType / r / g. The message and script shown by a preview match.
        plan = replace(
            plan,
            jlink_script=drop_reset_tail(plan.jlink_script),
            ok_message=plan.ok_message.replace(_FLOW_D_VERIFIED_AND_RESET, _FLOW_D_NO_RESET, 1),
        )

    if method == FLOW_D_METHOD:
        report["plan"] = _flow_d_plan_block(plan, flow_d_writes, report)

    if plan.planning_only or ctx.dry_run:
        shown = display_argv(plan)
        # tan-cli#1252: Flow D ONLY. This block is shared with `yocto_wic` and
        # `xspi_flashwriter`, neither of which has an ATOC to replace -- an
        # unguarded note here would tell an SD-card user their boot table is
        # being rewritten. Appended to BOTH arms: the `--dry-run` arm carries
        # no gate note at all today, and a preview that says nothing about the
        # replacement is exactly the silence this issue is about.
        atoc_note = ""
        if method == FLOW_D_METHOD:
            signed_names = tuple(e["name"] for e in report.get("atoc", {}).get("entries", ()))
            atoc_note = (
                f" {ATOC_REPLACEMENT_PREVIEW_NOTE} "
                + replacement_detail(
                    signed_names
                    or written_entries(entry_id, *co_ids, device_config=not ctx.no_device_config),
                    resident_entries(flash_args),
                    device_config=not ctx.no_device_config,
                    left_out=ctx.left_out_slices,
                )
            )
        signed = f"{setools_note}; " if setools_note else ""
        if ctx.dry_run:
            # The user explicitly asked for a preview -- nothing was ever going
            # to run. rc 0 / status "ok" (alp_flash's "clean-dry-run").
            msg = f"{signed}would run {shown}{atoc_note}{probe_note}"
            lines.append(f"  {msg}")
            return 0, entry(method, "ok", 0, msg), lines
        # The BACKEND declined a real write because the confirm gate is not
        # armed. Keep rc 0 -- this IS a clean, non-error outcome -- but give it a
        # distinct status, and `flash` turns it into a warning Issue. Collapsing
        # it back into "ok" is I-30's exact regression: a JSON consumer then
        # cannot tell "nothing was written" from "programmed the device".
        msg = (
            f"{signed}would run {shown} -- NOT written: "
            f"{confirm_gate_note('flash_args.confirm is false')}{atoc_note}"
        )
        lines.append(f"  {msg}")
        return 0, entry(method, "planned", 0, msg), lines

    # tan-cli#512: Flow D's read-only DPIDR preflight used to run HERE --
    # after `meta.build`, immediately before the real write. It now runs
    # earlier, above, ahead of the SETOOLS auto-sign that may precede this
    # point: see the `if not ctx.dry_run and confirm:` block in the
    # `FLOW_D_METHOD` branch near the top of this function for the fix and
    # why the sign could not be allowed to run first.

    # tan-cli#487, defect 1's second tier -- see `_yocto_wic_block_device_
    # refusal`'s own docstring. Scoped to `yocto_wic`/`yocto_wic_to_sd_or_
    # emmc` only, and to a REAL write only (never a preview): a regular file
    # lexically living under a genuine `/dev/` subtree is not caught by
    # `flash_plan._resolve_dev_root`'s pure lexical check alone.
    #
    # This `stat` and the spawn below it are two separate syscalls, so there
    # is a TOCTOU window between them in principle -- but it is bounded: the
    # only way to turn a refused target into an accepted one inside that
    # window is to replace it with an actual block device (`mknod`), which
    # needs root, the same privilege that already owns everything under
    # `/dev/` in the first place. This gate cannot be raced by an unprivileged
    # process any more than the directory it inspects can be tampered with by
    # one.
    if method in YOCTO_WIC_METHODS:
        wic_target = fa_str(flash_args, "target")
        if wic_target is not None:
            refusal = _yocto_wic_block_device_refusal(wic_target, stat_fn=yocto_wic_stat)
            if refusal is not None:
                lines.append(f"  FAIL: {refusal}")
                return 1, entry(method, "failed", 1, refusal), lines
            # Mounted / swap / backs the host's root disk: `confirm` alone is
            # no barrier, so refuse (fails closed when /proc or /sys is unreadable).
            busy = unused_device_refusal(wic_target, YOCTO_WIC_HOST_FS)
            if busy is not None:
                lines.append(f"  FAIL: {busy}")
                return 1, entry(
                    method, "failed", 1, busy, issue_code="flash.yocto-wic-target-in-use"
                ), lines

    # tan-cli#609: METHOD-INDEPENDENT, decided by `DPIDR_GUARD_COVERAGE` inside
    # `dpidr_preflight_unarmed` rather than by a single hardcoded method. The
    # literal this replaces is the whole defect #609 measured: the AEN
    # dispatches Flow D, so a real MRAM write emitted `ISSUES = []` -- no
    # wrong-board guard AND no signal that there was none -- while the warning
    # about an unarmed guard was wired only to `swd_probe` (removed by
    # tan-cli#732). Reached only on a real, confirmed write (every preview
    # path has already returned above), which is the precondition
    # `dpidr_preflight_unarmed` documents.
    preflight_unarmed = dpidr_preflight_unarmed(method, flash_args, plan.preflight_device)
    # tan-cli#589: the OPT-IN strict half. Placed HERE -- after the
    # `planning_only or ctx.dry_run` return above and BEFORE `_execute` -- so
    # it is the last word before anything can write, and so `--dry-run` stays
    # the pure, policy-free preview it is documented to be (a preview writes
    # nothing, so there is nothing for a wrong-board guard to protect there,
    # and making a preview depend on a bench env var would make the same
    # manifest preview differently on two machines for no reason a preview
    # cares about).
    #
    # The ARMED predicate lives in `_require_dpidr_gate`, written as the
    # negation of the advisory's own condition rather than as a second reading
    # of `flash_args`, so "armed" and "unarmed" can never disagree.
    #
    # tan-cli#609: scoped by coverage, not by a single hardcoded method. For
    # Flow D this is a NO-OP by the time control reaches here -- its own call
    # site above (ahead of the SETOOLS auto-sign) fires on the identical
    # condition and returns -- and it is kept unconditional anyway so that a
    # future covered method reaching only this site is still gated.
    if ctx.require_dpidr:
        refusal = _require_dpidr_gate(method, entry_id, flash_args, plan.preflight_device)
        if refusal is not None:
            lines.append(f"  FAIL: {refusal}")
            return 1, entry(method, "failed", 1, refusal), lines

    if method == FLOW_D_METHOD:
        # tan-cli#1712: no write session without a proven halt. This session sends no `loadbin`.
        from tan.commands import flash_write_guard as write_guard

        refusal = write_guard.check_halt(plan, ctx, probe_guard, jlink_exe, entry_id, report)
        if refusal is not None:
            tripped = probe_guard is not None and probe_guard.tripped == refusal
            msg = refusal if tripped else f"{method}[{entry_id}]: {refusal}"
            lines.append(f"  FAIL: {msg}")
            return 1, entry(
                method, "failed", 1, msg,
                probe_refusal=probe_guard.tripped_code if tripped else None), lines
    stale = clear_stale_verdict(guard_build_dir) if guard.guarded else None
    # tan-cli#1450: under `--readback` the write session stops before the PIN reset; the
    # read-back session carries the reset/run tail instead, so the chip is read BEFORE
    # the new image boots (and may put the debug domain to sleep).
    exec_plan = plan
    inline: _InlineReadback | None = None
    if method == FLOW_D_METHOD and ctx.readback and plan.jlink_script:
        inline = _flow_d_inline_readback(plan, flow_d_writes, tail=not ctx.no_reset)
        if inline is not None:
            exec_plan = replace(plan, jlink_script=inline.script)
    outcome = _execute(
        exec_plan, ctx.capture, ctx.venv_bin, ctx.workspace, probe_guard, jlink_exe=jlink_exe
    )
    if not outcome.success and probe_guard is not None and probe_guard.tripped:
        lines.append(f"  FAIL: {probe_guard.tripped}")
        return (
            1,
            entry(method, "failed", 1, probe_guard.tripped,
                  probe_refusal=probe_guard.tripped_code),
            lines,
        )
    write_ended = _now()  # tan-cli#1539: the clock the uptime witness is bounded by
    reset_unconfirmed = False
    readback_failure: tuple[str, str] | None = None
    if method == FLOW_D_METHOD:
        # tan-cli#1712: a session J-Link calls successful still fails without a proven halt.
        verdict = write_guard.judge_write(exec_plan, outcome)
        if verdict.problem is not None:
            outcome = replace(outcome, success=False)
        reset_unconfirmed = _flow_d_record(
            exec_plan, outcome, ctx, entry_id, report, preflight_facts
        ) and not ctx.no_reset
        report["jlink"]["haltBeforeWrite"] = verdict.facts
        if not outcome.success:
            report["jlink"]["reset"] = verdict.jlink_reset
        if outcome.success and ctx.readback:
            if inline is not None:
                readback_failure = _flow_d_inline_verdict(
                    report.setdefault("jlink", {}), outcome, inline, ctx.no_reset
                )
            else:
                # Fallback: no inline session could be built -- a fresh-session read-back.
                readback_failure = _flow_d_readback(
                    plan, outcome, ctx, flow_d_writes, report, probe_guard, jlink_exe,
                    entry_id=entry_id,
                )
        if ctx.no_reset:
            report["jlink"].update(reset="not-sent", resetNote=no_reset_note(
                outcome.success and readback_failure is None))
        if reset_unconfirmed and not ctx.stopped_by and _flow_d_confirm_boot(
            plan, ctx, report, probe_guard, jlink_exe, flow_d_ranges, entry_id, flow_d_uptime,
            write_ended,
        ):
            reset_unconfirmed = False
    if inline is not None and readback_failure is None and outcome.success:
        if ctx.stopped_by:  # only the boot check can have stopped the run here
            report["jlink"]["freshReadback"] = {
                "transcript": None, "state": "not-read", "reason": "the boot check did not finish"}
        else:
            _flow_d_fresh_confirm(plan, ctx, report, inline, probe_guard, jlink_exe, entry_id)
    if inline is not None:
        shutil.rmtree(inline.tmp, ignore_errors=True)
    if readback_failure is not None:
        code, text = readback_failure
        if code == "flash.readback-mismatch":
            ctx.stopped_by.append((entry_id, STOP_INCOMPLETE))
        msg = f"{method}[{entry_id}]: {text}"
        lines.append(f"  FAIL: {msg}")
        return (
            1,
            entry(
                method, "failed", 1, msg,
                issue_code=code if code.startswith("flash.readback") else None,
                probe_refusal=code[len("flash.probe-"):] if code.startswith("flash.probe-") else None,
            ),
            lines,
        )
    if outcome.success:
        # tan-cli#373: `setools_note` is set here only when THIS run's own
        # SETOOLS auto-sign actually ran (the dry-run preview above always
        # returns before reaching this line) -- prefixed onto the real
        # write's own `ok_message` so `setools.source` reaches a customer on
        # a SUCCESSFUL sign too, not only via `missing_tool_message`/
        # `unresolved_message` on a failure.
        ok_message = f"{setools_note}; {plan.ok_message}" if setools_note else plan.ok_message
        if method == FLOW_D_METHOD:
            if report.get("jlink", {}).get("resetConfirmedBy") == "uptime":
                ok_message = ok_message.replace(
                    _FLOW_D_VERIFIED_AND_RESET, _FLOW_D_VERIFIED_BOOTED.format(
                        witness=report["jlink"]["witness"]), 1)
            elif report.get("jlink", {}).get("resetConfirmedBy"):
                ok_message = ok_message.replace(
                    _FLOW_D_VERIFIED_AND_RESET, _FLOW_D_VERIFIED_NOHALT.format(
                        witness=report["jlink"]["witness"]), 1)
            elif report.get("jlink", {}).get("reset") == "unconfirmed":
                ok_message = ok_message.replace(_FLOW_D_VERIFIED_AND_RESET, _FLOW_D_VERIFIED_ONLY, 1)
            else:
                ok_message = _flow_d_reset_qualified_message(ok_message, outcome)
            ver = report.get("jlink", {}).get("verification")
            if ver == VERIFICATION_INSESSION:
                ok_message += (
                    "; read back in the write session after a halt, no reset command sent "
                    "(sha256 match, in-session: may be J-Link cache)"
                    if ctx.no_reset else
                    "; read back in the write session after a halt and before the reset "
                    "(sha256 match, in-session: may be J-Link cache)"
                )
            elif ver == VERIFICATION_READBACK:
                ok_message += (
                    "; read back in the write session and again in a fresh J-Link session (sha256 match)"
                    if inline is not None else "; read back in a fresh J-Link session (sha256 match)"
                )
            else:
                ok_message += CHECK_THE_CHIP
        sections: tuple[str, ...] = ()
        if guard.guarded:
            ok_message, unguarded, sections = guarded_success(
                ok_message, entry_id, guard_build_dir, stale, guard.source
            )
            if unguarded is not None:
                # The guard did not run for this write after all: say so.
                guard = replace(guard, warning=unguarded, warning_kind=UNGUARDED)
        lines.append(f"  ok: {ok_message}")
        return (
            0,
            entry(
                method, "ok", 0, ok_message, preflight_unarmed=preflight_unarmed,
                atoc_sections_written=sections,
                reset_unconfirmed=reset_unconfirmed,
            ),
            lines,
        )
    msg = _execute_message(outcome, method, entry_id)
    if method == FLOW_D_METHOD:
        if inline is not None:
            report["jlink"]["verifybin"] = _verifies_passed(outcome, exec_plan)
        msg = f"{method}[{entry_id}]: " + write_guard.explain_failure(
            plan, outcome, verdict, ctx, flow_d_writes, report, probe_guard, jlink_exe, entry_id,
            FLOW_D_WORDING,
        )
    refused = False
    noise: list[str] = []
    if guard.guarded:
        # tan-cli#1426: a refusal's "West reported" tail is read without
        # west's runner-loading warnings, which otherwise take the tail's
        # slots and bury the guard's verdict; they are reported separately.
        # Any other failure keeps them -- there a missing runner may be the cause.
        kept, noise = split_runner_setup_noise(_captured_lines(outcome))
        msg, refused = guarded_failure_message(
            msg, entry_id, guard_build_dir, stale, earlier_sections or {},
            refused_west_message=f"{method}[{entry_id}]: {_join_tail(kept, outcome.returncode)}",
        )
    lines.append(f"  FAIL: {msg}")
    return 1, entry(
        method, "failed", 1, msg, atoc_guard_refused=refused,
        runner_setup_noise=tuple(noise) if refused else (),
    ), lines


def _co_slice_shapes(target: FlashTarget, ctx: _Context) -> list[tuple[str, FlowDShape]]:
    """tan-cli#1509: `(id, shape)` for each further slice folded into `target`'s ATOC,
    validated exactly as the lead slice is (MRAM-link guard, `.bin` resolution)."""
    out: list[tuple[str, FlowDShape]] = []
    for co in target.co_slices:
        check_co_slice_args(target.id, target.flash_args, co.id, co.flash_args)
        path = resolve_artefact_path(co.output_artefact or "", ctx.build_root, ctx.sdk_root, _is_file)
        slot0 = slot0_address(co.flash_args)
        unlinked = mram_link_guard(path, co.id, slot0=slot0) if slot0 is not None else None
        if unlinked is not None:
            err = FlashPlanError(unlinked)
            err.code = CODE_NOT_MRAM_LINKED  # type: ignore[attr-defined]
            raise err
        out.append((co.id, validate_flow_d_shape(co.flash_args, path, _is_file)))
    return out


def _flow_d_writes(
    flash_args: Any, shape: FlowDShape, extras: Sequence[tuple[str, FlowDShape]] = ()
) -> list[dict[str, Any]]:
    """Every write a Flow D entry makes, as `{name, address, size, path,
    sectorSpan}` (tan-cli#1318, and the regions `--readback` re-reads): the app
    blob at `slot0_load_address` in the two-blob mramxip shape, then the ATOC at
    `atoc_address`. `size` is the file's size, `None` if it cannot be read yet."""
    writes: list[dict[str, Any]] = []

    def _size(path: str | None) -> int | None:
        try:
            return os.path.getsize(path) if path else None
        except OSError:
            return None

    if shape.app_address is not None:
        writes.append(planned_write("app", shape.app_address, _size(shape.artefact), shape.artefact))
    for extra_id, extra in extras:  # tan-cli#1509: every app first, the one package last
        writes.append(
            planned_write(f"app:{extra_id}", extra.app_address, _size(extra.artefact), extra.artefact)
        )
    atoc = fa_str(flash_args, "atoc")
    try:
        atoc_address = fa_str_checked(flash_args, "atoc_address", True)
    except FlashPlanError:
        atoc_address = None
    if atoc is not None and atoc_address is not None:
        writes.append(planned_write("atoc", atoc_address, _size(atoc), atoc))
    return writes


def _flow_d_plan_block(
    plan: FlashPlan, writes: list[dict[str, Any]], report: dict[str, Any]
) -> dict[str, Any]:
    """tan-cli#1318: what this Flow D entry will do, reviewable BEFORE it is
    armed -- the J-Link Commander script (line 1 is the `exec
    DisableAutoUpdateFW` tan prepends to every script), the J-Link argv, every
    write as `{name, address, size, path, sectorSpan}` (16 KiB sectors: the loader
    rewrites whole sectors and fills the rest with 0xFF, so the footprint is wider
    than the size), and the ATOC placement and entry list.

    The ATOC placement is exact when tan signed it (the report comes from
    `app-gen-toc` run in the scratch overlay, tan-cli#1325 -- which is why a dry
    run can show it without touching the SETOOLS install); for a blob the manifest
    supplied, `entries` is `None` because tan cannot see inside it. Pure over its
    arguments; spawns nothing."""
    signed = report.get("atoc")
    atoc_write = next((w for w in writes if w["name"] == "atoc"), None)
    atoc: dict[str, Any] | None = None
    if atoc_write is not None:
        atoc = {
            "address": atoc_write["address"],
            "size": atoc_write["size"],
            "entries": signed["entries"] if signed else None,
            "signedByTan": bool(signed),
        }
    return {
        "argv": list(plan.argv),
        "jlinkScript": (_DISABLE_FW_UPDATE + (plan.jlink_script or "")).splitlines(),
        "writes": writes,
        "atoc": atoc,
        "scratchNote": (
            "the ATOC path above lives in a scratch overlay removed when this entry ends"
            if signed
            else None
        ),
    }


#: How many Flow D transcripts are kept per core (tan-cli#1343 bench round 6).
_LOG_KEEP = 10


def _flow_d_log_path(build_root: str, entry_id: str, now: "time.struct_time | None" = None) -> str:
    """`<build>/flash-logs/alif_mram_jlink-<core>-<UTC YYYYmmddTHHMMSSZ>.log` --
    one file per run, never overwritten (a failed run's evidence must survive the
    next one)."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", entry_id) or "entry"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", now or time.gmtime())
    return os.path.join(build_root, "flash-logs", f"{FLOW_D_METHOD}-{safe}-{stamp}.log")


def _write_transcript(path: str, text: str) -> str:
    """Write `text` to a NEW file near `path` and return its final path. Written via a
    temp file + `os.replace` in the same directory, so a symlink planted at the target
    name is replaced, never followed (tan-cli#1343 review, minor d); a symlinked log
    DIRECTORY is refused; a same-second name collision gets a `-N` suffix. Then the
    oldest transcripts for this core beyond `_LOG_KEEP` are removed."""
    directory = os.path.dirname(path)
    if os.path.islink(directory):
        raise OSError(f"{directory} is a symlink; not writing the transcript through it")
    os.makedirs(directory, exist_ok=True)
    final, n = path, 0
    while os.path.lexists(final):
        n += 1
        final = f"{path[:-4]}-{n}.log"
    handle, tmp = tempfile.mkstemp(prefix=".tan-flash-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, final)
    except BaseException:
        _unlink(tmp)
        raise
    # Rotate ONLY this core's own `<method>-<core>-<timestamp>[-N].log` files: matched
    # exactly, so core `m55` never rotates the logs of core `m55-hp` (tan-cli#1344 review).
    family = re.match(r"^(.*)-\d{8}T\d{6}Z\.log$", os.path.basename(path))
    if family is not None:
        own = re.compile(re.escape(family.group(1)) + r"-\d{8}T\d{6}Z(?:-\d+)?\.log")
        try:
            mine = sorted(n for n in os.listdir(directory) if own.fullmatch(n))
            for stale in mine[: max(len(mine) - _LOG_KEEP, 0)]:
                _unlink(os.path.join(directory, stale))
        except OSError:
            pass
    return final


def _flow_d_record(
    plan: FlashPlan,
    outcome: _Outcome,
    ctx: _Context,
    entry_id: str,
    report: dict[str, Any],
    preflight_facts: dict[str, Any],
) -> bool:
    """tan-cli#1321: put what the J-Link write ACTUALLY said into the envelope's
    `jlink` block -- the SW-DP ID read, the transcript (a file under the build
    root plus its tail inline), `verification: "cache-verified"` (what
    `verifybin` proves) and any reset-failure markers. Returns whether the PIN
    reset is unconfirmed. Never raises: a transcript that cannot be written is
    reported in the block, not allowed to turn a landed write into a crash."""
    transcript = f"{outcome.stdout}\n{outcome.stderr}"
    dpidr, source = dpidr_in(transcript), "write-transcript"
    if dpidr is None:
        dpidr = preflight_facts.get("dpidr")
        source = "preflight" if dpidr else "none"
    failures = reset_failures(transcript)
    block: dict[str, Any] = {
        "dpidr": dpidr,
        "dpidrSource": source,
        "verification": VERIFICATION_CACHE,
        "verificationNote": VERIFICATION_NOTE,
        "reset": "unconfirmed" if failures else ("pin-reset" if outcome.success else "not-reached"),
        "resetFailures": list(failures),
        "transcriptTail": transcript_tail(transcript),
    }
    path = _flow_d_log_path(ctx.build_root, entry_id)
    try:
        block["transcriptPath"] = _write_transcript(
            path,
            f"# tan flash {FLOW_D_METHOD}[{entry_id}] rc={outcome.returncode}\n"
            "## J-Link Commander script\n"
            f"{_DISABLE_FW_UPDATE}{plan.jlink_script or ''}\n"
            "## stdout\n" + outcome.stdout + "\n## stderr\n" + outcome.stderr + "\n",
        )
    except OSError as err:
        block["transcriptPath"] = None
        block["transcriptError"] = str(err)
    report.setdefault("jlink", {}).update(block)
    return bool(failures) and outcome.success


def _now() -> float:
    """Monotonic seconds; a seam so tests can fake the time between the write and the probe."""
    return time.monotonic()


def _flow_d_image_ranges(shape: FlowDShape, elf: Any = ...) -> list[tuple[int, int]]:
    """`[start, end)` ranges the NEW image executes from, for the PCSR boot witness: the
    LOAD segments of the app ELF beside the flashed `.bin`; else, in the mramxip shape, the
    blob's own MRAM window. Empty (no PCSR evidence possible) when neither is known.
    `elf` is the already-parsed `ElfImage` beside the artefact (or `None`); omitted, it is read."""
    if elf is ...:
        elf = load_elf(os.path.splitext(shape.artefact)[0] + ".elf")
    ranges = [
        (seg.vaddr, seg.vaddr + seg.filesz)
        for seg in (elf.segments if elf is not None else ())
        if seg.filesz > 0 and seg.flags & 1  # PF_X only
    ]
    if ranges:
        return ranges
    try:
        if shape.app_address is not None:
            start = int(shape.app_address, 16)
            return [(start, start + os.path.getsize(shape.artefact))]
    except (OSError, ValueError):
        pass
    return []


def _save_session_log(
    ctx: _Context, entry_id: str, label: str, script: str, outcome: _Outcome
) -> dict[str, Any]:
    """tan-cli#1458: every J-Link session of a Flow D run leaves its transcript under
    `flash-logs/` (`alif_mram_jlink-<core>-<label>-<UTC>.log`), not only the write's.
    `{"transcriptPath": ...}` or `{"transcriptError": ...}`; never raises."""
    try:
        return {"transcriptPath": _write_transcript(
            _flow_d_log_path(ctx.build_root, f"{entry_id}-{label}"),
            f"# tan flash {FLOW_D_METHOD}[{entry_id}] {label} session rc={outcome.returncode}\n"
            f"## J-Link Commander script\n{_DISABLE_FW_UPDATE}{script}\n"
            f"## stdout\n{outcome.stdout}\n## stderr\n{outcome.stderr}\n",
        )}
    except OSError as err:
        return {"transcriptPath": None, "transcriptError": str(err)}


def _flow_d_confirm_boot(
    plan: FlashPlan,
    ctx: _Context,
    report: dict[str, Any],
    probe_guard: "_ProbeGuard | None",
    jlink_exe: str | None = None,
    image_ranges: Sequence[tuple[int, int]] = (),
    entry_id: str = "entry",
    uptime: UptimeProbe | None = None,
    write_ended: float | None = None,
) -> bool:
    """tan-cli#1453: J-Link could not HALT the core after the PIN reset (an app that
    quickly enters WFI/STOP gates the debug domain), which says nothing about whether
    the image booted. Ask without halting: a fresh read-only session reads DHCSR, whose
    sticky S_RESET_ST bit (core not halted or locked up) proves a reset happened. PC samples
    (DWT_PCSR) inside the new image's range prove nothing (the replaced image shares it,
    tan-cli#1537) and only set `coreRunning`. tan-cli#1539: with `uptime` (the ELF's tick
    counter), the same session also reads it a few times without halting; a small, increasing
    value no larger than the time elapsed since the write proves a boot after it
    (`reset: "booted"`, `resetConfirmedBy: "uptime"`; not that the PIN reset took). True, and
    the `jlink` block says so, only on that proof; S_SLEEP / S_RETIRE_ST alone only set
    `coreRunning` (they are also the old image idling); any failure to ask leaves the reset
    unconfirmed. Never raises, never writes."""
    block = report.setdefault("jlink", {})
    if plan.jlink_script is None:
        return False
    try:
        script = nohalt_probe_script(
            plan.jlink_script, uptime_script_lines(uptime) if uptime else ()
        )
    except ValueError:
        return False
    probe = _execute(
        dataclasses.replace(plan, jlink_script=script),
        True, ctx.venv_bin, ctx.workspace, probe_guard, jlink_exe=jlink_exe,
    )
    probe_ended = _now()
    from tan.commands.flash_write_guard import ended

    if probe_guard is not None and probe_guard.tripped:  # the session was not started
        block["bootProbe"] = {  # `ended`: false when the listing ran into the time limit
            "performed": False, "dhcsr": None, "ended": not ctx.stopped_by, "trouble": [],
            "reason": probe_guard.tripped}
        return False
    done = ended(probe, ctx, entry_id, STOP_CHECK)
    text = f"{probe.stdout}\n{probe.stderr}"
    saved = _save_session_log(ctx, entry_id, "bootprobe", script, probe)
    value = dhcsr_in(text) if probe.success and done else None
    trouble = probe_trouble(text)
    block["bootProbe"] = {
        "performed": True, "dhcsr": None if value is None else f"0x{value:08X}",
        "ended": done, "trouble": list(trouble), **saved,
    }
    if trouble or not done:
        return False  # reset or halted by the probe itself, or no proven end: DHCSR says nothing
    block["coreRunning"] = dhcsr_core_running(value)
    samples = pcsr_samples(text)
    block["bootProbe"]["pcsr"] = [f"0x{x:08X}" for x in samples]
    block["bootProbe"]["imageRanges"] = [[f"0x{lo:08X}", f"0x{hi:08X}"] for lo, hi in image_ranges]
    if dhcsr_confirms_reset(value):
        block.update(
            reset="pin-reset", resetConfirmedBy="dhcsr", dhcsr=f"0x{value:08X}",
            witness=f"DHCSR 0x{value:08X}, S_RESET_ST set",
            resetNote="the halt after the reset failed, but DHCSR (read without halting) shows "
            "S_RESET_ST set with S_HALT and S_LOCKUP clear: a reset happened and the core runs.",
        )
        return True
    if uptime is not None and write_ended is not None:
        block["bootProbe"]["uptime"], confirmed = uptime_evidence(
            text, uptime, probe_ended - write_ended
        )
        if confirmed:
            block.update(confirmed)
            return True
    # tan-cli#1537: PC samples (DWT_PCSR) inside the new image's range are NOT proof of a boot.
    # An image previously linked at the same slot0 address covers most of the same range, and
    # tan holds no pre-write copy of it, so the old image idling produces the same samples. Telling
    # them apart would need an extra pre-write J-Link read of slot0; instead the claim is dropped:
    # in-range samples only show the core runs *some* code from that range (`coreRunning`), and the
    # reset stays `unconfirmed`. Only S_RESET_ST (above) proves a reset happened.
    halted = value is not None and bool(value & (DHCSR_S_HALT | DHCSR_S_LOCKUP))
    if not halted and pcsr_in_ranges(samples, image_ranges):
        block["coreRunning"] = True
        block["bootProbe"]["pcsrInImageRange"] = True
        block["resetNote"] = (
            "every PC sample (DWT_PCSR, read without halting) lies inside the flashed image's "
            "range, but an image previously linked there produces the same samples: the new "
            "image is not proven to run, and the PIN reset is not proven."
        )
    return False


@dataclass(frozen=True)
class _InlineReadback:
    """The write session with its read-back inside it (tan-cli#1458): the combined Commander
    script, the regions it reads (`address, size, path, recorded sha256`), their temp
    destinations and the temp directory to remove."""

    script: str
    regions: list[tuple[str, int, str, Any]]
    dests: list[str]
    tmp: str


def _flow_d_inline_readback(
    plan: FlashPlan, writes: list[dict[str, Any]], tail: bool = True
) -> "_InlineReadback | None":
    """Build the combined write + halt + savebin + reset session, or `None` (nothing to read
    back, or the script has no reset tail) so the caller falls back to a fresh-session read."""
    regions = [(w["address"], w["size"], w["path"], w.get("sha256")) for w in writes if w.get("size")]
    if not regions or plan.jlink_script is None:
        return None
    try:  # hash BEFORE the write: a setools scratch file may be gone by the time it is judged
        regions = [(a, n, p, h or sha256_of(p)) for (a, n, p, h) in regions]
    except OSError:
        return None
    tmp = tempfile.mkdtemp(prefix="tan-readback-")
    dests = [os.path.join(tmp, f"region{i}.bin") for i in range(len(regions))]
    try:
        script = combined_script(
            plan.jlink_script, [(a, n, d) for (a, n, _p, _h), d in zip(regions, dests)], tail
        )
    except (ValueError, FlashPlanError):
        shutil.rmtree(tmp, ignore_errors=True)
        return None
    return _InlineReadback(script, regions, dests, tmp)


def _flow_d_inline_verdict(
    block: dict[str, Any], outcome: _Outcome, inline: _InlineReadback, no_reset: bool = False
) -> tuple[str, str] | None:
    """Judge the dumps the combined session wrote. A match is `insession-readback` (J-Link may
    serve the read from its flash cache); `readback-verified` needs the fresh-session confirm."""
    block["readbackMode"] = "in-session"
    return _readback_verdict(
        block, inline.regions, inline.dests, verification=VERIFICATION_INSESSION,
        note=VERIFICATION_INSESSION_NORESET_NOTE if no_reset else VERIFICATION_INSESSION_NOTE,
    )


def _verifies_passed(outcome: _Outcome, plan: FlashPlan) -> dict[str, int]:
    """tan-cli#1458 review: how far a failed combined session came, from J-Link's own
    "Verify successful." lines. What the board holds comes from the read-back after it
    (tan-cli#1712)."""
    wanted = sum(1 for l in (plan.jlink_script or "").splitlines() if l.startswith("verifybin "))
    return {
        "passed": f"{outcome.stdout}\n{outcome.stderr}".count("Verify successful."),
        "expected": wanted}


def _flow_d_fresh_confirm(
    plan: FlashPlan,
    ctx: _Context,
    report: dict[str, Any],
    inline: _InlineReadback,
    probe_guard: "_ProbeGuard | None",
    jlink_exe: str | None,
    entry_id: str,
) -> None:
    """After the combined session, a short FRESH `savebin` session. A match upgrades
    `insession-readback` to `readback-verified`. It never fails the entry: the app may already be
    in STOP (tan-cli#1450), so an unreachable target keeps `insession-readback` with an info note,
    and a full-length difference is a warning (the in-session read matched, so it may be low-power
    garbage or a real fault). Reported as `jlink.freshReadback` and
    `flash.readback-fresh-unconfirmed`."""
    block = report.setdefault("jlink", {})
    scratch: dict[str, Any] = {}
    writes = [{"address": a, "size": n, "path": p, "sha256": h} for (a, n, p, h) in inline.regions]
    failure = _flow_d_readback(
        plan, None, ctx, writes, {"jlink": scratch}, probe_guard, jlink_exe, entry_id=entry_id  # type: ignore[arg-type]
    )
    info: dict[str, Any] = {"transcript": scratch.get("readbackSession", {}).get("transcriptPath")}
    if failure is None:
        block["verification"] = VERIFICATION_READBACK
        block["verificationNote"] = VERIFICATION_READBACK_NOTE
        info["state"] = "verified"
    elif failure[0] == "flash.readback-mismatch":
        info.update(state="differs", message=new_session_differs(
            _other_data_at(scratch["readback"]["regions"]), ctx.no_reset))
    else:
        info.update(
            state="unreachable", reason=scratch.get("readback", {}).get("reason") or failure[1],
            message=readback_unfinished() if ctx.stopped_by else new_session_unreadable())
    if ctx.no_reset and (ctx.stopped_by or info["state"] == "differs"):
        block["resetNote"] = no_reset_note(False)  # the note of a good write advises a reset
    block["freshReadback"] = info


def _flow_d_readback_unreachable(
    block: dict[str, Any], why: str, regions: list[dict[str, Any]] | None = None
) -> tuple[str, str]:
    """tan-cli#1450: the read-back could not READ the chip, which says nothing about what
    the chip holds -- so it is `flash.readback-failed` ("nothing was compared"), never a
    mismatch that advises a re-flash."""
    block["readback"] = {"performed": False, "reason": "target unreachable (low-power?)"}
    if regions is not None:
        block["readback"]["regions"] = regions
    return (
        "flash.readback-failed",
        f"target unreachable (low-power?): {why}, so nothing was compared. This is NOT "
        "evidence the write failed -- do not re-flash on it. Wake the target (reset or "
        "power-cycle it) and read the regions back again.",
    )


def _flow_d_readback(
    plan: FlashPlan,
    outcome: _Outcome,
    ctx: _Context,
    writes: list[dict[str, Any]],
    report: dict[str, Any],
    probe_guard: "_ProbeGuard | None",
    jlink_exe: str | None = None,
    entry_id: str = "entry",
) -> tuple[str, str] | None:
    """A FRESH-session read-back (`savebin`, no reset, no run): `None` when every region
    matches (the `jlink` block is upgraded to `readback-verified`); else
    `(issue_code, message)`. Used by `--raw` (tan-cli#1446) and as Flow D's fallback when no
    in-session read-back can be built (tan-cli#1458: Flow D reads inside the write session,
    because J-Link's `exit` resumes the core between two sessions).

    It spawns through `_execute` with the SAME `probe_guard` the write used, so the
    probe-selection verification runs again immediately before this spawn; a guard refusal
    comes back as its own `flash.probe-*` code."""
    block = report.setdefault("jlink", {})
    regions = [
        (w["address"], w["size"], w["path"], w.get("sha256")) for w in writes if w.get("size")
    ]
    if not regions or plan.jlink_script is None:
        block["readback"] = {"performed": False, "reason": "no readable written region"}
        return "flash.readback-failed", "no written region to read back"
    tmp = tempfile.mkdtemp(prefix="tan-readback-")
    try:
        dests = [os.path.join(tmp, f"region{i}.bin") for i in range(len(regions))]
        try:
            script = readback_script(
                plan.jlink_script, [(a, n, d) for (a, n, _p, _h), d in zip(regions, dests)],
            )
        except (ValueError, FlashPlanError) as err:
            block["readback"] = {"performed": False, "reason": str(err)}
            return "flash.readback-failed", f"could not build the read-back session: {err}"
        read = _execute(
            dataclasses.replace(plan, jlink_script=script),
            True, ctx.venv_bin, ctx.workspace, probe_guard, jlink_exe=jlink_exe,
        )
        if probe_guard is not None and probe_guard.tripped:
            block["readback"] = {"performed": False, "reason": probe_guard.tripped}
            return f"flash.probe-{probe_guard.tripped_code}", probe_guard.tripped
        from tan.commands import flash_write_guard as write_guard

        good = outcome is None or outcome.success  # tan-cli#1712: also called after a failed write
        done = write_guard.ended(read, ctx, entry_id, STOP_CHECK if good else STOP_JLINK)
        block["readbackSession"] = _save_session_log(ctx, entry_id, "readback", script, read)
        if not done:
            block["readback"] = {"performed": False, "reason": write_guard.no_end(read, "read-back")}
            return "flash.readback-failed", readback_unfinished()
        if not read.success:
            block["readback"] = {"performed": False, "reason": _capture_tail(read) or "session failed"}
            if target_unreachable(f"{read.stdout}\n{read.stderr}"):
                return _flow_d_readback_unreachable(block, "the session could not read memory")
            return (
                "flash.readback-failed",
                "J-Link reported a good write, but the fresh read-back session "
                f"failed: {_capture_tail(read) or 'no output'}",
            )
        return _readback_verdict(block, regions, dests)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _short(region: dict[str, Any]) -> bool:
    actual = str(region["sha256Actual"])
    return actual.startswith("short-read:") or actual == "missing"


def _other_data_at(regions: list[dict[str, Any]]) -> list[str]:
    """The regions whose full-length dump differs, which is a real mismatch."""
    return [r["address"] for r in regions if not r["match"] and not _short(r)]


def _readback_verdict(
    block: dict[str, Any],
    regions: list[tuple[str, int, str, Any]],
    dests: list[str],
    verification: str = VERIFICATION_READBACK,
    note: str = VERIFICATION_READBACK_NOTE,
) -> tuple[str, str] | None:
    """Compare the dumps with the recorded hashes. A full-length dump that differs is a
    mismatch whatever else happened; "unreachable" only when no region came back full-length."""
    results = []
    for (address, size, path, known), dest in zip(regions, dests):
        expected = known or sha256_of(path)
        try:
            actual = sha256_of(dest) if os.path.getsize(dest) == size else None
            if actual is None:
                actual = f"short-read:{os.path.getsize(dest)}"
        except OSError:
            actual = "missing"
        results.append(
            {"address": address, "size": size, "sha256Expected": expected,
             "sha256Actual": actual, "match": actual == expected}
        )
    ok = all(r["match"] for r in results)
    block["readback"] = {"performed": True, "ok": ok, "regions": results}
    mismatched = _other_data_at(results)
    if mismatched:
        return "flash.readback-mismatch", write_differs(mismatched)
    if any(_short(r) for r in results):
        return _flow_d_readback_unreachable(block, "J-Link returned no data", results)
    block["verification"] = verification
    block["verificationNote"] = note
    return None


def _flow_d_preflight(
    inputs: FlashInputs,
    venv_bin: Path | None = None,
    workspace: str | None = None,
    method: str = FLOW_D_METHOD,
    *,
    read_device: str | None = None,
    probe_guard: "_ProbeGuard | None" = None,
    facts: dict[str, Any] | None = None,
    jlink_exe: str | None = None,
    outcome_out: list[_Outcome] | None = None,
) -> str | None:
    """Connect read-only with the manifest's ATTACH device profile and confirm
    the SW-DP IDR before any write. Returns a refusal message, or `None`
    to proceed.

    Written to be shared by more than one backend, not one copy per backend
    (tan-cli#520): `method` selects which backend a refusal names, and both
    `method` and `read_device` are threaded straight through to
    `flow_d_preflight_script`/`validate_flow_d_preflight_args`, the ONE
    definition of this preflight's shape. `method` defaults to `FLOW_D_METHOD`
    and `read_device` to `None` so every existing Flow D call site is
    unaffected. `read_device`: for a caller with an ALREADY-RESOLVED write
    device (`FlashPlan.preflight_device`) -- passing it arms the preflight off
    `flash_args.expect_dpidr` ALONE, for a backend with no separate
    preflight-only device field the way Flow D's `jlink_device` is (see
    `validate_flow_d_preflight_args`'s `require_device_key`). `swd_probe`'s
    J-Link arm was the one caller that passed `read_device` until tan-cli#732
    removed the backend; both parameters stay for the next one.

    ABSENT-BY-DEFAULT, on purpose: a manifest that declares BOTH no `expect_dpidr`
    AND no attach-profile `jlink_device` gets no preflight, because tan has no
    hardware knowledge to supply either value and a wrong expected ID would
    refuse every good board. Any other combination -- one present without the
    other, or either present but null/empty -- refuses instead of silently
    dropping the check (see `validate_flow_d_preflight_args`). Both come from
    `flash_args`.

    Capture is forced on regardless of output mode: the whole point is to READ
    the connect banner, and letting it stream would both lose the value and put
    probe output in the transcript ahead of the decision it drives.

    `venv_bin`/`workspace` (tan-cli#289 review): the same run-wide
    venv-bin-dir / west-topdir `_flash_entry` threads into `_execute` for the
    real write. Without these this probe was PATH-only while the tool gate at
    its call site is PATH-or-venv, so a venv-only J-Link host passed the gate
    and then refused HERE with a confusing "no J-Link binary on PATH" -- the
    "Unreachable via `_flash_entry`" comment below is the invariant this
    restores, not just documents.

    `outcome_out` (tan-cli#1712): the spawned session's `_Outcome` is appended to it, so the
    caller can check that J-Link has ended."""
    try:
        prepared = flow_d_preflight_script(inputs, method, read_device=read_device)
    except FlashPlanError as err:
        return str(err)
    if prepared is None:
        return None
    script, expected = prepared
    # tan-cli#795: `expect_dpidr` must be a full 32-bit SW-DP ID (8 hex
    # digits) before it is trusted to disarm the write below. That width rule
    # is enforced by `validate_flow_d_preflight_args` itself (`flash_plan.py`,
    # beside its `validate_address` call), which `flow_d_preflight_script`
    # already called just above to build `prepared` -- so a truncated
    # `expected` never reaches this point at all; it raised `FlashPlanError`,
    # caught above, before `prepared` was ever assigned.
    # tan-cli#520 REVIEW, minor 3: Flow D's refusal text named its write
    # target explicitly ("write MRAM") before this function served a second
    # backend; a bare generalisation to backend-neutral "write" would have
    # SILENTLY changed wording a bench operator reads, with nothing pinning
    # the string to catch it. Branched on `method` instead, so Flow D's exact
    # original wording is byte-for-byte unchanged and a future second backend
    # can get its own correct noun.
    words = flow_d_wording(method, writes_mram=method == FLOW_D_METHOD)
    verb, onto, prefix = words.verb, words.onto, words.prefix
    # tan-cli#1336: never from the project venv -- the run's trusted J-Link.
    binary = jlink_exe  # resolved ONCE by the caller; never re-resolved here
    if binary is None:
        # Unreachable via `_flash_entry`: the tool gate already required
        # JLinkExe/JLink to be available PATH-or-venv (`_tool_available`,
        # same as the probe above), and kept because the alternative to a
        # refusal here would be proceeding to the WRITE with the identity
        # unconfirmed.
        return f"{method}: {_NO_TRUSTED_JLINK} (needed for the DPIDR preflight)"
    # The child keeps its IDENTITY as argv[0] (what its own banner prints); the trusted
    # absolute path is pinned through `executable=` below.
    spawned, on_path_bin = [os.path.basename(binary)], None
    # tan-cli#567: and the program is then PINNED to an absolute location via
    # `executable=`, exactly as `_execute` does for the write itself -- this
    # probe is the step that decides WHICH BOARD is about to be written, so a
    # project-supplied `JLinkExe.exe` here would answer the identity question
    # with a value of its own choosing and then hand tan a green light. The
    # child's own `argv[0]` is left as `spawned[0]` for the same reason as in
    # `_execute`: it is what the tool prints in its own banner, which this
    # function then READS. `unresolved` is not reachable via `_flash_entry`
    # (the `binary is None` gate above already required PATH-or-venv
    # availability through the same lookup) but is answered rather than
    # asserted: an `assert` is stripped by `-O`, and the fallback must never be
    # "spawn it bare anyway".
    resolved = [binary]
    # No `-ExitOnError`: a failed connect is the SIGNAL being read here, not an
    # error to abort the probe on.
    extra_env = None
    if probe_guard is not None:
        # tan-cli#1312: the preflight is a JLinkExe spawn too -- verified first.
        guard_refusal = _probe_guard_refusal(
            probe_guard, binary, venv_bin, workspace, reuse_fresh=True
        )
        if guard_refusal is not None:
            return guard_refusal
        extra_env = probe_guard.env()
    extra = {"extra_env": extra_env} if extra_env else {}
    outcome = _spawn_jlink([spawned[0], "-NoGui", "1", "-CommanderScript"], script, True,
                           _PREFLIGHT_TIMEOUT_S, on_path_bin, workspace, resolved[0], **extra)
    if outcome_out is not None:
        outcome_out.append(outcome)
    banner = f"{outcome.stdout}\n{outcome.stderr}"
    if _dp_id_matches(expected, banner):
        if facts is not None:
            # tan-cli#1321: the SW-DP ID this run ACTUALLY read, for the envelope.
            facts["dpidr"] = _dp_id_value(banner)
            facts["expectedDpidr"] = expected
        return None
    if not banner.strip():
        return (
            f"{prefix}the read-only DPIDR preflight produced no output "
            f"({outcome.stderr.strip() or 'probe silent'}); refusing to {verb} "
            "without confirming which board is attached."
        )
    # `expected` is confirmed absent (checked above) -- but "absent" covers two
    # measurably different banners (tan-cli#312): a connect that DID reach a
    # board and reported some OTHER SW-DP ID (a real wrong-board / wiring /
    # probe-selection problem), and a connect that reported no ID at all
    # (measured on the rc3 bench: the probe still re-enumerating a few seconds
    # after a prior `JLinkExe` close -- same probe, same cable, same
    # `jlink_serial`, and nothing wrong with either). Both used to get the
    # SAME wiring-and-jlink_serial sentence, which sent a user re-checking
    # cables that were never the problem.
    #
    # Conservative on purpose: the "no ID at all" message below asserts the
    # wiring is FINE, so it is only used when BOTH signals agree -- no
    # DP-ID-shaped token anywhere in the banner, AND the banner carries
    # SEGGER's own "the probe itself refused" wording. Anything the detector
    # cannot place that confidently keeps the original sentence rather than
    # guessing the wiring is innocent.
    if not _dp_id_reported(banner) and _connect_failed_outright(banner):
        return (
            f"{prefix}the read-only DPIDR preflight's connect reported no "
            f"SW-DP ID at all (expected {expected}) -- refusing to {onto} an "
            "unidentified board. This looks like the J-Link probe still "
            "re-enumerating after a previous JLinkExe session closed, not a wiring "
            "or probe-selection problem -- wait a couple of seconds and retry."
        )
    # tan-cli#373 (regression in #369): this point is reached by FOUR distinct
    # banners, and only ONE of them is the cloned-serial mismatch #369 was
    # filed over -- a board DID answer, with a DIFFERENT SW-DP ID than
    # expected. #369's rewrite gave all four this one sentence, silently
    # deleting the original wiring/`jlink_serial` advice for the other three
    # (an unrecognised banner shape, and the two `_CONNECT_FAILED_TARGET_RE`
    # shapes -- an unplugged ribbon's "Cannot connect to target." and a
    # refused `jlink_serial`'s "Cannot connect to J-Link.") even though #369
    # scoped itself explicitly to the wrong-DP-ID case alone.
    if _dp_id_reported(banner):
        # A real board answered but with a DIFFERENT SW-DP ID than expected --
        # the bench mismatch #369 actually measured. A USB serial can be
        # CLONED across two separate physical probes (a real OEM J-Link clone
        # measured sharing one with a different probe on a different board
        # entirely), so `jlink_serial` alone cannot disambiguate them even
        # when set -- `JLinkExe` selects by serial only, with no USB-port
        # selector. The SW-DP ID this preflight already reads IS the true
        # per-silicon discriminator; this remediation says so instead of
        # pointing at the one field that cannot fix this.
        # tan-cli#512, secondary: name the ACTUAL SW-DP ID this connect just read,
        # not only the expected one -- on a bench where a USB serial is CLONED
        # across two physical probes (measured: `603000869` answers both a real
        # AEN E8 at `0x4C013477` and another board at `0x0BE12477`), the actual ID
        # is the single most useful datum for working out which board actually
        # answered. `_dp_id_value` reuses the exact regex `_dp_id_reported` just
        # matched on this same banner, so it cannot fail to find a value here.
        actual = _dp_id_value(banner) or "an ID this preflight could not parse back out"
        return (
            f"{prefix}expected SW-DP IDR {expected} was not reported on connect "
            f"-- the probe reported {actual} instead. Refusing to {onto} an "
            f"unidentified board. {words.wrong_board}"
        )
    # An unrecognised banner, or a genuine TARGET-level connect refusal (no DP
    # ID was even read to compare against the cloned-serial case above) --
    # `jlink_serial` pinning a probe IS the actual fix here when it is unset
    # on a multi-probe host (tan-cli#353), so the original sentence survives
    # for BOTH -- conservative by design (tan-cli#312 review): a banner
    # neither `_DP_ID_RE` nor `_CONNECT_FAILED_TARGET_RE`/`_CONNECT_FAILED_RE`
    # recognises is not confidently "wiring is fine" either, so this must not
    # guess a softer diagnosis than the genuine target-refusal case gets.
    #
    # tan-cli#795 review, minor: the two ARE distinguishable, though -- a real
    # `Cannot connect to target.`/`Cannot connect to J-Link.` (this preflight
    # DID read a SEGGER refusal, just not a DP-ID-shaped one) is a confirmed
    # target-level problem, while a banner matching neither RE at all is one
    # this preflight could not parse in the first place. Naming that
    # difference (remediation UNCHANGED either way -- still refuse, still
    # point at jlink_serial/wiring) avoids reading "Check the probe
    # selection" as a diagnosis when it is really "this preflight doesn't
    # know what it read."
    if _CONNECT_FAILED_TARGET_RE.search(banner) is None:
        return (
            f"{prefix}expected SW-DP IDR {expected} was not reported on connect, "
            "and this preflight could not recognise the connect banner at all "
            f"-- refusing to {onto} an unidentified board. {words.selection}"
        )
    return (
        f"{prefix}expected SW-DP IDR {expected} was not reported on connect "
        f"-- refusing to {onto} an unidentified board. {words.selection}"
    )


def _yocto_wic_block_device_refusal(
    target: str, stat_fn: Callable[[str], os.stat_result] = os.stat
) -> str | None:
    """tan-cli#487, defect 1's second tier: `flash_plan._resolve_dev_root` is
    PURE (lexical `..`-collapse only), so a real, EXISTING regular file that
    merely lives under a genuine `/dev/` subtree (`/dev/shm/<name>`) passes
    it clean. This runs here, in the IO half, right before the real
    (non-`planning_only`) spawn: `os.stat` (follows a symlink to its real
    target, so `/dev/disk/by-id/...` still passes) must show `stat.S_ISBLK`,
    or refuse.

    Ported from alp-sdk's `_require_block_device` (`scripts/flash_backends/
    yocto_wic.py`, security fix 3aa65cd7 / #1112) with ONE divergence:
    alp-sdk refuses when the target cannot be stat'd at all, including
    "does not exist"; this fails OPEN there instead -- NARROWLY, since
    tan-cli#487's review (finding 1): a blanket fail-open on ENOENT let a
    typo'd `flash_args.target` (`/dev/shm/sdb` for `/dev/sdb`) `dd` a
    multi-GB image into a BRAND-NEW file under a real `/dev/` subtree at
    `ok:true`, and the same hole reached a dangling symlink under `/dev/`
    (its target may resolve outside `/dev/` entirely) and `/dev/x/../sdb`
    through a symlinked `/dev/x` (the kernel resolves that `..` against
    `/dev/x`'s REAL target, not `/dev`, so a lexical-only guard cannot see
    where it actually lands). The fail-open now applies ONLY when `target`'s
    own parent directory is `_DEV_ROOT` itself (`posixpath.dirname`, on the
    ORIGINAL string -- deliberately not lexically `..`-collapsed first, since
    collapsing is exactly what lets the `/dev/x/../sdb` shape masquerade as
    "parent is /dev"): tan's own
    `test_a_real_spawn_diffs_including_the_captured_failure_tail` (a FROZEN
    oracle-parity fixture under `python/tests/parity/`, which may not move)
    spawns a real `dd` against `flash_args.target: /dev/sdb` specifically
    BECAUSE that device does not exist on any host the suite runs on -- its
    subject is `dd`'s own captured failure opening the missing SOURCE
    artefact, not hardware presence -- and `/dev/sdb`'s parent IS `/dev`
    itself, the devtmpfs root, where "does not exist" genuinely means "not
    plugged in". Every other shape now refuses instead: a target that does
    not exist cannot be an EXISTING file this write clobbers either way,
    which is the data-loss case this gate exists for, but a deeper `/dev/`
    subtree or a traversal through a symlink cannot tell "not plugged in
    yet" from a typo or an escape -- and that ambiguity is refused, not
    guessed. A target that DOES exist still `stat`s successfully and still
    refuses on `not stat.S_ISBLK(mode)` below regardless of where it lives.

    `stat_fn` defaults to the real `os.stat`, injected only so a test can
    simulate a block device without monkeypatching the process-wide
    `os.stat` -- which pytest's own internals also call.
    """
    try:
        mode = stat_fn(target).st_mode
    except FileNotFoundError:
        if posixpath.dirname(target) == _DEV_ROOT:
            return None
        return (
            f"yocto_wic: refusing target '{target}' -- does not exist, and its "
            "parent is not /dev itself, so this cannot tell 'device not "
            "plugged in yet' from a typo, a dangling symlink, or a traversal "
            "that resolves outside /dev/ -- refusing rather than letting the "
            "write create a new file there."
        )
    except OSError as err:
        return f"yocto_wic: refusing target '{target}' -- cannot stat it: {err}."
    if not stat.S_ISBLK(mode):
        return (
            f"yocto_wic: refusing target '{target}' -- not a block device. Regular "
            "files are not a supported flash target for this backend."
        )
    return None


# ── the command ─────────────────────────────────────────────────────────────


def _run(
    app_path: str,
    build_root_arg: str | None,
    sdk_root_arg: str | None,
    board_yaml: str | None,
    core: str | None,
    helper: str | None,
    dry_run: bool,
    skip_missing_tools: bool,
    capture: bool,
    cwd: str,
    setools_dir_arg: str | None = None,
    recover: bool = False,
    confirm_flag: bool = False,
    atoc_unqueryable: bool = False,
    replace_atoc: bool = False,
    probe_serial: str | None = None,
    probe_usb_path: str | None = None,
    enumerate_probes: Callable[[], Any] | None = None,
    no_device_config: bool = False,
    readback: bool = False,
    no_reset: bool = False,
    jlink_path: str | None = None,
    target_host: str | None = None,
    target_partition: str | None = None,
    ram: bool = False,
    ram_console: bool = False,
    ram_wait: float = 1.5,
    assume_he: bool = False,
    ram_watch: tuple[str, ...] = (),
    raw: tuple[str, ...] = (),
    ram_result_gate: bool = True,
) -> tuple[ExitCode, dict[str, Any], list[Issue], list[str], SdkInfo | None]:
    """Everything between argument parsing and the envelope. Returns
    `(exit_code, data, issues, text_lines, sdk)`."""
    app_dir = _abs_join(cwd, app_path)
    if build_root_arg is not None:
        build_root = (
            build_root_arg if os.path.isabs(build_root_arg) else _abs_join(cwd, build_root_arg)
        )
    else:
        build_root = _abs_join(app_dir, "build")

    # Anchored on the WORKSPACE root, never on `app_dir` -- see `workspace_root`.
    # `broken_project_pin`/`foreign_global_default_for` no longer travel past
    # `sdk` here -- `flash` resolves the SAME pair again and turns it into
    # issues ONCE, after every return this function can take (tan-cli#464).
    sdk_resolution = _resolve_sdk(sdk_root_arg, cwd)
    resolved_sdk = sdk_resolution.path
    tier = sdk_resolution.tier
    sdk = (
        SdkInfo.from_resolution(resolved_sdk, sdk_resolution) if resolved_sdk is not None else None
    )
    # tan-cli#487, defect 3 (review finding 4): absolutised ONCE, right after
    # `resolved_sdk` reaches the envelope's `sdk.root` above -- oracle-
    # parity-pinned to report a relative `--sdk-root` LITERALLY (e.g.
    # `"./sdk"`), so `resolved_sdk` itself must stay untouched; `sdk_root_abs`
    # is the absolutised value every OTHER consumer uses instead. The
    # original tan-cli#487 fix absolutised only the artefact-resolution half
    # (`ctx.sdk_root`, further below) and missed `venv_bin_dir`/
    # `west_workspace_dir` just below THIS comment: both take a `sdk_root`
    # and walk `Path(sdk_root).parent` to find the workspace-wide `.venv`
    # (`find_workspace_venv`/`_zephyr_base_venv`), so a relative `--sdk-root
    # ../alp-sdk` produced a RELATIVE `../.venv/bin` -- `prepend_path` then
    # put that literal relative string on the spawned child's PATH, while
    # `_execute` spawns with `cwd=ctx.workspace` (the west topdir), not this
    # process's own cwd. The exact "validate one base, execute against
    # another" split defect 3 reports, one layer up from the artefact-path
    # half already fixed below -- so `sdk_root_abs` is computed HERE, before
    # every consumer that resolves anything under the SDK root, and reused
    # (not recomputed) for `ctx.sdk_root` at the bottom of this function.
    sdk_root_abs = (
        None
        if resolved_sdk is None
        else resolved_sdk
        if os.path.isabs(resolved_sdk)
        else _abs_join(cwd, resolved_sdk)
    )
    if resolved_sdk is None:
        # Faithful to the Python `find_sdk_root() is None` die: `buildRoot` is
        # reported EMPTY on this path, not the value computed above (verified
        # against the oracle).
        # tan-cli#1423: name where tan looked and the flag that fixes it.
        if sdk_root_arg is not None:
            # An explicit flag is terminal in `_resolve_sdk`: no other tier was
            # tried, so do not claim the ladder was searched.
            message = (
                f"Cannot locate alp-sdk root. `--sdk-root {sdk_root_arg}` is not an "
                "alp-sdk checkout (no `scripts/alp_project.py` under it)."
            )
        else:
            message = (
                f"Cannot locate alp-sdk root. {sdk_search_summary(Path(cwd))} "
                f"To fix it, {NO_SDK_NEXT_STEPS}."
            )
        return (
            ExitCode.RUNTIME_FAILURE,
            _data(""),
            [Issue("flash.sdk-root-not-found", "error", message)],
            [f"flash: {message}"],
            None,
        )

    # tan-cli#1405: `tan build --build-root X` writes `X/build/system-manifest.yaml`,
    # so the SAME `X` must work here -- `X/system-manifest.yaml` first, then
    # the nested spelling. The error names every path tried.
    tried = manifest_candidates(build_root)
    manifest_path = next((p for p in tried if _is_file(p)), tried[0])
    if not _is_file(manifest_path):
        message = (
            f"system-manifest.yaml not found at {' or '.join(tried)}; run "
            f"`tan build --project {app_path}` first."
        )
        return _error(build_root, "flash.manifest-not-found", message, sdk)
    # Relative artefact paths resolve against the manifest's own directory.
    build_root = os.path.dirname(manifest_path)
    try:
        text = _read(manifest_path)
    except OSError as err:
        # Unreadable, a DIRECTORY where a file was expected, a permission
        # denial. Same issue code the oracle uses for a read failure.
        return _error(build_root, "flash.manifest-not-found", f"{manifest_path}: {err}", sdk)
    try:
        manifest = parse_system_manifest(text)
    except ManifestError as err:
        return _error(build_root, "flash.manifest-invalid", f"{manifest_path}: {err}", sdk)

    # tan-cli#719: `--confirm` is the documented CLI half of the same gate the
    # env var already armed. OR-ed, not layered: the three spellings are
    # alternatives, and `confirm_gate_note` lists them in this order.
    force_confirm = confirm_flag or os.environ.get("ALP_FLASH_FORCE") == "1"
    # tan-cli#589. Read exactly like `ALP_FLASH_FORCE` one line up -- `== "1"`,
    # not truthiness, so an empty or `0` value is off and the two gates cannot
    # be armed by different spellings of the same intent.
    require_dpidr = os.environ.get(REQUIRE_DPIDR_ENV) == "1"
    # tan-cli#1252: `atoc_unqueryable` deliberately gets NO third line here.
    # The two reads above are a pattern that invites a matching
    # `ALP_FLASH_ATOC_UNQUERYABLE`; do not add one -- an env var is exported
    # once and then acknowledges every future write, including the unattended
    # ones, which is the habit alp-sdk#2025's own header warns against. Its
    # only two spellings are the `--atoc-unqueryable` flag and
    # `flash_args.atoc_unqueryable` (`flash_plan.atoc_replacement_acknowledged`).
    # tan-cli#1350: a project marked RAM-only (`diagnostics.link: itcm`) is
    # refused as a WHOLE plain `tan flash` run, before any write -- see
    # `ram_run_only_project_refusal`. A `--ram` run passes through this point
    # too (its branch is further down), so `ram` must be forwarded: without it
    # the rule refused the very `tan flash --ram --core <id>` its own message
    # recommends.
    ram_only_message = ram_run_only_project_refusal(
        [(s.core_id, s.flash_method) for s in manifest.slices], core, helper, ram=ram
    )
    if ram_only_message is not None:
        return (
            ExitCode.VALIDATION_FAILURE,
            _data(build_root),
            [Issue("flash.ram-run-only-project", "error", ram_only_message)],
            [ram_only_message],
            sdk,
        )
    plan = plan_flash_targets(manifest, core, helper)
    # tan-cli#1509: several signable alif_mram_jlink slices share ONE ATOC, else the
    # last write delists the others. Not for --raw/--ram, which never sign.
    targets = plan.targets if (raw or ram) else merge_flow_d_targets(plan.targets)
    left_out = () if (raw or ram) else left_out_flow_d(manifest, targets)

    # tan-cli#289/#59/#61: resolved ONCE for the whole run, keyed on the SAME
    # `app_dir` the oracle uses (`venv_bin_dir`/`west_workspace_dir` both walk
    # the filesystem, so doing this per-target would repeat that walk for
    # every slice/helper for no reason). `sdk_root_abs`, not `resolved_sdk`
    # (tan-cli#487 review finding 4) -- see that computation's own comment
    # above for why the relative form breaks this specific pair of callers.
    venv_bin = venv_bin_dir(app_dir, sdk_root_abs)
    workspace_dir = west_workspace_dir(app_dir, Path(sdk_root_abs))
    workspace = str(workspace_dir) if workspace_dir is not None else None

    text_lines: list[str] = []
    # No longer `sdk_resolution_issues(...)` here -- see the note above and
    # `flash`'s own call, the one place that pair is built now.
    issues: list[Issue] = []
    entries: list[dict[str, Any]] = []
    # Seeded with the status-refused slices: they never become a target, so they
    # cannot increment `failed` in the loop -- but a slice `tan build` reports
    # non-`ok` must still fail the overall run, not disappear into a clean exit.
    # `refused_skipped` is deliberately NOT folded in here -- see the loop
    # below and `TargetPlan.refused_skipped`.
    failed = len(plan.refused)
    flashed_anything = False

    for warning in plan.warnings:
        text_lines.append(warning)
        issues.append(Issue("flash.boot-order-unknown-core", "warning", warning))
    for refusal in plan.refused:
        text_lines.append(refusal)
        # error, not warning: the planner refused to select this slice's
        # (possibly stale) artefact for flashing at all, so `ok` must disagree
        # with a green exit code here exactly as a spawned flash failure does.
        issues.append(Issue("flash.slice-not-built", "error", refusal))
    for refusal in plan.refused_skipped:
        text_lines.append(refusal)
        # warning, not error, and NOT counted into `failed` below. Two shapes
        # land here: `tan build` already decided (via `executionPolicy`) not
        # to build this slice on this host -- e.g. no `bitbake` for a Yocto
        # slice on an MCU-only checkout -- and reported that decision; or the
        # slice is declared `os: "off"` in `board.yaml` (tan-cli#699), for
        # which `executionPolicy` never ran at all -- `tan build` never
        # considers an off core a candidate to build in the first place.
        # Either way, no customer who never asked for that slice to build
        # must see a red `tan flash` over it; the skip stays visible in the
        # envelope instead of being swallowed.
        issues.append(Issue("flash.slice-skipped", "warning", refusal))

    # tan-cli#487, defect 3: `resolved_sdk` itself stays untouched -- it
    # already reached the envelope's `sdk.root` above (`sdk = SdkInfo(
    # resolved_sdk, tier)`), which is oracle-parity-pinned to report a
    # relative `--sdk-root` LITERALLY (e.g. `"./sdk"`), so it must not be
    # absolutised there. `ctx.sdk_root` is a DIFFERENT consumer: its only
    # three readers (`resolve_artefact_path`, `_resolve_flow_d_atoc_address`,
    # `_resolve_flow_d_atoc_path`) join it onto a manifest-relative artefact
    # string and then check/read that path from DISK -- while `_execute`
    # spawns the flasher with `cwd=ctx.workspace` (the west topdir), not this
    # process's own cwd. A relative `sdk_root` there is validated with
    # `os.path.isfile` against ONE base (this process's cwd) and then read by
    # the spawned tool against ANOTHER (the topdir) -- the "validate one file,
    # write another" split the issue reports, common case an ordinary-looking
    # `--sdk-root ../alp-sdk` layout, dangerous case a stale same-named file
    # under the topdir gets flashed instead. `sdk_root_abs` -- computed ONCE,
    # up where `resolved_sdk` is resolved, per review finding 4 -- covers
    # every `_resolve_sdk` tier that can carry a relative path, not just
    # `--sdk-root` (`resolve_sdk_root_ladder_safe`'s `.alp/sdk-path`/
    # `~/.alp/sdk-default` pins are read verbatim too; `sdk_cmd._pointer_
    # target` does not absolutise either), and is reused below for
    # `venv_bin_dir`/`west_workspace_dir` too -- not recomputed here.

    ctx = _Context(
        sku=manifest.sku,
        build_root=build_root,
        sdk_root=sdk_root_abs,
        dry_run=dry_run,
        skip_missing_tools=skip_missing_tools,
        force_confirm=force_confirm,
        capture=capture,
        venv_bin=venv_bin,
        workspace=workspace,
        setools_dir=setools_dir_arg,
        require_dpidr=require_dpidr,
        recover=recover,
        # The RAW `--helper` argument, not a value derived from `plan.targets`:
        # `helper_flash_gate` needs to know the operator NAMED this entry, and a
        # manifest carrying exactly one helper produces the same target list
        # whether or not `--helper` was given (tan-cli#611).
        helper_filter=helper,
        atoc_unqueryable=atoc_unqueryable,
        replace_atoc=replace_atoc,
        probe_serial=probe_serial,
        probe_usb_path=probe_usb_path,
        no_device_config=no_device_config,
        project_dir=app_dir,
        readback=readback,
        no_reset=no_reset,
        jlink_path=jlink_path,
        target_host=target_host,
        target_partition=target_partition,
        ram=ram,
        ram_console=ram_console,
        ram_wait=ram_wait,
        ram_result_gate=ram_result_gate,
        ram_watch=ram_watch,
        raw=raw,
        assume_he=assume_he,
        left_out_slices=left_out,
        **({"enumerate_probes": enumerate_probes} if enumerate_probes is not None else {}),
    )
    if ram and raw:
        return _error(build_root, "flash.raw-invalid", "--raw writes MRAM; it cannot be combined with --ram.", sdk)
    if raw:
        # tan-cli#1446: a raw sector write targets exactly ONE slice (its J-Link part profile).
        slices = [t for t in plan.targets if t.kind == "slice"]
        if helper is not None or len(slices) != 1:
            return _error(
                build_root, "flash.raw-invalid",
                "tan flash --raw writes through exactly one slice's J-Link part profile: pick it "
                f"with --core <id> (and no --helper); {len(slices)} slice(s) matched.", sdk,
            )
        plan = dataclasses.replace(plan, targets=tuple(slices))
    if ram:
        # tan-cli#1313: Flow C RAM-runs exactly ONE slice; helpers are never RAM-run.
        slices = [t for t in plan.targets if t.kind == "slice"]
        if helper is not None or len(slices) != 1:
            return _error(
                build_root, "flash.ram-failed",
                "tan flash --ram RAM-runs exactly one slice: pick it with --core <id> "
                f"(and no --helper); {len(slices)} slice(s) matched.", sdk,
            )
        plan = dataclasses.replace(plan, targets=tuple(slices))
    if no_reset:
        # tan-cli#1445 review: refused BEFORE anything is flashed, so a multi-entry run cannot
        # flash a Flow D slice and only then reject a helper MCU or a west_flash slice.
        others = [
            t.id for t in plan.targets
            if t.kind != "slice" or (select_flash_method(t) or t.flash_method) != FLOW_D_METHOD
        ]
        if others:
            return _error(
                build_root, "flash.no-reset-invalid",
                "--no-reset only applies to a Flow D (alif_mram_jlink) write, but these entries "
                f"use another method or are helper MCUs: {', '.join(others)}. Narrow the run with "
                "--core <id>, or drop --no-reset.", sdk,
            )
    unsupported = [] if ram else _probe_selector_unsupported(plan.targets, ctx)
    if unsupported:
        return (
            ExitCode.RUNTIME_FAILURE,
            _data(build_root, [e.as_dict() for e, _ in unsupported]),
            [Issue("flash.probe-selector-unsupported", "error", m) for _, m in unsupported],
            [f"flash: {m}" for _, m in unsupported],
            sdk,
        )
    if target_host or target_partition:
        from tan.commands.flash_linux_mtd import ignored_options_note

        note = ignored_options_note(plan.targets, select_flash_method)
        if note:
            text_lines.append(note)
            issues.append(Issue("flash.linux-mtd-option-ignored", "warning", note))
    if replace_atoc and ram:
        # tan-cli#1267: a RAM-run writes nothing to MRAM, so there is no ATOC for
        # the override to apply to. Said out loud rather than dropped, the same
        # way `tan run` discloses a flag it will not act on.
        note = (
            "flash: --replace-atoc had no effect -- --ram loads the image into RAM "
            "and never writes the ATOC (it only acts on a Flow A MRAM write)."
        )
        text_lines.append(note)
        issues.append(Issue("flash.replace-atoc-ignored", "warning", note))
    if replace_atoc and not ram:
        # tan-cli#1267: one `--replace-atoc` must never override more than one
        # alif_flash write -- see `ambiguous_replace_message`. Refused before
        # anything is flashed, previews included.
        taking = entries_taking_the_flag(_west_candidates(plan.targets, ctx), ctx.sdk_root)
        if len(taking) > 1:
            message = ambiguous_replace_message(taking)
            text_lines.append(message)
            issues.append(Issue("flash.replace-atoc-ambiguous", "error", message))
            text_lines.append(f"flash: {failed + 1} failure(s).")
            return ExitCode.RUNTIME_FAILURE, _data(build_root, entries), issues, text_lines, sdk
    # ATOC section -> the entry of this run that wrote it (tan-cli#1267).
    written_by: dict[str, str] = {}
    co_rows: dict[int, list[dict[str, Any]]] = {}
    run_data: dict[str, Any] = {}
    for target in targets:
        if ctx.stopped_by:
            from tan.commands.flash_write_guard import not_started

            for entry in not_started(target, ctx):
                entries.append(entry.as_dict())
                text_lines.append(entry.message)
                issues.append(Issue("flash.entry-failed", "error", entry.message))
                failed += 1
            continue
        if raw:
            from tan.commands.flash_raw import run_raw_entry

            rc, entry, lines = run_raw_entry(target, ctx)
        elif ram:
            from tan.commands.flash_ram import ram_warnings, run_ram_entry

            rc, entry, lines = run_ram_entry(target, ctx)
        else:
            rc, entry, lines = _flash_entry(target, ctx, earlier_sections=dict(written_by))
            written_by.update({section: entry.id for section in entry.atoc_sections_written})
        text_lines.extend(lines)
        if (
            entry.probe is not None
            and entry.probe.get("visibleProbes") is None
            and entry.probe_refusal is None
        ):
            # tan-cli#1312: this host cannot enumerate USB (no sysfs), so the
            # selection above rests on J-Link's own ShowEmuList alone.
            unverified = (
                f"{entry.id}: this host cannot enumerate USB devices, so the J-Link "
                "selection was not cross-checked against sysfs; only the spawn-time "
                "ShowEmuList verification stands between this run and a wrong probe."
            )
            text_lines.append(unverified)
            issues.append(Issue("flash.probe-unverified", "warning", unverified))
        if (
            dry_run
            and entry.probe is not None
            and len(entry.probe.get("candidates", ())) > 1
            and entry.probe_refusal is None
        ):
            # tan-cli#1312: a PREVIEW never spawns, so it cannot run the
            # ShowEmuList verdict a real run will; but reporting plain ok for
            # a shared-serial selection would hide that the real run refuses
            # unless the JLinkExe on PATH is an isolating wrapper that attests
            # this exact port.
            required = (
                f"{entry.id}: serial {entry.probe.get('serial')} is shared by "
                f"{', '.join(entry.probe['candidates'])}; a real run will refuse "
                "(flash.probe-ambiguous) unless the JLinkExe on PATH is isolated to "
                f"{entry.probe.get('usbPath')} and prints TAN_PROBE_ISOLATED_USB_PATH="
                f"{entry.probe.get('usbPath')} in its ShowEmuList output. The preview "
                "does not run that check."
            )
            text_lines.append(required)
            issues.append(Issue("flash.probe-isolation-required", "warning", required))
        if entry.extra.get("linuxMtd", {}).get("tempFileRemoved") is False:
            message = (
                f"{entry.id}: the temp files {', '.join(entry.extra['linuxMtd']['tempFiles'])} "
                "could not be removed from the target's /tmp; delete them by hand."
            )
            text_lines.append(message)
            issues.append(Issue("flash.linux-mtd-cleanup-failed", "warning", message))
        if entry.recovery_armed:
            # tan-cli#611. Emitted BEFORE the entry's own outcome lines are
            # counted, and to both channels for the same reason `flash.dpidr-
            # preflight-unarmed` is: the operator running this does not pass
            # `--format json`, and the extension cannot key off prose. This is
            # not a warning that something went wrong -- the write is the
            # sanctioned bricked-device path -- it is the run stating, in the
            # transcript and in the envelope, that a normally-declined target
            # was authorised, on the one command that writes hardware.
            message = (
                f"{entry.id}: RECOVERY FLASH ARMED (--recover). This helper is "
                "programmed by Alp Lab in production; this path exists only to "
                "recover a bricked device, with Alp Lab-supplied binaries. A "
                "working device is updated over its OTA channel instead."
            )
            text_lines.append(message)
            issues.append(Issue("flash.recovery-flash-armed", "warning", message))
        # A failed entry used to land only in `data.entries[].message`; `issues`
        # is the channel `--format json` consumers key error rendering off, so
        # `ok:false` must never ship with an empty issues list.
        if rc > 0:
            # tan-cli#1312: probe-selection refusals, literal `Issue` calls for
            # the same static-gate reason as the ATOC one below.
            if entry.probe_refusal == "ambiguous":
                issues.append(Issue("flash.probe-ambiguous", "error", entry.message))
            elif entry.probe_refusal == "not-found":
                issues.append(Issue("flash.probe-not-found", "error", entry.message))
            elif entry.probe_refusal == "verify-failed":
                issues.append(Issue("flash.probe-verify-failed", "error", entry.message))
            elif entry.probe_refusal == "selector-conflict":
                issues.append(Issue("flash.probe-selector-conflict", "error", entry.message))
            elif entry.issue_code == "flash.mram-image-not-mram-linked":
                # tan-cli#1371: a literal `Issue(...)` for the static code gate.
                issues.append(Issue("flash.mram-image-not-mram-linked", "error", entry.message))
            elif entry.issue_code == "flash.ram-image-not-ram-linked":
                issues.append(Issue("flash.ram-image-not-ram-linked", "error", entry.message))
            elif entry.issue_code == "flash.ram-core-unconfirmed":
                issues.append(Issue("flash.ram-core-unconfirmed", "error", entry.message))
            elif entry.issue_code == "flash.ram-core-unsupported":
                issues.append(Issue("flash.ram-core-unsupported", "error", entry.message))
            elif entry.issue_code == "flash.ram-core-mismatch":
                issues.append(Issue("flash.ram-core-mismatch", "error", entry.message))
            elif entry.issue_code == "flash.ram-watch-invalid":
                issues.append(Issue("flash.ram-watch-invalid", "error", entry.message))
            elif entry.issue_code == "flash.ram-watch-unsafe-address":
                issues.append(Issue("flash.ram-watch-unsafe-address", "error", entry.message))
            elif entry.issue_code == "flash.ram-failed":
                issues.append(Issue("flash.ram-failed", "error", entry.message))
            elif entry.issue_code == "flash.ram-console-result-fail":
                issues.append(Issue("flash.ram-console-result-fail", "error", entry.message))
            elif entry.issue_code == "flash.jlink-crashed":
                issues.append(Issue("flash.jlink-crashed", "error", entry.message))
            elif entry.issue_code == "flash.raw-invalid":
                issues.append(Issue("flash.raw-invalid", "error", entry.message))
            elif entry.issue_code == "flash.raw-reservation-required":
                issues.append(Issue("flash.raw-reservation-required", "error", entry.message))
            elif entry.issue_code == "flash.raw-failed":
                issues.append(Issue("flash.raw-failed", "error", entry.message))
            elif entry.issue_code == "flash.setools-untrusted-source":
                issues.append(Issue("flash.setools-untrusted-source", "error", entry.message))
            elif entry.issue_code == "flash.write-sector-overlap":
                issues.append(Issue("flash.write-sector-overlap", "error", entry.message))
            elif entry.issue_code and entry.issue_code.startswith("flash.linux-mtd-"):
                # tan-cli#1314: the literals live in `tan.core.flash_linux_mtd`.
                issues.append(Issue(entry.issue_code, "error", entry.message))
            elif entry.issue_code == "flash.readback-mismatch":
                issues.append(Issue("flash.readback-mismatch", "error", entry.message))
            elif entry.issue_code == "flash.readback-failed":
                issues.append(Issue("flash.readback-failed", "error", entry.message))
            elif entry.issue_code == "flash.yocto-wic-target-in-use":
                issues.append(Issue("flash.yocto-wic-target-in-use", "error", entry.message))
            elif entry.issue_code == "flash.device-config-missing":
                # tan-cli#1322: a literal `Issue(...)` for the static code gate.
                issues.append(Issue("flash.device-config-missing", "error", entry.message))
            elif entry.atoc_unacknowledged:
                # tan-cli#1252: the ONE failed entry that does not report the
                # generic code. Every flash refusal returns rc 1 / `status:
                # failed`, so `flash.entry-failed` cannot tell a consumer that
                # THIS one is answered by a single documented flag rather than
                # by fixing a manifest or a probe. Written as two literal
                # `Issue(...)` calls rather than one with a conditional code so
                # both spellings stay statically visible to
                # `tests/gates/test_every_issue_code_is_registered.py`.
                issues.append(
                    Issue("flash.atoc-replacement-unacknowledged", "error", entry.message)
                )
            elif entry.atoc_guard_refused:
                # tan-cli#1267: the runner's own guard refused, before burning.
                issues.append(Issue("flash.atoc-guard-refused", "error", entry.message))
                if entry.runner_setup_noise:
                    note = runner_setup_note(entry.id, entry.runner_setup_noise)
                    text_lines.append(note)
                    issues.append(Issue("flash.runner-setup-warnings", "warning", note))
            else:
                issues.append(Issue("flash.entry-failed", "error", entry.message))
        if ram:  # after the entry's own error, so `issues[0]` stays the failure
            text_lines.extend(ram_warnings(entry, issues))
        if entry.ram_console_missing:
            message = (
                f"{entry.id}: --ram-console asked for the RAM console but this ELF has no "
                "ram_console_buf symbol -- the build selected the UART console, so there is "
                "nothing to read over SWD (read it on the console instead)."
            )
            text_lines.append(message)
            issues.append(Issue("flash.ram-console-symbol-missing", "warning", message))
        if entry.trcena_note and entry.trcena_hold:
            message = (
                f"{entry.id}: hold session (TAN_FLASH_RAM_HOLD=1): the load session stayed "
                "open for the --wait window, and closing it clears DEMCR.TRCENA (bit 24), "
                "which stops the DWT cycle counter (CYCCNT) and any ITM/trace output; the "
                "clear now happens at session close, after the wait. Firmware that uses "
                "DWT/ITM must set TRCENA again after start, or a cycle count it reports "
                "is wrong."
            )
            text_lines.append(message)
            issues.append(Issue("flash.ram-debugger-detach-clears-trcena", "info", message))
        elif entry.trcena_note:
            message = (
                f"{entry.id}: detaching the debugger clears DEMCR.TRCENA (bit 24), which stops "
                "the DWT cycle counter (CYCCNT) and any ITM/trace output in the running image "
                "about 10 ms after start. Firmware that uses DWT/ITM must set TRCENA again "
                "after start, or a cycle count it reports is wrong."
            )
            text_lines.append(message)
            issues.append(Issue("flash.ram-debugger-detach-clears-trcena", "info", message))
        if entry.preview_sign_skipped:
            message = (
                f"{entry.id}: the ATOC was not signed for this preview -- the SETOOLS "
                "install comes only from flash_args.setools_dir in the manifest. Pass "
                "--setools-dir (or set SETOOLS_DIR) to see the placement."
            )
            text_lines.append(message)
            issues.append(Issue("flash.preview-sign-skipped", "info", message))
        if entry.device_config_warning:
            text_lines.append(f"{entry.id}: {entry.device_config_warning}")
            mismatch = f"{entry.id}: {entry.device_config_warning}"
            if entry.device_config_is_stock:
                # The stock SETOOLS file declares an E7 part on every default E8 run and
                # its blob is byte-identical to the board's original DEVICE: not news.
                issues.append(Issue("flash.device-config-mismatch", "info", mismatch))
            else:
                issues.append(Issue("flash.device-config-mismatch", "warning", mismatch))
        if entry.reset_unconfirmed:
            # tan-cli#1321 / #522: J-Link's own transcript says the PIN reset did
            # not land, so the freshly written image was not necessarily started.
            # A warning, not an error: the write and its cache verify succeeded.
            # tan-cli#1453: on Flow D this is `info`: the halt that would confirm the
            # reset fails on an app that already sleeps, so it is not evidence of a
            # failed boot. A RAM load keeps the warning.
            jlink = entry.extra.get("jlink", {})
            running = jlink.get("coreRunning")
            differs = jlink.get("freshReadback", {}).get("state") == "differs"
            check = jlink.get("bootProbe", {})
            message = (
                f"{entry.id}: "
                + (RESET_NOT_SEEN if entry.method == FLOW_D_METHOD else "J-Link reported a failed reset")
                + f" ({', '.join(entry.extra.get('jlink', {}).get('resetFailures', ()))}); "
                + (
                    f"the boot check did not run: {check['reason']} "
                    if check.get("performed") is False else
                    "core running, reset not proven: a read-only DHCSR/PCSR check shows a running "
                    "core but not a reset since the write -- it may be the old image. "
                    if running else
                    "no witness: the halt failed and the read-only DHCSR/PCSR check read nothing "
                    "that confirms the reset (the target may be in low power). "
                )
                # tan-cli#1712: no power cycle while the chip may not hold the data, or while a
                # J-Link session may still run.
                + ("If the console shows the new app it booted." if differs or ctx.stopped_by else
                   "If the console shows the new app it booted; otherwise power-cycle the board.")
            )
            if check.get("ended") is False:
                message = f"{entry.id}: {boot_check_unfinished()}"
            text_lines.append(message)
            issues.append(Issue(
                "flash.jlink-reset-unconfirmed",
                "info" if entry.method == FLOW_D_METHOD else "warning", message))
        fresh = entry.extra.get("jlink", {}).get("freshReadback") or {}
        if fresh.get("state") in ("differs", "unreachable"):
            # tan-cli#1458 review: the in-session read matched but the fresh-session confirm
            # did not -- info when the target was merely unreachable, a warning when it
            # returned different bytes.
            message = f"{entry.id}: {fresh['message']}"
            text_lines.append(message)
            issues.append(Issue(
                "flash.readback-fresh-unconfirmed",
                "warning" if fresh["state"] == "differs" else "info", message))
        if entry.status == "planned":
            # `status` alone is prose no automated consumer parses.
            issues.append(Issue("flash.confirm-required", "warning", entry.message))
        if entry.preflight_unarmed:
            # tan-cli#520 REVIEW, design point: `expect_dpidr` stays optional
            # (no shipped preset carries a SW-DP ID for tan to require), but a
            # confirmed write that ran with none armed had NO signal at all
            # that its wrong-board guard never ran -- this closes that without
            # making the field mandatory.
            #
            # tan-cli#520 REVIEW round 3, finding 2: appended to `text_lines`
            # too, not only `issues` -- `_run`'s caller prints only
            # `text_lines` in the DEFAULT, non-JSON mode (`--format json` is
            # opt-in), so this warning used to be invisible on a plain
            # `tan flash`: the exact bench operator this preflight exists to
            # protect (a cloned probe serial reaching the wrong board) saw a
            # bare `ok: ...` line with no hint the wrong-board guard never
            # armed. Every other `flash.*` issue is already text-visible this
            # way -- `flash.confirm-required` rides the entry's own message
            # into `lines` above, `flash.entries-skipped`/`flash.nothing-
            # matched` append to `text_lines` explicitly below -- this one was
            # the outlier.
            #
            # tan-cli#609: the text is composed off `entry.method`, because
            # this warning is not one backend's alone (originally `swd_probe`,
            # removed by tan-cli#732). Which entries set `preflight_unarmed`
            # is decided in `_flash_entry` off `DPIDR_GUARD_COVERAGE`; nothing
            # about the METHOD is re-decided here.
            message = _dpidr_unarmed_advisory(entry.id, entry.method)
            text_lines.append(message)
            issues.append(Issue("flash.dpidr-preflight-unarmed", "warning", message))
        if entry.atoc_warning is not None:
            # tan-cli#1267. Both channels, like the DPIDR advisory above. Two
            # literal codes so the registry gate sees both.
            text_lines.append(entry.atoc_warning)
            if entry.atoc_warning_kind == NOT_APPLICABLE:
                issues.append(
                    Issue("flash.replace-atoc-not-applicable", "warning", entry.atoc_warning)
                )
            else:
                issues.append(Issue("flash.atoc-guard-unavailable", "warning", entry.atoc_warning))
        entries.append(entry.as_dict())
        if target.co_slices and rc >= 0:
            # tan-cli#1509: each slice folded into the lead's ATOC still gets its own row,
            # so a per-slice consumer sees it flashed. Spliced in after the counts below.
            co_rows[len(entries) - 1] = [
                {
                    "kind": co.kind, "id": co.id, "method": entry.method,
                    "status": entry.status, "rc": entry.rc,
                    "message": f"{co.id}: written in the combined ATOC led by {entry.id} "
                    f"({entry.status}): {entry.message}",
                }
                for co in target.co_slices
            ]
        if ram:  # one slice: these are `data.watch[]` (#1436) and `data.connection` (#1693)
            row = entries[-1]
            run_data.update({k: row.pop(k) for k in ("watch", "connection") if k in row})
        if rc < 0:
            continue  # silently skipped -- not counted, does not set flashed_anything
        flashed_anything = True
        if rc > 0:
            failed += 1

    if not flashed_anything and not plan.refused and not plan.refused_skipped and plan.targets:
        # tan-cli#487 defect 7: every target this run matched DID reach
        # `_flash_entry`, which correctly skipped each one there (an
        # unresolved `TBD` flash_arg, no flash_method, or a missing tool
        # under `--skip-missing-tools`) -- a real, per-entry diagnosis
        # already sitting in `entries[]` above. `plan.refused`/`plan.
        # refused_skipped` are the planner's OWN skip buckets and an
        # entry-level skip never populates either of them, so this branch
        # used to fall through to `flash.nothing-matched` below -- which
        # contradicts that branch's own reasoning (see its comment): the run
        # had no `--core`/`--helper` filter at all, and something DID match.
        # `ok`/exit code are UNCHANGED here (still SUCCESS, per `test_
        # tbd_sentinel_never_reaches_a_flasher` and its siblings) -- this is
        # a diagnosis fix, not a behaviour change; see each entry's own
        # `message` for why THAT target didn't run.
        message = (
            "flash: every matched target was skipped before dispatch; nothing "
            "was flashed. See entries[] for why each one was skipped."
        )
        text_lines.append(message)
        issues.append(Issue("flash.entries-skipped", "warning", message))
    elif not flashed_anything and not plan.refused and not plan.refused_skipped:
        # `plan.targets` is empty too here (the `if` above already claimed
        # the non-empty case).
        message = "flash: nothing matched the requested filters."
        text_lines.append(message)
        # A `--core`/`--helper` filter matching nothing used to warn only in text
        # mode, so `--format json` reported `ok:true` with empty
        # `entries`/`issues` for a flash that never touched a device.
        #
        # tan-cli#807: that was still true with NO filter at all -- an empty
        # manifest -- and that case must stay `warning`/exit 0 (`test_
        # manifest_holds_non_utf8_bytes` pins it). But when `--core`/`--helper`
        # WAS supplied and matched nothing, this is the same silent-success
        # shape `refused_skipped` fixes just below: a mistyped filter name
        # reports a completed flash over an untouched board, with `$?`/`ok`
        # giving no signal at all. Scoped to the filtered case only.
        if core is not None or helper is not None:
            failed += 1
            issues.append(Issue("flash.nothing-matched", "error", message))
        else:
            issues.append(Issue("flash.nothing-matched", "warning", message))
    elif not flashed_anything and not plan.refused and plan.refused_skipped:
        # `refused_skipped` alone is fine ALONGSIDE at least one real flash (see
        # `TargetPlan.refused_skipped`): the skip was already a decision made
        # before `tan flash` ran, and `flashed_anything` being True there
        # means the run did something real. But when NOTHING flashed and every
        # match was a skip, exiting 0 here would be the same silent-success bug
        # `refused` fixes above, just inverted: a manifest whose only slice is
        # `status: skipped` (or a `--core`/`--helper` filter naming exactly one)
        # used to report `ok:true`/exit 0 with an empty `entries[]` -- a bench
        # reads that as a completed flash over an unchanged board. `failed` is
        # bumped the same way `refused` seeds it above (one per skipped match)
        # so the count and the exit code both reflect that nothing was
        # programmed; the individual `flash.slice-skipped` warnings above still
        # say WHY each one didn't run.
        failed += len(plan.refused_skipped)
        message = "flash: every matched slice/helper was build-skipped; nothing was flashed."
        text_lines.append(message)
        issues.append(Issue("flash.nothing-flashed", "error", message))

    # tan-cli#719: the confirm gate's own silent-success hole. Every OTHER
    # "nothing was written" shape above already bumps `failed`; a run whose
    # slices all came back `planned` because the gate was not armed did not,
    # so `tan flash && echo flashed` printed `flashed` over an untouched
    # device. `--dry-run` is excluded: that IS an explicit preview request and
    # keeps exiting 0. `flash.confirm-required` is already appended per entry
    # above; this is the run-level verdict those warnings could not reach,
    # because a caller checking `$?` or `ok` never sees `issues[]`.
    #
    # NOT keyed on `flashed_anything`: that flag is set for every entry that
    # reached a backend, INCLUDING a `planned` one (see its `continue` above --
    # only a silent skip leaves it False), so a condition using it could never
    # fire here. Keyed on the absence of any `ok` entry instead: at least one
    # target was planned and none was written. A MIXED run -- one slice written,
    # one planned -- keeps today's exit code and its per-entry
    # `flash.confirm-required` warning; the hole this closes is the run that
    # wrote nothing at all.
    unconfirmed = [e for e in entries if e.get("status") == "planned"]
    wrote_something = any(e.get("status") == "ok" for e in entries)
    real_failures = failed
    if unconfirmed and not wrote_something and not dry_run:
        failed += len(unconfirmed)
        message = (
            f"flash: {len(unconfirmed)} target(s) were planned but not written -- "
            f"the confirm gate is not armed; nothing reached the device. "
            f"{RAW_CONFIRM_REMEDY if raw else CONFIRM_REMEDY}."
        )
        text_lines.append(message)
        issues.append(Issue("flash.nothing-flashed", "error", message))

    if failed and not real_failures:  # tan-cli#1712: a run that only planned did not fail
        text_lines.append("flash: nothing was written, because the run was not confirmed.")
    else:
        text_lines.append(f"flash: {real_failures} failure(s).")

    exit_code = ExitCode.RUNTIME_FAILURE if failed > 0 else ExitCode.SUCCESS
    if co_rows:
        entries = [row for i, e in enumerate(entries) for row in [e, *co_rows.get(i, ())]]
    data = _data(build_root, entries)
    data.update(run_data)
    return exit_code, data, issues, text_lines, sdk


def _read(path: str) -> str:
    """`encoding="utf-8"` explicitly (**I-27**): a bare read uses the host's
    locale encoding, so a manifest carrying any non-ASCII byte -- a SoM name, a
    reason string, a `⚠️` -- raises `UnicodeDecodeError` on a cp1252 Windows host
    and parses fine on ubuntu CI. `errors="replace"` on top: a TRUNCATED or
    binary file must become a YAML shape error with a real issue code, never a
    decode traceback."""
    with open(path, encoding="utf-8", errors="replace", newline="") as handle:
        return handle.read()


def _data(build_root: str, entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "schemaVersion": _DATA_SCHEMA_VERSION,
        "buildRoot": build_root,
        "entries": entries if entries is not None else [],
    }


def _error(
    build_root: str, code: str, message: str, sdk: SdkInfo | None
) -> tuple[ExitCode, dict[str, Any], list[Issue], list[str], SdkInfo | None]:
    """A manifest-gate refusal: exit 1, an empty `data`, one issue.

    tan-cli#464 review: no longer also takes `sdk_broken_pin`/`tier`/
    `sdk_foreign_default` to rebuild the pin/foreign-default pair itself --
    three same-typed `str | None` positionals a caller could transpose
    unnoticed. `flash` computes that pair once now, after every return."""
    return (
        ExitCode.RUNTIME_FAILURE,
        _data(build_root),
        [Issue(code, "error", message)],
        [f"flash: {message}"],
        sdk,
    )


def flash(
    ctx: typer.Context,
    app_path: str = typer.Argument(
        ".",
        metavar="APP_PATH",
        help="Application source directory (default: the current directory). "
        "`build_root` defaults to <APP_PATH>/build.",
    ),
    project: str = typer.Option(
        None, "--project", metavar="PATH", help="Project root (defaults to '.')."
    ),
    build_root: str = typer.Option(
        None,
        "--build-root",
        metavar="PATH",
        help="Override the build root holding system-manifest.yaml "
        "(default: <APP_PATH>/build).",
    ),
    sdk_root: str = typer.Option(
        None, "--sdk-root", metavar="PATH", help="alp-sdk checkout root."
    ),
    board_yaml: str = typer.Option(
        None, "--board-yaml", metavar="PATH", help="Explicit board.yaml path."
    ),
    core: str = typer.Option(
        None,
        "--core",
        metavar="CORE_ID",
        help="Flash only the slice with this core_id (skips every other slice AND "
        "all helpers).",
    ),
    helper: str = typer.Option(
        None,
        "--helper",
        metavar="NAME",
        help="Flash only the helper MCU with this name (skips ALL slices and every "
        "other helper).",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the flash command each backend WOULD run and return ok without "
        "spawning; also bypasses the required-tool PATH gate.",
    ),
    confirm: bool = typer.Option(
        False,
        "--confirm",
        # tan-cli#796: this gate covers only yocto_wic, xspi_flashwriter, and
        # Flow D MRAM (alif_mram_jlink) -- zephyr_west_flash and
        # baremetal_cmake_flash write the attached device UNCONDITIONALLY,
        # with or without --confirm. An earlier, unqualified "every slice is
        # previewed" claim here read as covering every backend; --dry-run is
        # the flag that actually previews all of them. tan-cli#732 removed
        # the fifth backend this help text used to name (swd_probe, also
        # unconditional).
        #
        # tan-cli#1252 applies the SAME #796 rule to a new gap: this is the
        # one help entry a Flow D operator reads before arming a write, so
        # leaving it as the whole story would again describe a gate that no
        # longer arms what it claims -- on alif_mram_jlink a confirmed write
        # now ALSO needs --atoc-unqueryable and refuses without it. Worded so
        # neither flag reads as sufficient on its own.
        help="Arm the confirm gate on the backends that have one -- yocto_wic, "
        "xspi_flashwriter, and Flow D MRAM (alif_mram_jlink). Without it (and "
        "without ALP_FLASH_FORCE=1 or flash_args.confirm: true) those three preview "
        "only and the run exits non-zero (tan-cli#719). On alif_mram_jlink it arms "
        "the write but does NOT acknowledge that the write replaces the entire ATOC: "
        "a confirmed Flow D write also needs --atoc-unqueryable (or "
        "flash_args.atoc_unqueryable: true) and is refused without it, reporting "
        "flash.atoc-replacement-unacknowledged (tan-cli#1252). zephyr_west_flash and "
        "baremetal_cmake_flash have no confirm gate and write the attached device "
        "regardless of this flag. Use --dry-run for a preview that works on every "
        "backend.",
    ),
    atoc_unqueryable: bool = typer.Option(
        False,
        "--atoc-unqueryable",
        # tan-cli#1252 / alp-sdk#2025. A SEPARATE acknowledgement from
        # --confirm on purpose, never an alias: --confirm says "yes, write",
        # this says "yes, I accept that the entire ATOC is replaced". There is
        # deliberately no environment variable for it -- see
        # `flash_plan.atoc_replacement_acknowledged`.
        help="Acknowledge that a Flow D MRAM write (alif_mram_jlink) REPLACES the "
        "entire ATOC. Flow D has no SE-UART channel to enumerate what is resident, "
        "so any boot entry the new ATOC does not name is silently delisted -- and the "
        "SES still reports \"[SES] ATOC ok\". Without this (or "
        "flash_args.atoc_unqueryable: true) a confirmed Flow D write refuses; a "
        "preview still previews. Separate from --confirm, which only arms the write "
        "itself, and it has no effect on any other backend. Not the same as "
        "--replace-atoc, and never accepted in its place.",
    ),
    replace_atoc: bool = typer.Option(
        False,
        "--replace-atoc",
        # tan-cli#1267 / alp-sdk#2262. Flow A's half: an OVERRIDE of a check
        # the alif_flash runner really runs, where --atoc-unqueryable
        # acknowledges a write nothing can check. Never merged or aliased with
        # it, and CLI-only -- see `tan.core.atoc_guard`'s module docstring.
        help="Override the alif_flash west runner's pre-burn ATOC guard on a "
        "zephyr_west_flash slice (Flow A, over the SE-UART). Before burning, that "
        "runner reads the resident ATOC and refuses -- flash.atoc-guard-refused -- "
        "when the write would silently delist an entry it does not name (an A32 "
        "boot chain, the other core's app, a factory MCUboot) or when the read "
        "could not be verified. Pass this only once the named entries can be "
        "restored or losing them is intended. Appended to west flash only for a "
        "slice whose runner is alif_flash, from an alp-sdk module whose runner has "
        "the guard; anywhere else tan warns instead of passing it. It reaches at "
        "most ONE write per run: if it would reach more, the run is refused "
        "(flash.replace-atoc-ambiguous) -- narrow it with --core. Not the same as "
        "--atoc-unqueryable (Flow D), and never accepted in its place.",
    ),
    ram: bool = typer.Option(
        False,
        "--ram",
        help="AEN Flow C (tan-cli#1313): load the slice's image into ITCM over J-Link and "
        "run it -- NEVER writing MRAM. The load address comes from the ELF's LOAD "
        "segments and the image is refused unless it is linked for ITCM/SRAM "
        "(flash.ram-image-not-ram-linked); PC is set from the vector table's reset "
        "handler. Uses the same probe-selection guard, DPIDR preflight, trusted J-Link "
        "binary and --dry-run as a Flow D write. Needs exactly one slice (--core), which "
        "must be the M55 HE core, and --confirm (or ALP_FLASH_FORCE=1 / flash_args.confirm): "
        "it replaces the running image. Nothing is reset, so peripherals keep the state the "
        "previous firmware left (tan reset first for a clean start). Detaching the debugger clears "
        "DEMCR.TRCENA, which stops the DWT cycle counter (CYCCNT) and ITM trace in the "
        "running image: firmware using them must set TRCENA again after start "
        "(flash.ram-debugger-detach-clears-trcena, an info issue on every --ram envelope).",
    ),
    ram_console: bool = typer.Option(
        False,
        "--ram-console",
        help="With --ram: after --wait seconds, read ram_console_buf (address and size "
        "from the ELF symbol) over SWD and report it as ramConsole.text. A UART-console "
        "build has no such symbol: nothing is read, the envelope says which console the "
        "build selected, and flash.ram-console-symbol-missing is a warning, not an error. "
        "The console's RESULT PASS / RESULT FAIL line is reported as ramConsole.result "
        "(pass, fail or null); a RESULT FAIL fails the run (flash.ram-console-result-fail, "
        "exit non-zero) although the image was loaded and ran.",
    ),
    watch: list[str] = typer.Option(
        None,
        "--watch",
        metavar="ADDR[:WORDS][@PERIOD-MS]",
        help="With --ram (tan-cli#1436; repeatable): sample target memory in the SAME "
        "J-Link session that starts the image, with read-only mem32 reads (read-only on memory; a register read -- FIFO, clear-on-read, "
        "clock-gated block -- may have side effects) every PERIOD-MS "
        "(default 100, 10..60000) of WORDS 32-bit words (default 1, max 64) until --wait "
        "expires. The samples are data.watch[] (address, words, index, elapsedMs, values); "
        "elapsedMs is the SCHEDULED offset after `go`, not a measurement. Refused before any "
        "spawn: an unaligned address, a zero or excessive word count, an out-of-range "
        "period, and the HP TCM windows 0x50000000..0x57FFFFFF (ITCM + DTCM), whose read from an "
        "HE attach leaves the core unhaltable (flash.ram-watch-invalid / "
        "flash.ram-watch-unsafe-address).",
    ),
    raw: list[str] = typer.Option(
        None,
        "--raw",
        metavar="FILE@ADDR",
        help="Byte-exact MRAM sector write for bench backup/restore (tan-cli#1446; repeatable), "
        "e.g. --raw he_slot0.bin@0x80010000 --raw atoc.bin@0x8057C000. Goes through ONE slice's "
        "J-Link part profile (--core) and the same probe-selection guard, DPIDR preflight and "
        "trusted J-Link binary as a Flow D write: loadbin + verifybin per blob, NO reset, no "
        "signing, no SETOOLS. Refused (flash.raw-invalid) before any spawn: an address that is "
        "not an explicit 0x literal or not 16 KiB sector-aligned, a blob that is empty or not a "
        "whole number of sectors, a range outside the SKU's MRAM, overlapping ranges. tan never "
        "derives an address, so an ATOC/STOC is only ever written where YOU said. Needs "
        "the CLI --confirm (never flash_args.confirm) and a provably held bench reservation "
        "(all of, else flash.raw-reservation-required: JLINK_RUN_PLACE=<place>; TAN_JLINK_WRAPPER=<absolute "
        "path of the reservation-enforcing JLinkExe wrapper> and tan running that program; this "
        "shell's TAN_LEASE_NONCE from `eval \"$(scripts/bench/tan-lease.sh acquire <place>)\"`; "
        "labgrid-client showing you as the holder of that same acquisition; and --probe-usb-path "
        "equal to the place's swd port). --readback re-reads each blob in a fresh session "
        "(no reset) and compares sha256; the envelope carries each blob's sha256.",
    ),
    assume_he: bool = typer.Option(
        False,
        "--assume-he",
        help="With --ram: proceed when the attached-core check has NO evidence either way "
        "(tan-cli#1354). Before loading, tan decides from the access port J-Link reports "
        "`Core found` on (HE APAddr 0x00300000, HP 0x00200000) and reads 4 words at the local "
        "ITCM 0x0 and at the HE global window 0x58000000 as corroboration (the HP window is "
        "never read). Only an HE access port proceeds. HP evidence refuses "
        "(flash.ram-core-mismatch) and a contradiction on an HE attach refuses "
        "(flash.ram-core-unconfirmed), and --assume-he NEVER overrides either. It overrides "
        "only a missing or unplaceable access port, never a failed check, AT YOUR OWN RISK -- "
        "a generic Cortex-M55 attach picks whichever M55 access port it finds and the bench "
        "has seen HE 6 of 6 times, which is not proof.",
    ),
    wait: float = typer.Option(
        1.5,
        "--wait",
        metavar="SECONDS",
        min=0.0,
        max=3600.0,
        help="With --ram --ram-console: how long the image runs before the console is read "
        "(default 1.5). With --watch: how long the watch samples (tan-cli#1436); the "
        "load session's timeout grows to cover it.",
    ),
    jlink: str = typer.Option(
        None,
        "--jlink",
        metavar="PATH",
        help="The J-Link Commander binary Flow D (alif_mram_jlink) runs (tan-cli#1336). "
        f"Otherwise it is resolved from {JLINK_ENV}, PATH, then a SEGGER install root "
        "(/opt/SEGGER/*, /Applications/SEGGER/*, Program Files\\SEGGER) -- never from "
        "the project's workspace .venv, and never from the manifest. Used for the "
        "probe listing, the DPIDR preflight, the write and --readback alike, and "
        "reported as jlink.binary.",
    ),
    target_host: str = typer.Option(
        None,
        "--target-host",
        metavar="HOST",
        help="linux_mtd (tan-cli#1314): the V2N / V2N-M1 board's ssh host, overriding "
        "flash_args.host. ssh/scp run with BatchMode=yes (key auth only, no password prompt).",
    ),
    partition: str = typer.Option(
        None,
        "--partition",
        metavar="MTDN",
        help="linux_mtd (tan-cli#1314): the MTD partition you expect to be written (e.g. mtd1). "
        "Never a default and never an override: it must equal the manifest's "
        "flash_args.flash_partition, else the run refuses "
        "(flash.linux-mtd-partition-mismatch). mtd0 is always refused.",
    ),
    no_reset: bool = typer.Option(
        False,
        "--no-reset",
        help="Flow D (tan-cli#1445): send NO reset/run commands after the write, verify and "
        "(with --readback) read-back, so the new image is not started by tan and a console can be "
        "attached first. HONEST LIMIT: J-Link's `exit` has been seen to resume the core on its own "
        "(bench), and the board is not held in reset, so this is 'no reset command is sent', not "
        "'the core is guaranteed stopped'. The envelope says `jlink.reset: not-sent`. Reset or "
        "power-cycle when ready. Not valid with --ram or --raw.",
    ),
    readback: bool = typer.Option(
        False,
        "--readback",
        help="Also read every written region back and compare its sha256 (tan-cli#1321): a Flow D "
        "(alif_mram_jlink) write reads inside the write session and again in a new J-Link "
        "session. The write's own `verifybin` compares with J-Link's flash cache, not with the "
        "chip (`cache-verified`); a match in the new session is `readback-verified`. Other data "
        "in the write session fails the entry (flash.readback-mismatch); other data that only "
        "the new session reads is a warning (flash.readback-fresh-unconfirmed). --raw reads only "
        "in a new session, and other data there fails the entry. Goes through the same "
        "probe-selection guard as the write. Weaker than reading after a cold power cycle.",
    ),
    no_device_config: bool = typer.Option(
        False,
        "--no-device-config",
        help="Sign the Flow D slot0 ATOC WITHOUT a DEVICE entry (tan-cli#1322). By "
        "default the auto-signed ATOC leads with a DEVICE entry (binary, version "
        "0.5.00, signed) sourced from flash_args.setools_device_config, else SETOOLS' "
        "own build/config/app-device-config.json, and the run refuses "
        "(flash.device-config-missing) when neither exists. The write REPLACES the "
        "whole ATOC, so without a DEVICE entry the resident one (firewall regions, "
        "HFXO trims, SE_BOOT_INFO) is deleted. Only affects an ATOC tan signs itself.",
    ),
    probe_serial: str = typer.Option(
        None,
        "--probe-serial",
        metavar="SN",
        help="J-Link serial to use for THIS run, overriding flash_args.jlink_serial "
        "(tan-cli#1312). Refuses (flash.probe-ambiguous) when several visible probes "
        "share that serial (serials compare canonically: 603000869 == 000603000869) "
        "-- on a bench of cloned serials use --probe-usb-path. Refused for any method "
        "other than alif_mram_jlink (flash.probe-selector-unsupported). "
        "Applies to alif_mram_jlink; echoed as `probe` on the entry.",
    ),
    probe_usb_path: str = typer.Option(
        None,
        "--probe-usb-path",
        metavar="BUS-PORT",
        help="Select the J-Link at this USB port path (e.g. 3-4.2). tan resolves it to "
        "the probe's serial from sysfs; J-Link selects by serial only, so before each "
        "JLinkExe spawn tan runs the same JLinkExe read-only (ShowEmuList) and REFUSES "
        "(flash.probe-ambiguous) unless exactly one emulator carries that serial -- "
        "i.e. run it where only the target probe is visible (a masking wrapper on "
        "PATH). TAN_PROBE_USB_PATH=<path> is exported to that JLinkExe so a wrapper "
        "can cross-check its mask. Linux only.",
    ),
    skip_missing_tools: bool = typer.Option(
        False,
        "--skip-missing-tools",
        help="When a backend's required tools are all absent from PATH, warn + skip "
        "the entry instead of failing it. No effect under --dry-run.",
    ),
    recover: bool = typer.Option(
        False,
        "--recover",
        help="Authorise a recovery flash of a helper MCU that Alp Lab programs in "
        "production (flash_policy: recovery_only). For a BRICKED device only, with "
        "Alp Lab-supplied binaries. Must be combined with --helper NAME: this flag "
        "alone flashes nothing.",
    ),
    setools_dir: str = typer.Option(
        None,
        "--setools-dir",
        metavar="PATH",
        help="Alif SETOOLS install used to auto-sign a Flow D slot0 ATOC "
        "(license-gated; obtained from Alif, never redistributed by tan). "
        "Precedence: this flag, then the SETOOLS_DIR environment variable, "
        "then flash_args.setools_dir in the manifest. The manifest source is "
        "NEVER executed (a checkout picked it): a confirmed write refuses it "
        "(flash.setools-untrusted-source) and a preview skips the sign "
        "(flash.preview-sign-skipped). Name the install with this flag or "
        "SETOOLS_DIR (see docs/setools.md).",
    ),
    output_format: OutputFormat = typer.Option(None, "--format", help=FORMAT_HELP),
) -> None:
    """Program every slice + helper MCU in the project's system manifest."""
    # `--format` is accepted BEFORE the subcommand too (clap makes it
    # `global = true`, so the Rust takes it on either side); the root callback
    # records it and this option overrides it when repeated after the command
    # name. `flash` honours the pre-subcommand position -- and is therefore in
    # `cli._HONOURS_ROOT_FORMAT` -- because refusing it here means a customer's
    # FLASH does not run, on the one command where the fallback (a text-mode run
    # with an empty stdout) would be indistinguishable from a broken device.
    resolved_format = resolve_format(output_format, ctx.obj, choices=OutputFormat)
    json_mode = resolved_format == "json"
    # A direct call (a test, an in-process caller) leaves an unpassed option as
    # typer's `OptionInfo` default object, not `None`.
    probe_serial = probe_serial if isinstance(probe_serial, str) else None
    probe_usb_path = probe_usb_path if isinstance(probe_usb_path, str) else None
    if probe_usb_path is not None and not is_valid_usb_path(probe_usb_path):
        raise typer.BadParameter(
            f"{probe_usb_path!r} is not a USB port path like 3-4.2 (<bus>-<port>[.<port>...])",
            param_hint="--probe-usb-path",
        )

    if (
        ram_console is True or assume_he is True
        or (isinstance(wait, (int, float)) and wait != 1.5)
    ) and ram is not True:
        raise typer.BadParameter("--ram-console / --wait / --assume-he only mean something with --ram")
    if isinstance(watch, list) and watch and ram is not True:
        raise typer.BadParameter("--watch only means something with --ram")
    raw_problem = option_as_value(raw) if isinstance(raw, list) else None
    if raw_problem:
        raise typer.BadParameter(raw_problem)
    if isinstance(raw, list) and raw and ram is True:
        raise typer.BadParameter("--raw writes MRAM; it cannot be combined with --ram")
    if no_reset is True and (ram is True or (isinstance(raw, list) and raw)):
        raise typer.BadParameter("--no-reset only applies to a Flow D write, not --ram or --raw")
    if ram is True and (readback is True):
        raise typer.BadParameter("--ram never writes, so there is nothing to --readback")

    # Resolved OUTSIDE the guard: `project_obj` is reported on every path
    # including the internal-failure one, and `_resolve_project` is pure string
    # work that cannot raise. The port's most-repeated defect was a helper that
    # throws being called from the exception guard's own recovery path -- so
    # nothing below the guard may compute a field the guard itself needs.
    cwd = workspace_root(project)
    project_obj = _resolve_project(cwd, board_yaml)

    # Resolved OUTSIDE the guard, like `project_obj` above: the same
    # `(sdk_root, cwd)` `_run` resolves for itself, so the pair below covers
    # every one of `_run`'s returns including `flash.internal-failure`
    # (`build_cmd.build`'s own placement, tan-cli#464 review).
    sdk_resolution = _resolve_sdk(sdk_root, cwd)

    sdk: SdkInfo | None = None
    try:
        exit_code, data, issues, text_lines, sdk = _run(
            app_path=app_path,
            build_root_arg=build_root,
            sdk_root_arg=sdk_root,
            board_yaml=board_yaml,
            core=core,
            helper=helper,
            dry_run=dry_run,
            skip_missing_tools=skip_missing_tools,
            recover=recover,
            capture=json_mode,
            cwd=cwd,
            setools_dir_arg=setools_dir,
            confirm_flag=confirm,
            atoc_unqueryable=atoc_unqueryable,
            replace_atoc=replace_atoc,
            probe_serial=probe_serial,
            probe_usb_path=probe_usb_path,
            no_device_config=bool(no_device_config) if isinstance(no_device_config, bool) else False,
            readback=readback if isinstance(readback, bool) else False,
            no_reset=no_reset if isinstance(no_reset, bool) else False,
            jlink_path=jlink if isinstance(jlink, str) else None,
            target_host=target_host if isinstance(target_host, str) else None,
            target_partition=partition if isinstance(partition, str) else None,
            ram=ram if isinstance(ram, bool) else False,
            ram_console=ram_console if isinstance(ram_console, bool) else False,
            ram_wait=float(wait) if isinstance(wait, (int, float)) else 1.5,
            assume_he=assume_he if isinstance(assume_he, bool) else False,
            ram_watch=tuple(watch) if isinstance(watch, list) else (),
            raw=tuple(raw) if isinstance(raw, list) else (),
        )
    except Exception as err:  # noqa: BLE001 -- the whole point of this guard
        # Anything reaching here is a tan bug, and it is reported AS ONE, with an
        # envelope. A raw traceback means an empty stdout and an extension that
        # renders nothing, with no error visible on either side.
        exit_code = ExitCode.INTERNAL_FAILURE
        data = _data("")
        issues = [Issue("flash.internal-failure", "error", f"{type(err).__name__}: {err}")]
        text_lines = ["flash: internal failure"]

    # The ONE `sdk_resolution_issues` call left in this file (tan-cli#464
    # review) -- covers every return above, guard included.
    resolution_issues = sdk_resolution_issues(
        sdk_resolution.broken_project_pin,
        sdk_resolution.tier,
        sdk_resolution.foreign_global_default_for,
    )
    if resolution_issues:
        issues = [*resolution_issues, *issues]

    if json_mode:
        emit(Envelope("flash", project_obj, data, issues, exit_code, sdk=sdk))
    else:
        for line in text_lines:
            print(line, file=sys.stderr)
    raise typer.Exit(int(exit_code))


# tan-cli#261: adds the seven oracle `GlobalArgs` flags this command was
# still missing (`--all`/`--ci`/`--no-color`/`--non-interactive`/`--quiet`/
# `--target`/`--verbose`) on top of `--board-yaml`, already declared and read
# above; see `tan.core.global_flags`.
flash = accept_global_flags(flash)
