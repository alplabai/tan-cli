# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when an MRAM write did not succeed (tan-cli#1712). Pure.

Advise a power cycle only when tan has just compared the data with the chip, and always end with a
step that is still open to the user. One sentence for what is wrong, one for what to do; no
`tan probe identify --attach`, which is a new access too. The details (DHCSR, J-Link's
last lines, the reset at the end) are in the JSON output and in `docs/setools.md`."""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

NO_JLINK_RUNS = "no JLinkExe or JLink.exe runs on the PC with the probe"
#: The final `r` of a good write: every recorded session on the E1M-AEN803 prints
#: `****** Error: Failed to halt CPU.` there and exits with 0.
RESET_NOT_SEEN = (
    "J-Link sent the pin reset but could not reach the core afterwards; this is usual on this "
    "module"
)

#: tan-cli#1730.
OTHER_RUNS = "the new program is in the flash, but the previous program is still running"

#: J-Link's `exit` lets the core run on, in the middle of the previous program.
NO_RESET = (
    "--no-reset: no reset command was sent, but the core is not stopped: the new program may already "
    "run, or a mix of the old and the new one")
#: Only after a good compare with the chip. A reset (`tan reset` too) can start the previous
#: program again (tan-cli#1730).
POWER_CYCLE = "switch the board's power off and on to start the new program"

#: Measured on an E1M-AEN803: J-Link was killed at 10 % of a write. On the next access, about 3 s
#: later, the probe restarted by itself and very likely reset the chip; the core did not answer
#: any more. So "do not reset the board" is nothing the user can keep.
NEW_ACCESS = "Any new access can make the probe restart and reset the board."

#: Both start or leave the core without a reset command of tan's own.
NO_RESET_UNUSED = (
    "--no-reset cannot be used with --raw or --ram: tan sends no reset command there anyway")

#: Follows `flash_plan.COMPARED` in the message of a good write without a read-back.
CHECK_THE_CHIP = (
    "; to compare with the chip itself, add `--readback` to the next flash (it writes again)")

#: Why no further entry starts: J-Link may still run after an entry, or after the check that
#: follows a good write, or the board may hold an incomplete program, or the core did not halt.
STOP_JLINK, STOP_CHECK, STOP_INCOMPLETE, STOP_NO_HALT = "j-link", "check", "incomplete", "no-halt"
#: J-Link wrote without the check of the old data.
STOP_UNCHECKED = "unchecked"
#: The board has lost data that tan saved, and nobody said what to do with it.
STOP_QUESTION = "question"
#: The user pressed Ctrl-C during the write of an entry, and tan went on to check that entry.
STOP_CTRL_C = "ctrl-c"


@dataclass(frozen=True)
class Wording:
    """What differs between Flow D and `--raw`: the next step when the data is complete, and how
    to say that this entry wrote nothing. An earlier entry of the run may have written, and the
    prefix of every message names the entry."""

    start: str
    nothing: str
    wrote_nothing: str


FLOW_D = Wording(
    f"{POWER_CYCLE}; no second flash is needed",
    "Nothing was written for this entry", "tan wrote nothing for this entry")
HALTED_FOR_RAW = "the core was halted for the write"
#: Only after a read-back.
START_RAW = "power-cycle the board to start it with the new contents"
RAW = Wording(
    f"{START_RAW}; no second write is needed",
    "No --raw region was written", "tan wrote no --raw region")

#: `--probe-usb-path` reads sysfs, so it works on Linux only.
_CHOOSE_PROBE = "choose the probe with --probe-serial, or on Linux with --probe-usb-path"

#: Why the wrong-board check read no ID. The key is `jlink_output.no_id_from`.
ID_UNREAD: dict[str | None, str] = {
    "target": (
        "the board did not answer, so tan could not read the ID of the chip. Check that the board "
        "has power and that the debug cable is connected."),
    "probe": (
        "J-Link could not connect to the probe, so tan could not read the ID of the chip. Wait a "
        "few seconds and run the same command again; if that does not help, check the USB cable "
        f"of the probe and {_CHOOSE_PROBE}."),
    None: (
        "J-Link reported no chip ID. Check that the board has power and that the debug cable is "
        "connected."),
}


def wrong_chip(expected: str, actual: str) -> str:
    """The wrong-board check read another ID than `flash_args.expect_dpidr`."""
    return (
        f"the connected chip reports the ID {actual}, but this build is for {expected}. Check that "
        "the project is for this board; if several boards are connected, "
        f"{_CHOOSE_PROBE}.")


def _contact(what: str | None) -> str:
    return f"contact Alp Lab support with {what or 'the output of this run'}"


_ASKS = "asks whether to put the old data back"
_THEN_ASKS = f": tan then {_ASKS}"


def _again(what: str | None, wait: bool = False, then: str = "") -> str:
    """The next step when the board may hold an incomplete program. `what`: the folder with the data
    from before this flash, or a transcript. `wait`: J-Link may still run. `then`: what follows
    in that run."""
    until = f" until {NO_JLINK_RUNS}. Then" if wait else " and"
    return (
        f"{NEW_ACCESS} Keep the board switched on{until} run the same command again{then}. "
        f"{_fails_too(what)}")


#: Between two folders with old data: this flash has put data of an earlier one back.
AND = " and "


def _that(folder: str | None) -> str:
    return "these folders" if AND in (folder or "") else "that folder"


def _fails_too(what: str | None) -> str:
    """No promise that a second flash repairs the board: after a cut-off write the core can stay
    off, and then J-Link does not reach it any more."""
    return (
        "If that fails too, tan cannot repair the board: do not switch it off, and "
        f"{_contact(what)}.")


#: The start of a refusal while there is an `open` record without `writeGood`: a reset, a power
#: cycle or an unplugged cable can do harm then.
_MAY_BE_INCOMPLETE = "An earlier flash of this board may be incomplete; keep it switched on."


def data_folder(folder: str) -> str:
    """After a failure whose message does not name the folder."""
    return f" The data from before this flash is in {folder}."


def no_reset_note(good: bool, compared: bool = False) -> str:
    """`jlink.resetNote` of a `--no-reset` run. `good`: J-Link reported a good write. `compared`:
    the new program was compared with the chip."""
    if not good:
        return ("--no-reset: no reset command was sent. J-Link's exit may still resume the core; "
                "the board is not held in reset.")
    return f"{NO_RESET}; {POWER_CYCLE}." if compared else f"{NO_RESET}."


def id_unread_after_open(words: Wording, answered: bool, folder: str) -> str:
    """Instead of `ID_UNREAD` when an earlier flash is open. `answered`: the board answered, but
    without an ID. `folder`: the data from before that flash."""
    what = "J-Link reported no chip ID" if answered else "The board did not answer"
    return (
        f"{_MAY_BE_INCOMPLETE} {what}, so {words.wrote_nothing}. Check that the debug cable is "
        f"connected, and run the same command again. {_fails_too(folder)}")


def probe_unread_after_open(words: Wording) -> str:
    return f"{_MAY_BE_INCOMPLETE} {words.nothing}: {ID_UNREAD['probe']}"


def halt_refused(
    words: Wording, transcript: str | None, what: str = "The core did not halt",
    earlier: str | None = None, tries: int = 1,
) -> str:
    """`earlier`: the folder with the data from before an earlier flash that is open. `tries`: how
    often tan ran the check; it does not advise what has just failed so often."""
    if tries > 1:
        what += f" in {tries} tries"
    if earlier and tries > 1:
        return (
            f"{_MAY_BE_INCOMPLETE} {what}, so {words.wrote_nothing}. tan cannot repair the board: do "
            f"not switch it off, and {_contact(earlier)}.")
    if earlier:
        return (
            f"{_MAY_BE_INCOMPLETE} {what}, so {words.wrote_nothing}. Run the same command again. "
            f"{_fails_too(earlier)}")
    return (
        f"{what}, so {words.wrote_nothing}. If every earlier flash ended without an error, "
        "run `tan reset` and then the same command again at once. If not, or if that does not "
        f"help, keep the board switched on and {_contact(transcript)}.")


def check_crashed(words: Wording, check: str, status: str, halts: bool = False) -> str:
    """A check before the write; tan has run it two times. `halts`: the check halts the core."""
    holds = " The core may still be halted, so that no program runs." if halts else ""
    return (
        f"J-Link crashed two times in the {check} (exit status {status}), so "
        f"{words.wrote_nothing}.{holds} Run the same command again.")


def session_retried(sessions: Sequence[tuple[str, str]]) -> str:
    """`sessions`: `(session, exit status)` of each J-Link that crashed."""
    which = ", ".join(f"{name} (exit status {status})" for name, status in sessions)
    return (
        f"J-Link crashed in the {which}, and tan ran that session once more. These sessions write "
        "nothing. If it happens often, use another J-Link version.")


def halt_retried(sessions: Sequence[str]) -> str:
    """`sessions`: the name of the session, once for each time that tan ran it again."""
    return " ".join(
        f"The core could not be halted for the {name}, and tan ran that session "
        f"{'once' if count == 1 else f'{count} times'} more. It writes nothing."
        for name, count in Counter(sessions).items())


def check_unfinished(
    words: Wording, check: str, transcript: str | None, halts: bool = False,
) -> str:
    """A check before the write whose J-Link may still run. `halts`: the check halts the core."""
    holds = " and may hold the core" if halts else ""
    return (
        f"The {check} did not finish, so {words.wrote_nothing}. J-Link may still be "
        f"running{holds}. {_again(transcript, wait=True)}")


def jlink_not_started(words: Wording, tail: str) -> str:
    return (
        f"J-Link did not start ({tail}), so {words.wrote_nothing}. Correct that and run "
        "the same command again.")


def nothing_written(words: Wording, transcript: str | None) -> str:
    """The write session failed for another reason than the halt, before any `loadbin`."""
    return (
        f"The write failed before J-Link sent any data, so {words.wrote_nothing}. Run the "
        "same command again. If it fails again, contact Alp Lab support with "
        f"{transcript or 'the output of this run'}.")


def still_writing(what: str | None) -> str:
    return (
        "J-Link may still be writing, so the board may hold an incomplete program. "
        f"{_again(what, wait=True)}")


def ctrl_c_ignored(waits: bool) -> str:
    """`waits`: tan sees a Ctrl-C while J-Link still writes. On Windows only after J-Link ended."""
    if not waits:
        return (
            "You pressed Ctrl-C while J-Link wrote the flash. tan now checks what the board holds; "
            "press Ctrl-C again to stop without this check.")
    return (
        "tan does not stop yet, because J-Link is writing the flash and the board could be left "
        "with an incomplete program. Press Ctrl-C again to stop all the same.")


def write_interrupted(folder: str | None) -> str:
    old = f" The data from before this flash is in {folder}." if folder else ""
    return (
        "tan was stopped, but J-Link may still be writing, so the board may hold an incomplete "
        f"program.{old} {_again(folder and _that(folder), wait=True)}")


#: Instead of the advice of a power cycle, when another entry of the run failed.
_OTHERS_FIRST = "First do what the other messages of this run say."
#: The next run may flash only the entry that failed, so this one must name the later step.
_THEN_POWER_CYCLE = (
    f"{_OTHERS_FIRST} When a later flash has ended without an error, switch the board's power off "
    "and on.")


def next_step(words: Wording, alone: bool = True) -> str:
    """`alone`: no other entry of the run failed (`flow_d_power_advice`)."""
    return f"Next step: {words.start}." if alone else _THEN_POWER_CYCLE


def data_is_there(words: Wording) -> str:
    return (
        "The write failed, but tan read the board and it holds all the new data. "
        f"{next_step(words)}")


def data_differs(differ: Sequence[str], what: str | None) -> str:
    return (
        f"The write failed and tan read other data at {', '.join(differ)}, so the board may hold "
        f"an incomplete program. {_again(what)}")


def data_unknown(may_run: bool, what: str | None) -> str:
    runs = " J-Link may still be running." if may_run else ""
    return (
        "The write failed and tan could not read the board, so it may hold an incomplete program."
        f"{runs} {_again(what, may_run)}")


#: Never "the write was good": only a compare with the chip shows that.
NOT_CHECKED = "J-Link reported a good write; tan could not check the chip"


def _unfinished(check: str) -> str:
    """A check after a good write whose J-Link may still run."""
    return (
        f"{NOT_CHECKED}, because the {check} did not finish. J-Link may still be running: do "
        f"not start another flash until {NO_JLINK_RUNS}.")


def readback_unfinished() -> str:
    return _unfinished("read-back")


def boot_check_unfinished() -> str:
    return _unfinished("boot check")


def previous_program_runs(compared: bool, alone: bool = True) -> str:
    """`compared`: the new program was compared with the chip. `alone`: no other entry of the run
    failed. Without both, a power cycle can do harm."""
    if not compared:
        return ("The previous program is still running, and tan did not compare the new one with "
                f"the chip. {_OTHERS_FIRST if alone else _THEN_POWER_CYCLE}")
    step = (
        "Switch the board's power off and on to start the new one." if alone else
        _THEN_POWER_CYCLE)
    return f"{OTHER_RUNS[0].upper()}{OTHER_RUNS[1:]}. {step}"


def write_differs(differ: Sequence[str], folder: str | None) -> str:
    """`--readback` read other data although J-Link reported a good write."""
    return (
        f"J-Link reported a good write, but the read-back read other data at {', '.join(differ)}, "
        f"so the board may hold an incomplete program. {_again(folder)}")


def new_session_differs(differ: Sequence[str], no_reset: bool, folder: str | None) -> str:
    """J-Link reported a good write. If the chip does not hold the data all the same, a reset
    would start an incomplete program."""
    cause = (
        " The previous program may have run and changed the memory, because J-Link's exit can "
        "resume the core." if no_reset else "")
    return (
        "J-Link reported a good write, but a new J-Link session read other data at "
        f"{', '.join(differ)}, so the board may hold an incomplete program.{cause} "
        f"{_again(folder)}")


def difference_unconfirmed(
    where: Sequence[str], folder: str | None, may_run: bool, left_halted: bool,
) -> str:
    """A read found other data (`where`); there is no good read with a halted core. `left_halted`:
    that second read ended before it let the core run on."""
    halted = " The core may still be halted, so that no program runs." if left_halted else ""
    runs = " J-Link may still be running." if may_run else ""
    return (
        f"J-Link reported a good write, but tan read other data at {', '.join(where)} and could not "
        "halt the core to read again, so the board may hold an incomplete program."
        f"{halted}{runs} {_again(folder, may_run)}")


def crashed_unconfirmed(read_all: bool, may_run: bool, left_halted: bool) -> str:
    """No read found other data, but the core was in lockup, and there is no good read with a halted
    core. `read_all`: a read without a proven halt was complete, and equal to the new data."""
    crashed = "The core is in lockup, so the program that runs has crashed."
    halted = " The core may still be halted, so that no program runs." if left_halted else ""
    runs = " J-Link may still be running." if may_run else ""
    if read_all:
        return f"{crashed} {NOT_CHECKED}. This is no reason to flash again.{halted}{runs}"
    until = f" until {NO_JLINK_RUNS}. Then" if may_run else " and"
    return (
        f"{crashed} J-Link reported a good write, but tan could not read the board completely, so a "
        f"bad write can be the cause.{halted}{runs} Keep the board switched on{until} run the same "
        "command again. If the program still crashes then, check the program.")


def halt_impossible(
    where: Sequence[str], folder: str | None, tries: int, locked_up: bool, left_halted: bool,
) -> str:
    """A read found other data (`where`), and J-Link could not halt the core in `tries` sessions.
    So nothing says that the write is bad."""
    crashed = (
        " The core was in lockup, so the program that runs has crashed." if locked_up else "")
    halted = " The core may still be halted, so that no program runs." if left_halted else ""
    return (
        f"{NOT_CHECKED}: a read found other data at {', '.join(where)}, but such a read can be wrong "
        f"while the core runs, and the core could not be halted for a second read ({tries} tries)."
        f"{crashed}{halted} Keep the board switched on and run the same command again. If that fails "
        f"again, {_contact(folder)}.")


def program_crashed() -> str:
    """The compare found the new program, but the core was in lockup."""
    return (
        "The new program is complete in the flash, but the core is in lockup, so the program that "
        "runs has crashed. This is no reason to flash the same program again.")


def new_session_unreadable(read_before: bool, crashed: bool) -> str:
    """`read_before`: `--readback` read the data in the write session. `crashed`: two times."""
    if crashed:
        return (
            "J-Link reported a good write, but tan could not compare the board with the new data, "
            "because J-Link crashed two times. Keep the board switched on and run the same command "
            "again. If J-Link crashes again, use another J-Link version.")
    known = (
        " The read-back in the write session was good, but J-Link may have read its own copy "
        "there." if read_before else "")
    return (
        f"{NOT_CHECKED}, because a new J-Link session could not read it.{known} A program that "
        "sleeps can cause this. This alone is no reason to flash again.")


# ── the data beside the new program ─────────────────────────────────────────


def _nothing(what: str) -> str:
    return f"{what}, so {FLOW_D.wrote_nothing}."


def store_unusable(why: str) -> str:
    return _nothing(
        f"tan cannot keep a copy of the data beside the new program ({why})") + (
        " Correct that and run the same command again. A network drive that does not support file "
        "locks can cause it.")


#: How another run can have the probe of this one.
SAME_PROBE, SAME_SERIAL, UNNAMED_PROBE = (
    "with the same J-Link probe",
    "with a J-Link probe that has the same serial number",
    "without a name for its J-Link probe, which can be this one")


def probe_busy(how: str = SAME_PROBE) -> str:
    return _nothing(f"Another tan is flashing {how}") + (
        " Wait until it has ended and run the same command again.")


def backup_damaged(folder: str, why: str) -> str:
    return _nothing(f"The flash backup in {folder} is damaged ({why})") + (
        " It may be the only copy of data from an interrupted flash. Keep the board switched on "
        "and contact Alp Lab support with that folder. If no flash was interrupted, move the "
        "folder to another place and run the same command again.")


def jlink_still_running(folder: str) -> str:
    return _nothing(
        "An earlier flash did not end properly, and a J-Link still runs on this PC") + (
        f" It may still be writing. {_again(folder, wait=True)}")


# The question about the saved data of an earlier flash: one sentence says what is wrong, one says
# what to do. Without an answer, the refusal has the same two parts.


def jlink_unknown(folder: str, created: str, listed: bool) -> str:
    """`listed`: tan could list the programs of this PC, and no J-Link is there."""
    why = (
        "its J-Link may still run on the other PC of the J-Link wrapper" if listed else
        "tan cannot list the programs of this PC, so its J-Link may still run")
    return (
        f"The flash of {_time(created)}, whose old data is in {folder}, did not end properly, and "
        f"{why}")


def data_missing(count: int, first: str, folders: Sequence[tuple[str, str]],
                 others: Sequence[tuple[str, str]]) -> str:
    """`folders` and `others`: `(folder, time)`."""
    more = "" if not others else (
        f"; other saved data for the same place is in {_folders(others)}, and tan takes the newest "
        "that no failed write had changed")
    return (
        f"The board has lost {count} bytes beside the new program, the first at {first}, which "
        f"tan saved in {_folders(folders)}{more}, but tan cannot know whether this is the same "
        "board")


_ANSWERS = (
    "{restore} to put lost data back, {keep} to keep what is on the board, or {other} if the saved "
    "data is of another board")


def question(what: str, jlink: bool) -> str:
    when = f"When {NO_JLINK_RUNS}, type" if jlink else "Type"
    answers = _ANSWERS.format(restore="restore", keep="keep", other="other-board")
    return f"{what}.\nKeep the board switched on. {when} {answers}; anything else stops."


def no_answer(what: str, jlink: bool) -> str:
    when = f"{NEW_ACCESS} Keep the board switched on" + (
        f". When {NO_JLINK_RUNS}, run" if jlink else " and run")
    answers = _ANSWERS.format(
        restore="`--old-data restore`", keep="`--old-data keep`", other="`--old-data other-board`")
    return f"{_nothing(what)} {when} the same command again with {answers}."


def put_back(count: int, folders: Sequence[tuple[str, str]], checked: bool) -> str:
    seen = "and a new J-Link session read them there" if checked else (
        "but tan could not check them in a new J-Link session")
    return f"tan put {count} bytes of old data back from {_folders(folders)}, {seen}."


def preview_old_data(count: int, folders: Sequence[tuple[str, str]], answer: str | None) -> str:
    """For `--dry-run`, which does not read the board."""
    if answer in ("keep", "other-board"):
        return (
            f"; {count} bytes for these sectors are saved in {_folders(folders)}, and with "
            f"--old-data {answer} tan would not put them back")
    asked = "" if answer else " after a question"
    return (
        f"; what the board has lost there, tan would put back{asked}, up to {count} bytes from "
        f"{_folders(folders)}")


def sector_unread(addresses: Sequence[str]) -> str:
    return _nothing(
        "tan could not read the data beside the new program at " + ", ".join(addresses)) + (
        " Run the same command again. If it fails again, contact Alp Lab support with the output "
        "of this run.")


def old_data_changed(transcript: str | None, tried_again: bool) -> str:
    """The check before the write failed two times, or one time and then the user pressed Ctrl-C."""
    if not tried_again:
        return _nothing(
            "The data beside the new program did not stay the same between tan's read and the "
            "write") + (
            " tan did not try again, because you pressed Ctrl-C. Run the same command again.")
    return _nothing(
        "The data beside the new program did not stay the same between tan's read and the write, "
        "two times") + (
        " A program on the module is probably writing there: the one that is on the board now, "
        "which runs between the J-Link sessions, or Linux on the Cortex-A32 cores. Stop Linux, or "
        "stop the program on the board by starting a small program in RAM with `tan flash --ram`, "
        "and then run the same command again at once. If it fails again, contact Alp Lab support "
        f"with {transcript or 'the output of this run'}.")


def old_data_unchecked(error: str, transcript: str | None) -> str:
    """The check of the old data failed, but not because the data differs."""
    said = f"J-Link: {error}" if error else "J-Link gave no answer"
    return _nothing(f"J-Link could not check the data beside the new program ({said})") + (
        " Run the same command again. If it fails again, contact Alp Lab support with "
        f"{transcript or 'the output of this run'}.")


def old_data_erased(count: int, first: str, folder: str) -> str:
    """tan read the old data two times, and J-Link said between them that it wrote nothing."""
    return (
        f"{count} bytes of the data beside the new program became 0xFF after tan had read them, "
        f"the first at {first}. J-Link may have started a write that its output does not show, so "
        "tan stopped, and the board may hold an incomplete program. The data from before is in "
        f"{folder}. {_again(_that(folder), then=_THEN_ASKS)}")


def cannot_prepare(why: str) -> str:
    return _nothing(f"tan could not prepare the write ({why})") + (
        " Correct that and run the same command again.")


def neighbours_erased(
    count: int, first: str, folder: str | None, differ: Sequence[str], good_write: bool,
) -> str:
    """`differ`: where the new program itself is not on the board; that comes first. `good_write`:
    J-Link reported a good write."""
    old = f"The old data is in {folder or 'no backup'}"
    beside = f"{count} bytes beside the new program are 0xFF, the first at {first}"
    next_step = f"{old}. {_again(_that(folder), then=_THEN_ASKS)}"
    if good_write and not differ:
        return (
            f"After the write, {beside}. J-Link may have erased them, or a program on the chip "
            f"formats its own storage there. {next_step} If your program formats that storage "
            "itself, answer `keep` when tan asks.")
    if not differ:
        return (
            f"The write failed. tan read the new program completely, but {beside}; J-Link may have "
            f"erased them. {next_step}")
    head = "J-Link reported a good write, but" if good_write else "The write failed and"
    return (
        f"{head} tan read other data at {', '.join(differ)}, so the program on the board is "
        f"incomplete. Also, {beside}. {next_step}")


def neighbours_changed(count: int, first: str, folder: str | None) -> str:
    return (
        f"After the write, {count} bytes beside the new program have other values than before, "
        f"the first at {first}. The new program is complete. A program that runs on the chip can "
        "change its own data; if nothing should have written there, check that data. The data from "
        f"before is in {folder or 'no backup'}; tan deletes that folder after some more flashes.")


def neighbours_changed_failed(count: int, first: str, folder: str | None) -> str:
    return (
        f"After the failed write, {count} bytes beside the new program have other values than "
        f"before, the first at {first}. The data from before is in {folder or 'no backup'}; tan "
        f"does not delete {_that(folder)}. A program that runs on the chip can change its own data. "
        f"If the values are still different when you flash again, tan {_ASKS}.")


def backup_open(folders: Sequence[tuple[str, str]]) -> str:
    """`folders`: `(folder, time)` of the records that have data, the newest first."""
    many, which, them = ("An earlier flash", "it", "that folder") if len(folders) == 1 else (
        f"{len(folders)} earlier flashes", "each of them, the newest first,", "these folders")
    return (
        f"{many} did not end properly or could not be checked, so data beside the programs on that "
        "board may already be erased. tan cannot know whether it is the board that is connected "
        f"now. The data from before {which} is in {_folders(folders)}. To put it back, flash the "
        "program again that you flashed then: tan asks when data is missing there. If you miss "
        f"nothing, move {them} to another place: then this warning ends.")


def _folders(folders: Sequence[tuple[str, str]]) -> str:
    return ", ".join(f"{folder} ({_time(created)})" for folder, created in folders)


def _time(created: str) -> str:
    """`20261223T101112.000001Z` as `2026-12-23 10:11:12 UTC`."""
    d, _, t = created.partition("T")
    return f"{d[:4]}-{d[4:6]}-{d[6:8]} {t[:2]}:{t[2:4]}:{t[4:6]} UTC"


def outside_mram(images: Sequence[str], first: str, end: str) -> str:
    """`images`: `name at first-end`."""
    return (
        f"the MRAM of this module is {first}-{end}, but the write would go outside it: "
        f"{'; '.join(images)}. Nothing was written. Check flash_args.slot0_load_address and "
        "atoc_address, and that the SKU in board.yaml is the one of your module.")


def mram_window_unknown() -> str:
    return (
        "tan does not know where the MRAM of this module starts and ends, because the SDK "
        "metadata does not say it. So tan did not check that the write stays inside the MRAM. "
        "Check the addresses in flash_args yourself, or use an SDK that knows this module.")


def ignores_failed_halt(version: str) -> str:
    return (
        f"J-Link {version} goes on with the write when the core does not halt. tan checks the halt "
        "right before the write, but if the halt fails only in the write itself, this version "
        "writes while the old program runs. Use J-Link V10.16, which stops there.")


def sector_size_unmeasured() -> str:
    return (
        "tan keeps the data beside the new program by writing whole 16 KiB sectors. This sector "
        "size was measured only on the Alif Ensemble E8. On any other chip, J-Link may erase more, "
        "and then data beside the new program is lost. Make a copy of data you need from these "
        "sectors before you flash.")


def files_kept(folders: Sequence[str]) -> str:
    return (
        f"J-Link may still be running, so tan kept its temporary files in {', '.join(folders)}. "
        f"You can delete that when {NO_JLINK_RUNS}.")


def scratch_left(folder: str) -> str:
    """The copy of the SETOOLS install could not be removed."""
    return (
        f"tan could not delete its temporary folder {folder}. A copy of your signing keys can be "
        "in it: delete the folder by hand.")


def unchecked_write(overwrote: bool) -> str:
    if overwrote:
        return (
            " The data beside it had changed after tan had read it, and the write put the older "
            "copy back, so changes from that moment are lost. Contact Alp Lab support with the "
            "output of this run before you flash with this J-Link version again.")
    return (
        " J-Link did not confirm the data beside it before the write. Do not flash with this "
        "J-Link version again, and contact Alp Lab support with the output of this run.")


def keeps_old_data(ranges: Sequence[str]) -> str:
    """For a preview."""
    return (
        f"; tan writes the whole 16 KiB sectors {', '.join(ranges)} and keeps the other data in "
        "them")


#: In every message of `not_started`, and in no other one.
NOT_STARTED = ": not started, nothing was written for it, because "


def not_started(entry_id: str, after: str, why: str) -> str:
    """An entry after one that stopped the run."""
    head = f"{entry_id}{NOT_STARTED}"
    if why == STOP_CHECK:
        return (
            f"{head}J-Link may still be running after the check of {after}. J-Link reported a "
            f"good write for {after}. When {NO_JLINK_RUNS}, flash only the entries that were not "
            "started.")
    if why == STOP_CTRL_C:
        return (
            f"{head}you pressed Ctrl-C during the write of {after}. To write it, flash only the "
            "entries that were not started.")
    what = {
        STOP_QUESTION: "tan needs an answer about the saved data for",
        STOP_INCOMPLETE: "the board may hold an incomplete program after",
        STOP_NO_HALT: "the core was not proven to halt for",
        STOP_UNCHECKED: "J-Link did not check the old data before the write of",
    }.get(why, "J-Link may still be running after")
    return f"{head}{what} {after}. First do what the message for {after} says."
