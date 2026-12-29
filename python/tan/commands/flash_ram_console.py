# SPDX-License-Identifier: Apache-2.0
"""The console read of `tan flash --ram --ram-console`: the text of `ram_console_buf`, and
whether the core is in a fault by then (tan-cli#1721)."""
from __future__ import annotations

import os
import time
from dataclasses import replace
from typing import Any

from tan.commands.flash_ram_sessions import RamSessions, Refusal, retry_note
from tan.core import ram_console_clear
from tan.core.console_verdict import console_result
from tan.core.flash_plan import commander_path
from tan.core.ram_fault import CODE_PROGRAM_CRASHED, crash_words, has_crashed, hint
from tan.core.ram_run import (
    CODE_FAILED, CONSOLE_SYMBOL, RamImage, RamRunError, decode_console, read_back, read_script,
)
from tan.core.ram_start import CORE_WORDS


def _uart_console_build(elf_path: str) -> bool:
    """The build's `.config`, beside the ELF, says `CONFIG_UART_CONSOLE=y`."""
    try:
        with open(os.path.join(os.path.dirname(elf_path), ".config"), encoding="utf-8",
                  errors="replace") as fh:
            return any(line.strip() == "CONFIG_UART_CONSOLE=y" for line in fh)
    except OSError:
        return False


def empty_console_warning(entry_id: str, report: dict[str, Any]) -> str | None:
    """The `flash.ram-console-empty` text when the RAM console was read and holds no text
    (tan-cli#1683), else `None`. A core that stopped or crashed already fails the run."""
    text, ram = (report.get("ramConsole") or {}).get("text"), report.get("ram") or {}
    if (text is None or text.strip() or ram.get("coreAfterStart") in CORE_WORDS
            or has_crashed(ram)):
        return None
    message = (
        f"{entry_id}: --ram-console read {CONSOLE_SYMBOL} but it holds no text, so this run "
        "says nothing about what the image printed."
    )
    if _uart_console_build(ram["elf"]):
        return message + (
            " The build has CONFIG_UART_CONSOLE=y, so the image prints to the UART: set "
            "`diagnostics.console: ram` in board.yaml and rebuild, or read the UART "
            "(`tan monitor`)."
        )
    return message + " The image may not have printed yet (raise --wait) or may have stopped early."


def with_clears(image: RamImage, staged: str, asked: bool) -> RamImage:
    """`image` with the files of zeros for its RAM console, in tan's own folder beside the staged image.
    Without `--ram-console` (`asked`) nothing is cleared: tan does not read the text then."""
    clears = []
    for n, (address, size) in enumerate(ram_console_clear.spans(image) if asked else ()):
        path = os.path.join(os.path.dirname(staged), f"zeros-{n}.bin")
        with open(path, "wb") as fh:
            fh.write(bytes(size))
        clears.append((commander_path(path), address, size))
    return replace(image, clears=tuple(clears))


def clear_note(image: RamImage) -> str:
    """What a run says about the text that it deletes: a program may keep its console on purpose."""
    size = sum(size for _, _, size in image.clears)
    return f", RAM console ({size} B) cleared before the start" if size else ""


def old_text_refusal(sessions: RamSessions, image: RamImage) -> Refusal | None:
    """The refusal when the RAM console has text that can be from another program."""
    if sessions.console_is_new or not (sessions.report["ramConsole"].get("text") or "").strip():
        return None
    if sessions.console_after_reset:
        return Refusal(
            "the image was loaded and started, but J-Link reset the board, or may have reset it, to read the "
            "RAM console. So its text can be from the program in the flash memory, and this run has no "
            "result. Run the command again. If it happens again, check whether the image sleeps or switches "
            "the debug connection off: J-Link then cannot connect without a reset.", CODE_FAILED)
    if not image.console_sized:
        return Refusal(
            f"the image was loaded and started, but the ELF file gives {CONSOLE_SYMBOL} the size 0, so tan "
            "did not clear the RAM console. So its text can be from an earlier program, and this run has no "
            f"result. Build the image with a {CONSOLE_SYMBOL} that has a size, then run the command again.",
            CODE_FAILED)
    log = sessions.runner.transcript_path
    return Refusal(
        "the image was loaded and started, but the output of J-Link does not prove that the RAM console "
        "was cleared before the start. So its text can be from an earlier program, and this run has no "
        "result. Run the command again. If it happens again, look at the answers to `loadbin` and `mem8` "
        f"in the J-Link transcript{f' {log}' if log else ''}.", CODE_FAILED)


def crash_refusal(sessions: RamSessions) -> Refusal | None:
    """The refusal when the console read shows that the program crashed."""
    ram, text = sessions.report["ram"], sessions.report["ramConsole"].get("text") or ""
    if not has_crashed(ram):
        return None
    return Refusal(crash_words(ram["coreAtConsoleRead"], text, sessions.console_is_new),
                   CODE_PROGRAM_CRASHED)


def _console_text(transcript: str, console: tuple[int, int]) -> str | None:
    """The console, or `None` when a part of it was not read."""
    try:
        return decode_console(read_back(transcript, *console))
    except RamRunError:
        return None


def read_console(
    sessions: RamSessions, console: tuple[int, int], wait_s: float
) -> tuple[Refusal | None, str]:
    """Wait, then read and decode `ram_console_buf`: `(why it failed or None, a note)`. The
    state of the core goes to `ram.coreAtConsoleRead`."""
    report, image = sessions.report, "the image is running"
    if wait_s > 0:
        time.sleep(wait_s)
        sessions.runner.limit_s += wait_s  # the wait is no J-Link time
    res = sessions.read_console(
        read_script(sessions.pre, *console), lambda out: _console_text(out, console) is not None)
    refusal = sessions.probe_refusal(res)
    if refusal is not None:
        return Refusal(f"{image} but tan did not read its RAM console. {refusal.text}",
                       probe=refusal.probe), ""
    core, was_reset = sessions.core_after_start(res, lambda out: _console_text(out, console) or "")
    if was_reset:  # the program in the flash memory ran after that
        sessions.console_is_new, sessions.console_after_reset = False, True
    if core is not None:
        report["ram"]["coreAtConsoleRead"] = core
    # A proven crash comes first (`crash_refusal`): J-Link failed only after it had read that.
    if not res.ok and not has_crashed(report["ram"]):
        return Refusal(f"{image} but the RAM console read failed: {res.message() or res.problem}"
                       f"{retry_note(report, 'consoleRead')}", CODE_FAILED), ""
    try:
        data = read_back(res.outputs[-1].text, console[0], console[1])
    except RamRunError as err:
        return Refusal(f"{image} but {err}", CODE_FAILED), ""
    text = decode_console(data)
    result, result_line = console_result(text) if sessions.console_is_new else (None, None)
    report["ramConsole"].update(
        {"bytesRead": len(data), "textBytes": len(text.encode()), "text": text,
         "result": result, "resultLine": result_line}
    )
    return None, (f"; read {len(data)} B of {CONSOLE_SYMBOL} ({len(text)} chars)"
                  f"{hint(core, text)}")
