# SPDX-License-Identifier: Apache-2.0
"""`tan flash --ram` -- AEN Flow C: J-Link ITCM RAM-run + RAM-console read
(tan-cli#1313).

**Why `flash --ram` and not `run --ram`.** `tan run` is a thin orchestrator that
builds and then delegates to this command's engine; everything Flow C needs --
the probe-selection guard (tan-cli#1312), the DPIDR preflight, the trusted J-Link
binary (tan-cli#1336), `--dry-run`, `--jlink`, the per-run envelope -- already
lives behind `tan flash`. A `run --ram` would re-expose a third copy of it.

**What it does** (the proven raw recipe is alp-sdk `scripts/bench/aen/ram-run.sh`):

0. refuse the part when no real module proved the access port of its M55-HE
   (`tan.commands.flash_ram_port`, tan-cli#1753);
1. read the slice's ELF and its sibling `zephyr.bin`; the load address is DERIVED
   from the ELF's LOAD segments and the image is refused unless it is linked for
   ITCM/SRAM (`tan.core.ram_run.plan_ram_image`) -- an MRAM-linked image would just
   re-enter the resident MRAM image;
2. run the J-Link sessions of `tan.commands.flash_ram_sessions`, each behind a probe check:
   read the SW-DP ID without `connect` and compare it, check that the core is the M55-HE, halt it
   (`tan.commands.flash_ram_halt`, up to 3 tries), then ONE load session: `connect; halt; mem32
   <DHCSR>; Regs; <stack limits, MSP, NVIC, SysTick, MPU, caches>; loadbin
   zephyr.bin <base>, noreset; mem32 <base>; setpc <reset handler>; WReg XPSR; Regs; mem32
   <DHCSR>; go; mem32 <DHCSR>` (`tan.core.ram_run.load_script`; the last three reads prove the
   start, `tan.core.ram_start`). NOTHING is reset, so peripherals keep the state the
   previous firmware left. tan writes MSP_S from the vector table and sets the PC from its
   reset handler (refused if that disagrees with the ELF entry). Any reset J-Link does in
   that session fails the run. So does a core halted inside an exception (IPSR not 0): no debugger
   write clears one (alp-sdk#2422), so it needs `tan reset` first. An image that uses memory
   outside the core's ITCM and DTCM is loaded only after a look at the board's boot list
   (`tan.commands.flash_ram_memory`, again behind the halt when it was not good): Linux can use it too;
3. with `--ram-console`, wait `--wait` seconds and read `ram_console_buf` (address and size from the ELF
   symbol, never hardcoded) in a second session through `mem8`, decode it and report it. The same session
   reads, without a halt, whether the core is in a fault: then the program crashed (`tan.core.ram_fault`).

**Nothing writes MRAM**: the only addresses in the script are the ITCM/SRAM load
base and the console buffer, and an MRAM-linked image is refused.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
from dataclasses import replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_ram_halt, flash_ram_memory, flash_ram_port, flash_watchdog, open_flash
from tan.commands import jlink_runner as jr
from tan.core.flash_plan import (
    FlashPlanError,
    FlashTarget,
    commander_path,
    confirm_gate_note,
    fa_bool_checked,
    fa_str,
    fa_str_checked,
    jlink_speed,
    validate_commander_path,
    validate_identifier,
)
from tan.commands.flash_ram_console import (
    clear_note, crash_refusal, empty_console_warning, old_text_refusal, read_console, with_clears,
)
from tan.commands.flash_ram_halt import told
from tan.commands.flash_ram_sessions import (
    RamSessions,
    Refusal,
    check_summary,
    judged,
    probe_wording,
    retried_warning,
    retry_note,
    transcript_note,
    with_cache_reset,
    wrapper_failure,
)
from tan.core import jlink_session as js
from tan.core import probe_plan, ram_console_clear, ram_port, ram_run, ram_watch
from tan.core.ram_preflight import expected_dpidr
from tan.core.ram_run import (
    CODE_CORE_MISMATCH,
    CODE_CORE_UNCONFIRMED,
    OVERRIDABLE_VERDICTS,
    trouble_markers,
    ap_verdict,
    core_check,
    core_check_script,
    apertures_for,
    attached_core,
    CODE_FAILED,
    CONSOLE_SYMBOL,
    RamRunError,
    halt_script,
    load_script,
    parse_elf,
    plan_ram_image,
    preamble,
    read_script,
)
from tan.core.ram_shared_memory import SharedMemory, with_cause
from tan.core.ram_start import CORE_WORDS, read_start
from tan.core.jlink_output import read
from tan.core.jlink_stop_messages import is_early
from tan.core.ram_load_check import (
    cache_state,
    describe_fallbacks,
    exception_problem,
    load_problem,
    loadbin_sent,
    reset_fallbacks,
    reset_words,
    split_load_failure,
    takeover_problem,
    target_state,
)
from tan.envelope import Issue

#: The `method` this entry reports.
METHOD = "ram_run"
#: Default `--wait` (seconds the app runs before the console is read) -- the raw
#: script's `sleep_ms` default of 1500.
DEFAULT_WAIT_S = 1.5
#: Experimental (tan-cli#1372 ask 2, pending bench A/B): keep the load session open for
#: the `--wait` window after `go` and skip the separate pre-read wait.
HOLD_ENV = "TAN_FLASH_RAM_HOLD"
#: J-Link's own attach profile for a live core (the script's `JLINK_DEVICE_READ`).
_DEFAULT_ATTACH_DEVICE = "Cortex-M55"
#: tan-cli#1643: the image ran and its RAM console printed `RESULT FAIL`.
CODE_CONSOLE_RESULT_FAIL = "flash.ram-console-result-fail"


#: What `ram.coreCheck` rests on.
CORE_CHECK_BASIS = (
    "tan gave J-Link the M55-HE's access port 0x00300000; the banner of the session must "
    "show the chip ID (SW-DP), that J-Link used this port, a core behind it and CPUID "
    "0x411FD220. Only the port address tells the HE from the HP"
)


def silicon_for(sdk_root: str | None, sku: str | None) -> str | None:
    """The silicon of `sku` from the SDK metadata. `tan probe` uses it so its attach
    pins the AP exactly as `tan flash --ram` does."""
    from tan.commands.build_output import read_sdk_som_and_soc

    metadata_root = os.path.join(sdk_root, "metadata") if sdk_root else None
    if not (metadata_root and sku and os.path.isdir(metadata_root)):
        return None
    walked = read_sdk_som_and_soc(metadata_root, sku, skipped=[], explain_unsupported=True)
    return walked[0] if walked else None


def _artefact_pair(path: str) -> tuple[str, str]:
    """`(elf, bin)` for a manifest artefact: `zephyr.elf` + `zephyr.bin`."""
    stem, ext = os.path.splitext(path)
    elf = path if ext.lower() == ".elf" else stem + ".elf"
    return elf, os.path.splitext(elf)[0] + ".bin"


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def run_ram_entry(target: FlashTarget, ctx: Any) -> tuple[int, Any, list[str]]:
    """RAM-run one slice. Returns `(rc, entry, text-lines)` like `_flash_entry`."""
    with contextlib.ExitStack() as stack:
        return _run_ram_entry(target, ctx, stack)


def _stage_image(stack: contextlib.ExitStack, data: bytes) -> str:
    """Write the image to a TAN-OWNED temp file with a fixed safe name and return its
    path -- the ONLY path that is ever interpolated into the Commander `loadbin`
    line, so a project-controlled artefact path (newline, quote, `;`) can never reach
    the script. Removed when the entry ends."""
    directory = tempfile.mkdtemp(prefix="tan-ram-")
    stack.callback(shutil.rmtree, directory, True)
    path = os.path.join(directory, "image.bin")
    with open(path, "wb") as fh:
        fh.write(data)
    validate_commander_path(path, "the staged RAM image path")
    return path


def _output_problem(out: Any, image: Any) -> str | None:
    return load_problem(out.stdout, image, out.stderr)


def _report_start(report: dict[str, Any], stdout: str) -> None:
    """`ram.started` when the output proves the load and the start, even if the run is then
    refused, `ram.coreAfterStart` when the core was read (tan-cli#1703) and `ram.caches`."""
    report["ram"]["caches"] = cache_state(stdout)
    start = read_start(stdout)
    if start.problem is None:
        report["ram"]["started"] = True
        if start.core is not None:
            report["ram"]["coreAfterStart"] = start.core
        if start.said is not None:
            report["ram"]["unknownAfterGo"] = start.said


def _load_failure(res: js.SessionResult, image: Any, probe: Any) -> str:
    """Why the load session failed: J-Link's explaining lines with counts, then the usual
    output tail (stderr first), then what is known about the target, then the cause and the
    next step when the cause has a name. The wrapper's stderr alone hid the J-Link error,
    which goes to stdout (tan-cli#1610)."""
    out = res.outputs[-1] if res.outputs else None
    if said := (res.message() or res.problem or "") if out is None else wrapper_failure(res):
        return f"the load session failed: {said}"
    if res.cause is None and (stopped := flash_watchdog.ram_stop(image, out.stdout, probe)):
        return stopped
    if out.success:
        tail = [_output_problem(out, image) or res.problem or ""]
    else:
        found = (exception_problem(out.stdout, unread_is_problem=False),
                 takeover_problem(out.stdout, image, missing_is_problem=False))
        tail = [*filter(None, found), *split_load_failure(fc._captured_lines(out))[1][-4:]]
    explaining, _rest = split_load_failure(fc._console_lines(out.text))
    if not explaining and not tail:
        tail = [f"exited rc={out.returncode}"]
    message = "the load session failed: " + " | ".join([*explaining, *tail])
    resets = describe_fallbacks(reset_fallbacks(out.text))
    if resets:
        did = "was" if "under reset" in resets else "may have been"
        message += f"; the target {did} reset by J-Link's fallback ({resets})"
    state = target_state(out.stdout, image)
    message = f"{message}; {state}" if state else message
    # For an unreachable core J-Link's own lines above say more than the common sentence.
    named = res.cause not in (None, js.Cause.CORE_UNREACHABLE)
    message = f"{message}. {res.message()}" if named else message
    off = flash_watchdog.ram_left_off(image, out.stdout, probe)
    return f"{message.rstrip('.')}.{off}" if off else message


_HALTED_ADVICE = ("If the program does not halt there itself, for example at a breakpoint, check "
                  "that the image is built for this board, then run `tan reset` and try again.")
LOCKED_UP = ("The image was loaded and started, but the core locked up right after the start. "
             "Check that the image is built for this board, then run `tan reset` and try again.")


def after_start(report: dict[str, Any]) -> str:
    ram = report["ram"]
    state = CORE_WORDS.get(ram.get("coreAfterStart"))
    said = f" (J-Link also printed after `go`: `{ram['unknownAfterGo']}`)" if (
        "unknownAfterGo" in ram) else ""
    return (f"{state}, so it is not running now" if state else "running") + said


def stopped_warning(entry_id: str, report: dict[str, Any]) -> str | None:
    """The `flash.ram-stopped-after-start` text when the core halted right after the start, else
    `None` (tan-cli#1703). A program may halt itself, so this is no failure, unless
    `--ram-console` asked for an answer that a stopped image cannot give (`_stopped`)."""
    ram = report.get("ram") or {}
    if (ram.get("coreAfterStart") != "halted" or not ram.get("loaded")
            or report["ramConsole"]["requested"]):
        return None
    return (f"{entry_id}: the core halted right after the start, so the image is not running. "
            f"{_HALTED_ADVICE}")


def _stopped(sessions: RamSessions, console: tuple[int, int] | None) -> str | None:
    """Why the run fails when the core stopped right after the start, else `None`. The RAM
    console is read as a help only: a stopped image may not have come to its result."""
    core, found = sessions.report["ram"].get("coreAfterStart"), sessions.report["ramConsole"]
    asked = found["requested"]
    if core != "locked-up" and not (core == "halted" and asked):
        return None
    read, text = None, ""
    if asked and console is not None:
        read = read_console(sessions, console, 0.0)[0] is None
        for key in ("result", "resultLine"):
            found.pop(key, None)
        text = (found.get("text") or "").strip()
    unread = " The RAM console could not be read." if read is False else ""
    if core == "locked-up":
        said = unread if not read else (
            " The RAM console is empty." if not text else
            " The text in the RAM console is from before that." if sessions.console_is_new else
            " The text in the RAM console can be from another program.")
        return f"{LOCKED_UP}{said}"
    why = ("and the image has no RAM console to read" if console is None else
           "and the RAM console is empty" if read and not text else
           "so this run has no result" if sessions.console_is_new else
           "so tan cannot tell whether the console text is from this image")
    return ("The image was started, but the core stopped right after the start, "
            f"{why}. {_HALTED_ADVICE}{unread}")


def ram_warnings(entry: Any, issues: list[Issue]) -> list[str]:
    """Append the `--ram` warnings of `entry`, failed or not, to `issues`; returns their text."""
    lines: list[str] = []
    stopped = stopped_warning(entry.id, entry.extra)
    if stopped:
        stopped = flash_ram_halt.without_restart(flash_ram_halt.echoed(entry.probe), stopped)
        lines.append(stopped)
        issues.append(Issue("flash.ram-stopped-after-start", "warning", stopped))
    lines.extend(f"{entry.id}: {note.message}" for note in entry.jlink_notes)
    issues.extend(entry.jlink_notes)
    fallbacks = entry.extra.get("jlink", {}).get("resetFallbacks") or {}
    resets = describe_fallbacks(fallbacks)
    if resets:
        message = (
            f"{entry.id}: J-Link {reset_words(fallbacks)[0]} the board on its own during --ram: "
            f"{resets} (session: {', '.join(fallbacks['sessions'])}). {reset_words(fallbacks)[1]} "
            "Run the command again if this run failed."
        )
        lines.append(message)
        issues.append(Issue("flash.ram-reset-fallback", "warning", message))
    if entry.ram_watch_incomplete:
        lines.append(entry.ram_watch_incomplete)
        issues.append(Issue("flash.ram-watch-incomplete", "warning", entry.ram_watch_incomplete))
    retried = retried_warning(entry.id, entry.extra)
    if retried:
        lines.append(retried)
        issues.append(Issue("flash.ram-session-retried", "warning", retried))
    empty = empty_console_warning(entry.id, entry.extra)
    if empty:
        lines.append(empty)
        issues.append(Issue("flash.ram-console-empty", "warning", empty))
    return lines


def _run_ram_entry(
    target: FlashTarget, ctx: Any, stack: contextlib.ExitStack
) -> tuple[int, Any, list[str]]:
    kind, entry_id = target.kind, target.id
    lines: list[str] = [f"flash: {kind} '{entry_id}' -> {METHOD}"]
    report: dict[str, Any] = {}
    probe_echo: dict[str, Any] | None = None
    sessions: RamSessions | None = None

    def entry(status: str, rc: int, message: str, **kw: Any) -> Any:
        if sessions is not None:
            sessions.finish()
            kw["jlink_notes"] = tuple(replace(n, message=told(sessions, n.message)) for n in sessions.notes)
            if probe_echo is not None and sessions.runner.serial is not None:
                probe_echo["serial"] = sessions.runner.serial
        return fc._Entry(
            kind=kind, id=entry_id, method=METHOD, status=status, rc=rc, message=told(sessions, message),
            probe=probe_echo, extra=report, **kw,
        )

    def fail(message: str, code: str | None = CODE_FAILED, **kw: Any) -> tuple[int, Any, list[str]]:
        text = told(sessions, f"{METHOD}[{entry_id}]: {message}")
        lines.append(f"  FAIL: {text}")
        return 1, entry("failed", 1, text, issue_code=code, **kw), lines

    if kind != "slice":
        return fail("only a slice can be RAM-run, not a helper MCU")
    if refusal := ram_run.core_refusal(entry_id):
        return fail(refusal, ram_run.CODE_CORE_UNSUPPORTED)
    port, refusal = flash_ram_port.find(ctx, target)  # before the image: no rebuild helps
    if refusal is not None:
        return fail(refusal, ram_port.CODE_UNPROVEN)
    if not isinstance(target.flash_args, dict) and target.flash_args is not None:
        return fail("flash_args is not a mapping")
    # `--watch` is refused before anything is read or spawned, under --dry-run too.
    watch_ms = int(round(max(ctx.ram_wait, 0.0) * 1000))
    try:
        watches = ram_watch.parse_watches(ctx.ram_watch)
        watch_script = ram_watch.watch_lines(watches, watch_ms) if watches else []
    except ram_watch.WatchError as err:
        return fail(str(err), err.code)
    flash_args: Any = dict(target.flash_args or {})

    # ── the image ──
    artefact = target.output_artefact
    if not artefact or fc.is_pending(artefact):
        return fail("the slice has no built output_artefact; run `tan build` first")
    elf_path, bin_path = _artefact_pair(
        fc.resolve_artefact_path(artefact, ctx.build_root, ctx.sdk_root, fc._is_file)
    )
    try:
        # These strings appear in messages and the transcript header, and a control character in a
        # path is never legitimate. (The script itself only ever sees the staged copy.)
        validate_commander_path(elf_path, "the ELF path")
        validate_commander_path(bin_path, "the binary path")
        validate_identifier(entry_id, "the flash target id")
    except FlashPlanError as err:
        return fail(str(err))
    try:
        elf_bytes, bin_bytes = _read(elf_path), _read(bin_path)
    except OSError as err:
        return fail(f"cannot read the built image ({err}); expected {elf_path} and {bin_path}")
    try:
        silicon_out: list[str] = []
        apertures = _load_apertures(ctx, entry_id, silicon_out)
        image = plan_ram_image(parse_elf(elf_bytes), bin_bytes, core_id=entry_id, apertures=apertures)
    except RamRunError as err:
        return fail(str(err), err.code)
    silicon = silicon_out[0] if silicon_out else None
    shared = flash_ram_memory.plan(ctx, entry_id, silicon, elf_bytes, image, apertures, elf_path)

    # ── J-Link: trusted binary, probe selection, parameters ──
    found = jr.find_jlink(ctx.jlink_path, ctx.project_dir)
    report["jlink"] = {"binary": found.path if found is not None else None,
                       "binarySource": found.source if found else None}
    if found is None and not ctx.dry_run:
        report["connection"] = jr.connection_data(js.Cause.JLINK_MISSING)
        return fail(jr.no_jlink_words(ctx.jlink_path, ctx.project_dir))
    try:
        flash_args, selection, snapshot = fc._flow_d_probe_selection(flash_args, ctx)
        probe_echo = fc._probe_echo(selection, ctx)
        if selection is not None and selection.refusal_code is not None:
            report["connection"] = jr.connection_data(jr.selection_cause(selection))
            words = jr.selection_words(selection, snapshot)
            lines.append(f"  FAIL: {words}")
            return 1, entry("failed", 1, words, probe_refusal=selection.refusal_code), lines
        serial = fa_str_checked(flash_args, "jlink_serial", False)
        device = fa_str(flash_args, "jlink_device") or _DEFAULT_ATTACH_DEVICE
        validate_identifier(device, "jlink_device", destination="a J-Link Commander script line")
        if not device.startswith("Cortex-"):
            # The part-number FLASH profile (`jlink_flash_device`) unlocks the MRAM
            # loader and will not re-halt a running core; the bench's JLINK_DEVICE_READ
            # contract is the generic core profile for every RAM-run attach.
            raise FlashPlanError(
                f"jlink_device '{device}' is a part-number profile, not a generic core "
                f"profile; a RAM-run attaches with '{_DEFAULT_ATTACH_DEVICE}' (the part "
                "profile unlocks the MRAM loader and cannot re-halt a live core)"
            )
        speed = jlink_speed(flash_args)
        if serial is not None:
            validate_identifier(serial, "jlink_serial", destination=fc._JLINK_SERIAL_DESTINATION)
        fc.validate_flow_d_preflight_args(flash_args)
    except FlashPlanError as err:
        return fail(str(err))

    try:
        staged = _stage_image(stack, bin_bytes)
        pre = preamble(serial, speed, device, ap_addr=port)
        image = replace(with_cache_reset(image, staged), watchdog=flash_watchdog.for_ram(ctx, staged))
        image = with_clears(image, staged, bool(ctx.ram_console))
    except (OSError, FlashPlanError, RamRunError) as err:
        return fail(f"cannot prepare the RAM-run ({err})")
    # `image.base`/`entry` and the console address/size are ints rendered with
    # `0x%X` by `ram_run`; the symbol NAME never reaches a script at all.
    console = image.console
    # A watch session already spans the whole --wait window, so it needs no extra Sleep.
    hold = (
        os.environ.get(HOLD_ENV) == "1" and bool(ctx.ram_console) and console is not None
    )
    hold_ms = watch_ms if hold and not watches else 0
    load = load_script(pre, commander_path(staged), image, watch_script, hold_ms)
    options = ("-device", device, "-if", "SWD", "-speed", str(speed), "-ExitOnError", "1")
    selected = "ram" if console is not None else "uart"
    ram_console: dict[str, Any] = {
        "selected": selected,
        "symbol": CONSOLE_SYMBOL if console else None,
        "address": f"0x{console[0]:08X}" if console else None,
        "size": console[1] if console else None,
        "requested": bool(ctx.ram_console),
    }
    report["ramConsole"] = ram_console
    report["ram"] = {
        "elf": elf_path, "binary": bin_path, "stagedImage": staged, "loadAddress": f"0x{image.base:08X}",
        "size": image.size, "entry": f"0x{image.entry:08X}",
        "initialSp": f"0x{image.initial_sp:08X}",
        "spNote": "from the vector table; written to MSP_S by tan before the start, no reset",
        "wait": ctx.ram_wait, "writesMram": False, "watchdog": flash_watchdog.of_ram(ctx, image),
        "holdSession": hold, "sharedMemory": shared.data(), "caches": cache_state(""),
    }
    if watches:
        report["ram"]["watch"] = {
            "specs": [
                {"address": f"0x{w.address:08X}", "words": w.words, "periodMs": w.period_ms}
                for w in watches
            ],
            "durationMs": watch_ms,
            "timeBasis": "scheduled",
            "access": "mem32 (read-only)",
        }
    report["plan"] = {
        "argv": js.session_argv(options),
        "preflightScript": js.full_script(probe_plan.dp_script(pre)).splitlines(),
        "jlinkScript": js.full_script(load).splitlines(),
        "coreCheckScript": js.full_script(core_check_script(pre)).splitlines(),
        "haltCheckScript": js.full_script(halt_script(pre)).splitlines(),
        "consoleReadScript": (
            js.full_script(read_script(pre, *console)).splitlines()
            if console and ctx.ram_console else None
        ),
    }
    missing_symbol = bool(ctx.ram_console and console is None)
    warn_missing = {"ram_console_missing": True} if missing_symbol else {}
    size_at = f"{image.size} B at 0x{image.base:08X}"
    start = f"PC=0x{image.entry:X}, SP=0x{image.initial_sp:X} (vector table)"
    planned = f"would load {size_at} and run it, {start}{clear_note(image)}"

    if ctx.dry_run:
        msg = (f"{METHOD}[{entry_id}]: {planned}; no MRAM write; nothing spawned"
               f"{flash_ram_memory.preview(shared)}")
        lines.append(f"  {msg}")
        return 0, entry("ok", 0, msg, trcena_note=True, trcena_hold=hold, **warn_missing), lines

    # ── the confirm gate (bench round 7) ──
    # The run halts the core and REPLACES the running image, without a reset: it is gated like
    # every other write. Without --confirm (or ALP_FLASH_FORCE=1 / flash_args.confirm) it
    # previews and exits non-zero, exactly as an unconfirmed flash does.
    try:
        confirmed = ctx.force_confirm or bool(fa_bool_checked(flash_args, "confirm"))
    except FlashPlanError as err:
        return fail(str(err))
    if not confirmed:
        msg = (
            f"{METHOD}[{entry_id}]: {planned}{flash_ram_memory.preview(shared)} -- NOT run: "
            f"{confirm_gate_note('--confirm was not given')}. --ram halts the core and replaces the "
            "running image. It resets nothing: peripherals keep the previous firmware's state."
        )
        lines.append(f"  {msg}")
        return 0, entry("planned", 0, msg, **warn_missing), lines

    # ── the sessions ──
    expected, source = expected_dpidr(fa_str_checked(flash_args, "expect_dpidr", True), silicon)
    guard = fc._ProbeGuard(selection, snapshot, ctx.enumerate_probes, probe_echo)
    sessions = RamSessions(
        report, stack.enter_context(contextlib.closing(jr.JlinkRunner(found, f"tan flash --ram [{entry_id}]",
            jr.transcript_file(f"{METHOD}-{entry_id}", ctx.build_root), guard, asks=open_flash.for_ram(ctx, report)))),
        options, pre, probe_wording(ctx, target), expected, source, dtcm_kb=apertures.dtcm_kb)
    if ctx.require_dpidr and expected is None:
        return fail(
            "ALP_FLASH_REQUIRE_DPIDR=1 is set, flash_args.expect_dpidr / jlink_device are not "
            "both set and tan does not know the SW-DP ID of this board -- refusing to run with "
            "no wrong-board guard"
        )
    unarmed = expected is None
    refusal = (sessions.check_board() or _core_refusal(sessions, ctx.assume_he)
               or flash_ram_memory.check(sessions, ctx, shared))
    with flash_ram_halt.state_told(sessions):
        refusal = refusal or flash_ram_memory.halt(sessions, ctx, shared)  # last: the core stays halted
        if refusal is None and not sessions.resets_caches:  # `halt_core` shows another cache
            image = replace(image, reset_caches=False)
            load = load_script(pre, commander_path(staged), image, watch_script, hold_ms)
        if refusal is None:
            started = time.monotonic()
            refusal, transcript = _load(
                sessions, load, image, _load_limit_s(watches, watch_ms, hold_ms), shared)
            spawn_ms = int(round((time.monotonic() - started) * 1000))
        words = flash_ram_halt.let_run(sessions, refusal) if refusal is not None else ""
    missed = None
    if watches and report["ram"].get("loaded"):  # tan-cli#1436; also when the core is not proven
        report["watch"] = ram_watch.parse_samples(ram_watch.after_go(transcript), watches, watch_ms)
        report["ram"]["watch"]["spawnMs"] = spawn_ms
        missed = _watch_note(entry_id, report["watch"])
    if refusal is not None:
        return fail(words, refusal.code, probe_refusal=refusal.probe, ram_watch_incomplete=missed)

    trouble = report["ram"]["coreCheck"]["resetFailures"]
    notes = {"preflight_unarmed": unarmed, "reset_unconfirmed": bool(trouble), "trcena_note": True,
             "trcena_hold": hold, "ram_watch_incomplete": missed, **warn_missing}
    if (stopped := _stopped(sessions, console)) is not None:
        return fail(with_cause(shared, stopped), **notes)
    cleared = clear_note(image) if sessions.console_is_new else ""
    message = f"{METHOD}[{entry_id}]: loaded {size_at}, {start}{cleared}; {after_start(report)}"
    if trouble:
        message += "; the core check reported halt/reset trouble (" + ", ".join(trouble) + ")"
    if ctx.ram_console and console is None:
        message += (
            f"; no {CONSOLE_SYMBOL} symbol -- this build selected the UART console "
            "(read it on the console, e.g. `tan monitor`); nothing to read over SWD"
        )
    elif ctx.ram_console:
        # A watch or hold session has already run for the whole --wait window.
        refusal, note = read_console(sessions, console, 0.0 if watches or hold else ctx.ram_wait)
        if (crash := crash_refusal(sessions)) is not None:
            return fail(with_cause(shared, crash.text), crash.code, **notes)
        refusal = refusal or old_text_refusal(sessions, image)
        if refusal is not None:
            return fail(refusal.text, refusal.code, probe_refusal=refusal.probe)
        if ram_console["result"] == "fail" and ctx.ram_result_gate:
            said = ("the image was loaded and ran, but its RAM console reported "
                    f"`{ram_console['resultLine']}`")
            return fail(with_cause(shared, said), CODE_CONSOLE_RESULT_FAIL, **notes)
        message += note
    lines.append(f"  ok: {message}")
    return 0, entry("ok", 0, message, **notes), lines


def _load_limit_s(watches: Any, watch_ms: int, hold_ms: int) -> float:
    """The load session's time limit: a watch or hold session lasts for the --wait window."""
    work = 0.0
    if watches:
        work = ram_watch.session_timeout_s(watches, watch_ms)
    elif hold_ms:
        work = hold_ms / 1000 + ram_watch.TIMEOUT_MARGIN_S
    return max(js.time_limit_s(js.Kind.RAM_LOAD), work)


def _core_refusal(sessions: RamSessions, assume_he: bool) -> Refusal | None:
    """Which core did the attach land on (tan-cli#1354)? `None` to go on.

    The banner of the session decides (`ram_run.core_check`), first of all the access port that
    reports `Core found`. tan reads no memory for it: such a read can leave the debug port stuck
    (tan-cli#1749). Only the M55-HE's port proceeds; --assume-he never overrides HP evidence."""
    report, res = sessions.report, sessions.check_core()
    refusal = sessions.probe_refusal(res)
    if refusal is not None:
        return refusal
    verdict, evidence, bad, check_text, attempts = check_summary(res, sessions.pinned)
    # `resetFailures`: halt/reset trouble the CHECK session itself reported (it halts nothing,
    # but a core that is already unhaltable says so on connect).
    report["ram"]["coreCheck"] = {
        "verdict": verdict, **evidence, "assumeHe": bool(assume_he),
        "basis": CORE_CHECK_BASIS,
        **({"sessionError": bad} if bad else {}), "attempts": attempts,
        "resetFailures": list(trouble_markers(check_text)),
    }
    report["jlink"]["attachedCore"] = evidence.get("ap")
    note = transcript_note(report, "coreCheck")
    if res.cause is js.Cause.WRONG_CHIP:
        return Refusal(f"{res.message()} Nothing was loaded.{note}")
    if verdict == "hp":
        return Refusal(
            "the probe is attached to the M55-HP core (J-Link's Core-found access port is "
            "the HP's 0x00200000) -- refusing to load the HE image into it. Select the HE core's "
            "debug port. --assume-he never overrides HP evidence.", CODE_CORE_MISMATCH,
        )
    if (res.stopped and is_early(res.words)) or (
            res.cause is js.Cause.CORE_UNREACHABLE and any(f.reset_fallback for f in res.seen)):
        return Refusal(f"{res.message()} Nothing was loaded.{note}", CODE_CORE_UNCONFIRMED)
    # A failed session loads nothing, whatever it named; --assume-he covers only evidence that
    # is missing in a session that ended well.
    failed = not res.ok or bad is not None
    if verdict == "he" and not failed:
        return None
    again = bool(res.outputs) and read(judged(res.outputs[-1]).stdout).starts > 1
    unknown = verdict in OVERRIDABLE_VERDICTS and not (
        failed or res.facts.core_error or not res.stopped or again)
    if assume_he and unknown:
        report["ram"]["coreCheck"]["assumed"] = sessions.assumed = True
        return None
    why = res.message() or bad or res.problem or evidence.get("problem")
    named = again if "problem" in evidence else None
    return Refusal(_unconfirmed(res, verdict, why, note, unknown, named),
                   CODE_CORE_UNCONFIRMED)


def _unconfirmed(
    res: js.SessionResult, verdict: str, bad: str | None, note: str, overridable: bool,
    again: bool | None,
) -> str:
    """`again`: J-Link named a core, and it was started more than once; `None`: it named none."""
    still_runs = not res.stopped and "End the J-Link process" not in (bad or "")
    return (
        f"Refusing to load. tan cannot confirm that the attached core is the M55-HE ({verdict}"
        + (f": {bad}" if bad else "")
        + ")."
        + (
            " Another core answers than the M55-HE, which is not overridable. Check the board and "
            "the part in the project."
            if verdict == "conflict"
            else " The check session failed, so what it named is no proof."
            if verdict == "he"
            else " Run the command again."
            if again
            else " J-Link found a core, but tan cannot read which one. Another J-Link version can "
            "help."
            if again is not None
            else " J-Link named no Core-found access port tan can place "
            "(HE 0x00300000), or the check session could not be read."
            if ap_verdict(res.facts.attached) != "he"
            else ""
        )
        + note
        + (
            " --assume-he overrides this at your own risk (the bench has seen the "
            "generic attach land on HE 6 of 6 times, which is not proof); it never "
            "overrides HP evidence or a contradiction."
            if overridable
            else f" {js.MAY_STILL_RUN} Then run the command again."
            if still_runs
            else ""
        )
    )


def _load(
    sessions: RamSessions, script: str, image: Any, limit_s: float, shared: SharedMemory
) -> tuple[Refusal | None, str]:
    """Load and start the image: `(why it failed or None, the output)`."""
    report = sessions.report
    res = sessions.load(script, limit_s, lambda out: _output_problem(out, image))
    text = res.outputs[-1].text if res.outputs else ""
    if text:
        report["jlink"]["transcriptTail"] = fc.transcript_tail(text)
        _report_start(report, res.outputs[-1].stdout)
        sessions.console_is_new = ram_console_clear.proven(judged(res.outputs[-1]).stdout, image)
        flash_watchdog.ram_judged(report["ram"]["watchdog"], image, res.outputs[-1].stdout)
    refusal = sessions.probe_refusal(res)
    if refusal is not None:
        state = target_state(res.outputs[-1].stdout, image) if res.outputs else ""
        return Refusal(refusal.text + (f" On that probe: {state}." if state else ""),
                       probe=refusal.probe), text
    if not res.ok:
        why = _load_failure(res, image, sessions.runner.guard) + retry_note(report, "load")
        # A failure with a named cause (the cable, a J-Link crash) is not the image's.
        written = res.cause is None and loadbin_sent(text)
        return Refusal(with_cause(shared, why) if written else why, CODE_FAILED), text
    # tan-cli#1497: from here the image IS on the board and was started,
    # whatever fails next; `model run --device` reads this to keep its provenance.
    report["ram"]["loaded"] = True
    return _other_core(report, text) or _unproven_load(sessions, res), text


def _unproven_load(sessions: RamSessions, res: js.SessionResult) -> Refusal | None:
    """The load session is judged by the rule of the core check too. After the load tan can only
    report it."""
    why = sessions.unproven(res)
    if why is None:
        return None
    conflict = core_check(judged(res.outputs[-1]).stdout, sessions.pinned)[0] == "conflict"
    return Refusal(
        "the image was loaded and started, but the output of the load session does not prove that "
        f"this was the M55-HE: {why}. Run `tan reset`, then run the command again."
        + transcript_note(sessions.report, "load"),
        CODE_CORE_MISMATCH if conflict else CODE_CORE_UNCONFIRMED)


def _other_core(report: dict[str, Any], transcript: str) -> Refusal | None:
    """The load is a SEPARATE J-Link session: it can attach to a different AP than the check
    did (a probe that re-enumerated). After the fact, but loud -- the image may now be in the
    wrong core. Both attaches are reported."""
    jlink, loaded_on = report["jlink"], attached_core(transcript)
    checked_on = jlink.get("attachedCore")
    if not (loaded_on and loaded_on.get("apAddr")):
        # Not silently skipped: say the load banner named no Core-found AP.
        jlink["attachedCoreAtLoad"] = None
        jlink["attachedCoreAtLoadNote"] = (
            "the load transcript named no Core-found access port, so the load session's "
            "core was not compared with the core check's"
        )
        if checked_on is None and loaded_on:
            jlink["attachedCore"] = loaded_on
        return None
    jlink["attachedCoreAtLoad"] = loaded_on
    differs = bool(checked_on) and checked_on.get("apAddr") != loaded_on.get("apAddr")
    if not differs and ap_verdict(loaded_on) != "hp":
        return None
    return Refusal(
        f"the load session attached to AP {loaded_on.get('apAddr')} "
        f"({ap_verdict(loaded_on)}) but the core check attached to AP "
        f"{(checked_on or {}).get('apAddr')}: the image may have been loaded into the "
        "WRONG core. Run `tan reset`, which starts both cores from the flash memory again, before "
        "you run anything else.", CODE_CORE_MISMATCH,
    )


def _watch_note(entry_id: str, samples: list[dict[str, Any]]) -> str | None:
    missing = sum(1 for s in samples if s["values"] is None)
    if missing == len(samples):
        return (
            f"{entry_id}: --watch returned NO data: none of the {len(samples)} samples has a "
            "mem32 dump in the J-Link transcript (all values: null); the watched addresses "
            "were not read -- see the transcript"
        )
    if missing:
        return (
            f"{entry_id}: {missing} of {len(samples)} --watch samples have no mem32 dump in "
            "the J-Link transcript (values: null); the rest are in data.watch[]"
        )
    return None


def _load_apertures(ctx: Any, core_id: str, silicon_out: list[str] | None = None) -> Any:
    """The core's code/data apertures from the SoC metadata of the SDK in use
    (`sram_banks_kb` of the manifest SKU's silicon variant). Refuses -- never guesses a
    size -- when the SDK metadata, the SoM preset or the variant's banks cannot be
    read."""
    from tan.commands.build_output import read_sdk_som_and_soc
    from tan.core.size import resolve_variant, sram_banks

    metadata_root = os.path.join(ctx.sdk_root, "metadata") if ctx.sdk_root else None
    why: list[str] = []
    walked = (
        read_sdk_som_and_soc(metadata_root, ctx.sku, skipped=why, explain_unsupported=True)
        if metadata_root and ctx.sku and os.path.isdir(metadata_root)
        else None
    )
    if walked is None:
        raise RamRunError(
            f"cannot bound the image: no readable SoM preset / SoC metadata for "
            f"'{ctx.sku}' under {metadata_root}"
            + (f" ({'; '.join(why)})" if why else "")
            + " -- refusing to guess the TCM sizes"
        )
    silicon, silicon_variant, variants, _flash_mb, _cores = walked
    if silicon_out is not None:
        silicon_out.append(silicon)  # the one metadata walk also names the part
    variant = resolve_variant(silicon_variant, ctx.sku, variants)
    apertures = apertures_for(core_id, sram_banks(variant)) if variant else None
    if apertures is None:
        raise RamRunError(
            f"cannot bound the image: the SoC variant for '{ctx.sku}' lists no "
            f"ITCM/DTCM bank for core '{core_id}' -- refusing to guess the TCM sizes"
        )
    return apertures
