# SPDX-License-Identifier: Apache-2.0
"""What a `tan flash --ram` load transcript proves, and the resets J-Link did on its own
(tan-cli#1610). Pure logic, no IO; the script it judges is `tan.core.ram_run.load_script`.
The wording and the count of those resets are `tan.core.jlink_output`'s."""
from __future__ import annotations

import re
from collections.abc import Sequence

from tan.core import dhcsr, ram_cache
from tan.core.flow_d_report import SKIPPED_RESET
from tan.core.jlink_output import (
    CONNECT_UNDER_RESET, RESET_PIN_FALLBACK, commands, exec_error, parse_mem32, reset_fallbacks,
)
from tan.core.jlink_session import BOARD_MAY_BE_RESET, BOARD_WAS_RESET
from tan.core.ram_run import (
    DHCSR_LINE,
    KEEP_HALTED,
    LET_RUN,
    WRITE_FAILED,
    XPSR_LINE,
    RamImage,
    _window,
    takeover_lines,
    trouble_markers,
)
from tan.core.watchdog import found_in
from tan.core.ram_start import (
    CORE_WORDS,
    _answers,
    _odd,
    _rejected,
    check_session,
    read_start,
    start_problem,
    unchecked,
)

#: The J-Link lines that explain a failed load session.
_LOAD_FAILURE_MARKERS = (
    "s_reset_st never gets set",
    RESET_PIN_FALLBACK,
    "attach to cpu failed",
    CONNECT_UNDER_RESET,
    WRITE_FAILED.lower(),
)
#: Other lines of a reset J-Link performs or tries, besides its `Reset: ` lines.
_RESET_SIGNS = (
    "performing implicit reset", "aircr.sysresetreq", "vectreset", "s_reset_st never gets set",
)
_GO_ECHO = re.compile(r"^J-Link>go\s*$", re.MULTILINE)
#: `target_state` says it together with the advice to run `tan reset`.
PREVIOUS_HALTED = "the previous firmware was halted"
#: That advice. `flash_ram_halt.let_run` takes it out when an earlier flash may be incomplete.
RESET_RESTORES = ", `tan reset` restores the board"


def describe_fallbacks(counts: dict) -> str:
    """`reset pin x4, connect under reset x6`; empty when neither happened."""
    named = (("reset pin", "resetPin"), ("connect under reset", "connectUnderReset"))
    return ", ".join(f"{label} x{counts[key]}" for label, key in named if counts.get(key))


def reset_words(counts: dict) -> tuple[str, str]:
    """`(verb, sentence)` for the resets in `counts`. Only connect under reset is measured to reset
    the whole board; J-Link can also announce the reset pin and not pulse it."""
    if counts.get("connectUnderReset"):
        return "reset", BOARD_WAS_RESET
    return "may have reset", BOARD_MAY_BE_RESET


def loadbin_sent(transcript: str) -> bool:
    """J-Link echoed `loadbin`, so the target's memory may be written."""
    return any(c.partition(" ")[0] == "loadbin" for c in commands(transcript))


def cache_state(transcript: str) -> dict[str, str | None]:
    """`ram.caches` of a load session (`ram_cache.readings`)."""
    return ram_cache.readings(_answers(transcript))


def split_load_failure(lines: Sequence[str]) -> tuple[list[str], list[str]]:
    """`(explaining, rest)`: the lines that carry a load-failure marker, one per marker
    combination in order of appearance with ` (xN)` when repeated, and every other line."""
    seen: dict[tuple[str, ...], list] = {}
    rest: list[str] = []
    for line in lines:
        key = tuple(m for m in _LOAD_FAILURE_MARKERS if m in line.lower())
        if key:
            seen.setdefault(key, [line.strip(), 0])[1] += 1
        else:
            rest.append(line)
    return [f"{text} (x{n})" if n > 1 else text for text, n in seen.values()], rest


def takeover_problem(transcript: str, image: RamImage, *, missing_is_problem: bool = True) -> str | None:
    """The first register or memory command tan sent that J-Link did not confirm, or `None`.
    A register must come back as `NAME = <value written>`, a word as `Writing <value> ->
    <address>` (the write only: ICSR does not read back as written). A command without an
    echo did not run; `missing_is_problem=False` is for a session that stopped early. With
    `image.reset_caches` the routine must also have emptied the caches (`ram_cache.run_problem`), and
    the CCR must read back as reset (`ram_cache.problem`)."""
    written: dict[str, int] = {}
    answers = _answers(transcript)
    first = {echo: "\n".join(lines) for echo, lines in reversed(answers)}
    routine = (ram_cache.XPSR_LINE,) if image.reset_caches else ()
    for echo in (*takeover_lines(image), *routine, XPSR_LINE):
        words = echo.split()
        answer = first.get(echo)
        if answer is None:
            if missing_is_problem:
                return f"J-Link did not run `{echo}`: the transcript has no echo of it"
            continue
        if words[0] == "w4":
            ok = answer.upper() == f"WRITING {int(words[2], 16):08X} -> {int(words[1], 16):08X}"
        else:
            if words[0] == "WReg":
                written[words[1]] = int(words[2], 16)
            got = re.fullmatch(rf"{words[1]}\s*=\s*(?:0x)?([0-9A-Fa-f]+)", answer)
            ok = got is not None and int(got[1], 16) == written.get(words[1])
        if not ok:
            return f"J-Link did not confirm `{echo}`: {' | '.join(answer.splitlines()) or 'no output'}"
    if not image.reset_caches:
        return None
    for echo in ram_cache.START_LINES:
        if echo not in first and missing_is_problem:
            return f"J-Link did not run `{echo}`: the transcript has no echo of it"
        if refused := _rejected(f"`{echo}`", _odd(first.get(echo, "").splitlines())):
            return refused
    return (ram_cache.run_problem(answers, missing_is_problem=missing_is_problem)
            or ram_cache.problem(ram_cache.readings(answers), missing_is_problem=missing_is_problem))


def halt_problem(transcript: str) -> str | None:
    """Why DHCSR, read right after the `halt` of a load or halt session, does not prove that the
    core is halted, or `None`. It comes before the first write (tan-cli#1743)."""
    answers = _answers(transcript)
    at = next((i for i, (command, _) in enumerate(answers) if command == "halt"), len(answers))
    command, lines = answers[at + 1] if at + 1 < len(answers) else ("", [])
    words = dhcsr.samples("\n".join(lines)) if command == DHCSR_LINE else []
    value = words[0] if words else None
    return None if dhcsr.proves_halt(value) else (
        f"the core was not proven halted after `halt` ({dhcsr.describe(value)})")


def keep_halted_problem(transcript: str) -> str | None:
    """Why the core may run again when a halt or load session ends, or `None`: J-Link refused the
    setting. V10.16 answers `OK (returned: 1)` and V9.74 nothing, and both keep the core halted
    (recorded: `fixtures/jlink_transcripts/*/halt-check.txt`). `transcript` is J-Link's own output.
    DHCSR proves the halt, here and again in the load session (tan-cli#1743)."""
    error = exec_error(transcript, KEEP_HALTED)
    return None if error is None else f"J-Link answered `{error}` to `{KEEP_HALTED}`"


def stayed_halted_problem(transcript: str) -> str | None:
    """For a session that reads between two looks at DHCSR: why the last one does not prove that the
    core stood still all the time, or `None`. The first look clears the mark of an earlier reset."""
    words = dhcsr.samples(transcript)
    last = words[-1] if len(words) > 1 else None
    if not dhcsr.proves_halt(last):
        return f"the core was not proven halted after the read ({dhcsr.describe(last)})"
    return "the core was reset during the read" if last & dhcsr.S_RESET_ST else None


def exception_problem(transcript: str, *, unread_is_problem: bool = True) -> str | None:
    """Why the halted core cannot take a new image: an exception was active (IPSR not 0)
    before `loadbin`, or, with `unread_is_problem`, no IPSR was printed. What the core shows after tan's
    own routine ran is not from the old program (`ram_cache.run_problem`)."""
    halted = transcript.partition("J-Link>halt")[2].partition("J-Link>loadbin")[0].partition("J-Link>SetPC")[0]
    found = re.findall(r"\bIPSR = ([0-9A-Fa-f]{3})\b", halted)
    active = next((v for v in found if int(v, 16)), None)
    if active is None and (found or not unread_is_problem):
        return None
    what = (
        f"an exception was active when the core was halted (IPSR = {active})" if active
        else "the IPSR could not be read after the halt, so an exception may have been active"
    )
    return (
        f"{what}; no debugger write clears one (alp-sdk#2422). Run `tan reset`, then retry"
    )


def reset_line(transcript: str) -> str | None:
    """The first line in which J-Link reports a reset of the target, an attempt at one, or
    halt/reset trouble. For the load session only: nothing in it may reset the target."""
    for line in map(str.strip, transcript.splitlines()):
        low = line.lower()
        if not line.startswith("J-Link>") and (
            low.startswith("reset: ") or any(m in low for m in _RESET_SIGNS)
            or trouble_markers(line) or any(reset_fallbacks(line).values())
        ):
            return line
    return None


def vector_problem(transcript: str, image: RamImage) -> str | None:
    """The vector table `mem32` read back after `loadbin` when it is not the image's."""
    window = _window(transcript, f"mem32 0x{image.base:X}, 0x2") or ""
    if parse_mem32(window, image.base, 2) == (image.initial_sp, image.reset_vector):
        return None
    return (
        f"the vector table read back at 0x{image.base:X} is not the image's "
        f"({image.initial_sp:08X} {image.reset_vector:08X}): {window.strip() or 'no output'}"
    )


def _core_now(transcript: str) -> str:
    """What the core does after a session that stopped behind the first write. "should": no board run
    has shown yet that `KEEP_HALTED` holds there (tan-cli#1750)."""
    answers = _answers(transcript)
    sent = [command for command, _ in answers]
    if KEEP_HALTED not in sent:
        return ""
    if exec_error(transcript, KEEP_HALTED):
        return ", and the core may run again"
    # A `halt` that failed has an echo too, so only what was read behind the last one counts.
    last = max((n for n, command in enumerate(sent) if command == "halt"), default=len(sent))
    said = {command: "\n".join(lines) for command, lines in answers[last:]}
    words = dhcsr.samples(said.get(DHCSR_LINE, ""))
    halted = dhcsr.proves_halt(words[-1]) if words else re.search(r"^PC = ", said.get("Regs", ""), re.M)
    if halted and "g" not in sent[last:]:
        return ", and the core should stay halted"
    return ", and the core may be in the cache routine of tan" if "g" in sent else ", and the core may be running"


def image_may_run(transcript: str) -> bool:
    """Without `go`: J-Link lets the core run when it closes the session, and `setpc` already points to
    the image."""
    sent = commands(transcript)
    return any(line.startswith("setpc ") for line in sent) and (
        LET_RUN in sent or exec_error(transcript, KEEP_HALTED) is not None)


def target_state(transcript: str, image: RamImage) -> str:
    """What a FAILED load session left behind, from what its stdout proves. Empty when
    J-Link echoed no command at all."""
    if "J-Link>" not in transcript:
        return ""
    start = read_start(transcript)
    if start.problem is None and vector_problem(transcript, image) is None:
        stopped = CORE_WORDS.get(start.core)
        return f"the image was {stopped}" if stopped else "the image is running in an untrusted state"
    if _GO_ECHO.search(transcript):
        return "`go` was sent, so the core may be running in an untrusted state"
    if image_may_run(transcript):
        return ("`go` was not sent, but J-Link may have started the image when it closed the session, so it "
                f"may be running in an untrusted state{RESET_RESTORES}")
    partly = " and RAM may be partly written" if "J-Link>loadbin " in transcript else ""
    changed = (  # "may": the first write can itself be the one J-Link rejected
        f"; {PREVIOUS_HALTED} and its registers may have been changed{_core_now(transcript)}{RESET_RESTORES}"
        if f"J-Link>{takeover_lines(image)[0]}" in transcript else ""
    )
    if "Script processing completed." not in transcript:
        return f"the transcript stops before the start{partly}{changed}"
    return f"the image was not started{partly}{changed}"


def load_problem(transcript: str, image: RamImage, stderr: str = "") -> str | None:
    """Every reason not to trust a load session that J-Link itself called successful.
    `transcript` is its stdout; `stderr` is searched only for connect failures and resets.
    An active exception comes first, next to any other problem: it needs `tan reset`, and
    it can be what made another check fail."""
    active = exception_problem(transcript, unread_is_problem=False)
    other = _session_problem(transcript, image, stderr)
    return " | ".join(filter(None, (active, other))) or exception_problem(transcript)


def _session_problem(transcript: str, image: RamImage, stderr: str) -> str | None:
    """[`load_problem`] without the exception check."""
    everything = f"{transcript}\n{stderr}"
    problem = (
        check_session(everything, loadbin=False) or start_problem(transcript)
        or halt_problem(transcript) or takeover_problem(transcript, image) or unchecked(transcript)
        or keep_halted_problem(transcript)
        or (image.watchdog and found_in(transcript, image.watchdog.base).problem)
    )
    if problem:
        return problem
    reset = reset_line(everything)
    if reset:
        return (
            "J-Link reported a reset or halt problem in the load session, which must not reset "
            f"the target: `{reset}`"
        )
    # In each answer: a script with a RAM console has more than one `loadbin` (tan-cli#1693).
    if any(SKIPPED_RESET not in "\n".join(said) for command, said in _answers(transcript)
           if command.startswith("loadbin ")):
        return f"J-Link did not say `{SKIPPED_RESET}`, so `loadbin` may have reset the target"
    return vector_problem(transcript, image)
