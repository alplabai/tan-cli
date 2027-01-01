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
from enum import Enum

from tan.core.jlink_session import CHOOSE_PROBE as _CHOOSE_PROBE, RIGHT_BOARD
from tan.core.jlink_words import Rerun, Words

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
#: Nobody said what to do with lost data that tan saved, or yes to the end of a program; or the yes
#: was about a boot list that changed after it.
STOP_QUESTION, STOP_PROGRAMS, STOP_LIST = "question", "programs", "list"
#: The user pressed Ctrl-C during the write of an entry, and tan went on to check that entry.
STOP_CTRL_C = "ctrl-c"
#: The same for SIGTERM and SIGHUP, but tan starts no check either. `_GOOD`: a write without J-Link was good.
STOP_SIGNAL, STOP_SIGNAL_GOOD = "signal", "signal-after-good"
#: tan could not read the board after a write that J-Link calls good.
STOP_UNREAD = "unread"
#: Another chip, or none, answered after the chip ID check.
STOP_CHIP = "chip"
TOLD_TO_END = "tan was told to end"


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
        f"the connected chip reports the ID {actual}, but this build is for {expected}. {RIGHT_BOARD}")


def chip_changed(known: str, seen: str | None, id_check: bool = True, now: str = "halt check") -> str:
    """A session before the write does not see the chip that the wrong-board check read, or, when that
    check did not run (`id_check`), the first chip of the run."""
    before = "the chip ID check" if id_check else "the first check of this run"
    return (
        f"{before} read {known}, but the {now} after it read {seen or 'no chip ID'}. The board or its "
        "connection changed in between. Check that the right board is connected and that its cable sits "
        f"firmly, and run the same command again; if several boards are connected, {_CHOOSE_PROBE}.")


def _contact(what: str | None) -> str:
    return f"contact Alp Lab support with {what or 'the output of this run'}"


_ASKS = "asks whether to put the old data back"
_THEN_ASKS = f": tan then {_ASKS}"


def again(what: str | None, wait: bool = False, then: str = "") -> str:
    """The next step when the board may hold an incomplete program. `what`: the folder with the data
    from before this flash, or a transcript. `wait`: J-Link may still run. `then`: what follows
    in that run."""
    until = f" until {NO_JLINK_RUNS}. Then" if wait else " and"
    return (
        f"{NEW_ACCESS} Keep the board switched on{until} run the same command again{then}. "
        f"{_fails_too(what)}")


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


def times(count: int) -> str:
    """How often tan has tried a session: nothing for one time."""
    return {0: "", 1: "", 2: " two times", 3: " three times"}.get(count, f" {count} times")


def check_crashed(
    words: Wording, check: str, status: str, count: int, halts: bool = False,
) -> str:
    """A check before the write; J-Link crashed `count` times. `halts`: the check halts the core."""
    holds = " The core may still be halted, so that no program runs." if halts else ""
    return (
        f"J-Link crashed{times(count)} in the {check} (exit status {status}), so "
        f"{words.wrote_nothing}.{holds} Run the same command again.")


def session_retried(sessions: Sequence[tuple[str, str]]) -> str:
    """`sessions`: `(session, exit status)` of each J-Link that crashed."""
    which = ", ".join(
        f"{name}{times(n)} (exit status {status})" for (name, status), n in Counter(sessions).items())
    more = "once more" if len(sessions) == 1 else "again each time"
    return (
        f"J-Link crashed in the {which}, and tan ran that session {more}. These sessions write "
        "nothing. If it happens often, use another J-Link version.")


def halt_retried(count: int) -> str:
    return (
        f"The core did not halt at first; tan tried the check {count} more "
        f"{'time' if count == 1 else 'times'}. Nothing was written by that.")


def check_unfinished(
    words: Wording, check: str, transcript: str | None, halts: bool = False,
) -> str:
    """A check before the write whose J-Link may still run. `halts`: the check halts the core."""
    holds = " and may hold the core" if halts else ""
    return (
        f"The {check} did not finish, so {words.wrote_nothing}. J-Link may still be "
        f"running{holds}. {again(transcript, wait=True)}")


def nothing_written(words: Wording, transcript: str | None) -> str:
    """The write session failed for another reason than the halt, before any `loadbin`."""
    return (
        f"The write failed before J-Link sent any data, so {words.wrote_nothing}. Run the "
        "same command again. If it fails again, contact Alp Lab support with "
        f"{transcript or 'the output of this run'}.")


def still_writing(what: str | None) -> str:
    return (
        "J-Link may still be writing, so the board may hold an incomplete program. "
        f"{again(what, wait=True)}")


def look_failed(error: str) -> str:
    return f"tan could not check whether J-Link has ended ({error})"


def write_failed_unread(what: str | None) -> str:
    return (
        "The write failed, and tan was told to end before it could read the board, so the board may "
        f"hold an incomplete program. {again(what)}")


class State(Enum):
    """What the write of this run has done to the board, as far as tan knows."""

    NOTHING = "nothing"
    #: From just before the start until the end of J-Link is proven.
    MAY_WRITE = "may-write"
    #: J-Link has ended, and nothing shows that the write is good.
    NOT_GOOD = "not-good"
    #: J-Link reported a good write, but the first read of the board found other data or the core in
    #: lockup, and no read with a halted core has given an answer yet.
    UNCLEAR = "unclear"
    #: J-Link reported a good write.
    WRITTEN = "written"


@dataclass(frozen=True)
class Write:
    """`folder`: the data from before the write. `pid`, `log`: J-Link and its output."""

    state: State
    folder: str | None = None
    pid: int | None = None
    log: str | None = None
    #: a J-Link that reads the board after this write may still run
    read_runs: bool = False


def _danger(write: Write) -> str:
    """What may be wrong with the board, and what the user must do; empty when nothing is known to
    be. Every text about a signal gets it from here."""
    if write.state in (State.NOTHING, State.WRITTEN):
        return ""
    old = f" The data from before this flash is in {write.folder}." if write.folder else ""
    runs, what = write.state is State.MAY_WRITE, write.folder and "that folder"
    if not runs:
        reads = " J-Link may still be reading the board." if write.read_runs else ""
        why = ("the write is not known to be good" if write.state is State.NOT_GOOD else
               "a read after the write found other data or a crashed program, and no second read has "
               "checked that")
        return (
            f"{why}, so the board may hold an incomplete program."
            f"{reads}{old} {again(what, wait=write.read_runs)}")
    jlink = (
        f" tan started J-Link as PID {write.pid}; its output is in {write.log}." if write.pid else
        f" The output of J-Link is in {write.log}." if write.log else "")
    return (
        "J-Link may still be writing, so the board may hold an incomplete program."
        f"{old}{jlink} {again(what, wait=True)}")


def told_to_end(name: str, write: Write) -> str:
    """tan got the signal `name` while it waited for a J-Link that it must not stop, and ended the run
    itself."""
    if write.state is State.MAY_WRITE or write.read_runs:
        return (
            f"tan was told to end ({name}), and it cannot tell whether J-Link has ended: "
            f"{_danger(write)}")
    if write.state is State.NOTHING:
        return f"tan was told to end ({name}). Nothing was written, and no other entry was started."
    danger = f" But {said}" if (said := _danger(write)) else ""
    return (
        f"tan was told to end ({name}). It waited until J-Link had ended, and started no check and "
        f"no other entry after that.{danger}")


def stopped(write: Write) -> str:
    """A signal ended tan at once."""
    if danger := _danger(write):
        return f"tan was stopped, but {danger}"
    if write.state is State.WRITTEN:
        return (
            "tan was stopped after the write, but before all checks were done, so it cannot say "
            "whether the board is good. Run the same command again.")
    return (
        "tan was stopped before the write, so it wrote nothing to the board. The program on the "
        "board may stand still now: wait a few seconds, then run the same command again.")


WAITS_FOR_PROBE = (
    "An earlier J-Link was stopped or crashed, which can make the probe restart. tan waits a few "
    "seconds until the probe is stable.")
WAITS_AFTER_UNSEEN = (
    "tan did not see how an earlier J-Link ended, and the probe can restart after one that was stopped "
    "or crashed. tan waits a few seconds until the probe is stable.")


def some_jlink_runs(minutes: int) -> str:
    """An earlier tan was killed, and a J-Link runs that can be the one of it, or any other."""
    return _nothing(
        "A J-Link runs on this PC, and tan cannot tell whether an earlier tan started it") + (
        " Do not end it, because it may be writing to a board: run the same command again when it "
        f"has ended, or in {minutes} minutes.")


def no_notes(folder: str, why: str) -> str:
    return (
        f"tan cannot write to {folder} ({why}). So the next `tan flash` will not know when a J-Link "
        "was stopped: wait 10 seconds before you flash after a Ctrl-C or a crash of J-Link.")


def probe_not_stable() -> str:
    return Words(_nothing("After an earlier J-Link session, the J-Link probe did not come back to USB or did "
                          "not stay there"),
        " Check the USB cable of the probe, wait a few seconds", Rerun(", and run the same command again"), ".")


def probe_in_use(session: str, after_write: bool) -> str:
    """`after_write`: this run has written before. Whether to flash again, another message says then."""
    closing = " The J-Link of this flash may still be closing." if after_write else ""
    return (
        f"another program seems to use the J-Link probe, so the {session} could not open it.{closing} If "
        "JLinkExe or JLink.exe runs, wait until it has ended; close any other program that uses the probe, "
        "for example OpenOCD or another debugger, "
        f"{'before you start another command' if after_write else 'and run the command again'}.")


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
        f"an incomplete program. {again(what)}")


def data_unknown(may_run: bool, what: str | None) -> str:
    runs = " J-Link may still be running." if may_run else ""
    return (
        "The write failed and tan could not read the board, so it may hold an incomplete program."
        f"{runs} {again(what, may_run)}")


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
        f"so the board may hold an incomplete program. {again(folder)}")


def new_session_differs(differ: Sequence[str], no_reset: bool, folder: str | None) -> str:
    """J-Link reported a good write. If the chip does not hold the data all the same, a reset
    would start an incomplete program."""
    cause = (
        " The previous program may have run and changed the memory, because J-Link's exit can "
        "resume the core." if no_reset else "")
    return (
        "J-Link reported a good write, but a new J-Link session read other data at "
        f"{', '.join(differ)}, so the board may hold an incomplete program.{cause} "
        f"{again(folder)}")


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
        f"{halted}{runs} {again(folder, may_run)}")


def crashed_unconfirmed(read_all: bool, may_run: bool, left_halted: bool) -> str:
    """No read found other data, but the core was in lockup, and there is no good read with a halted
    core. `read_all`: a read without a proven halt was complete, and equal to the new data."""
    crashed = "The core is in lockup, so the program that runs has crashed."
    halted = " The core may still be halted, so that no program runs." if left_halted else ""
    runs = " J-Link may still be running." if may_run else ""
    if read_all:
        wait = f" Keep the board switched on until {NO_JLINK_RUNS}." if may_run else ""
        return f"{crashed} {NOT_CHECKED}. This is no reason to flash again.{halted}{runs}{wait}"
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


def new_session_unreadable(read_before: bool, crashed: int) -> str:
    """`read_before`: `--readback` read the data in the write session. `crashed`: how often."""
    if crashed:
        return (
            "J-Link reported a good write, but tan could not compare the board with the new data, "
            f"because J-Link crashed{times(crashed)}. Keep the board switched on and run the same command "
            "again. If J-Link crashes again, use another J-Link version.")
    known = (
        " The read-back in the write session was good, but J-Link may have read its own copy "
        "there." if read_before else "")
    return (
        f"{NOT_CHECKED}, because a new J-Link session could not read it.{known} A program that "
        "sleeps can cause this. This alone is no reason to flash again.")


def read_back_refused(why: str) -> str:
    return f"{NOT_CHECKED}, because tan did not start J-Link: {why}. This says nothing about the board."


# ── the data beside the new program ─────────────────────────────────────────


def _nothing(what: str) -> str:
    return f"{what}, so {FLOW_D.wrote_nothing}."


def store_unusable(why: str) -> str:
    return _nothing(
        f"tan cannot keep a copy of the data beside the new program ({why})") + (
        " Correct that and run the same command again. A network drive that does not support file "
        "locks can cause it.")


def earlier_open(folder: str, same_probe: bool) -> str:
    """After a message that tan cannot open the probe."""
    return (
        f" An earlier flash {'with this probe' if same_probe else 'on this PC'} did not end well "
        f"({folder}), so the board may hold an incomplete program: keep it switched on.")


def backup_damaged(folder: str, why: str) -> str:
    return _nothing(f"The flash backup in {folder} is damaged ({why})") + (
        " It may be the only copy of data from an interrupted flash. Keep the board switched on "
        "and contact Alp Lab support with that folder. If no flash was interrupted, move the "
        "folder to another place and run the same command again.")


def jlink_still_running(folder: str) -> str:
    return _nothing(
        "An earlier flash did not end properly, and a J-Link still runs on this PC") + (
        f" It may still be writing. {again(folder, wait=True)}")


#: tan's own choice, no measured limit: a write shows its progress much more often.
HANGS_AFTER_MIN = 10


def end_a_hanging_one(who: str) -> str:
    """The only way out when J-Link hangs. It has a price, so the text names it."""
    return (
        f"If there is nothing new in its output for {HANGS_AFTER_MIN} minutes, it hangs. Then you can "
        f"only end it yourself{who}. The board may hold an incomplete program after that: keep it "
        "switched on and run the same command again; tan waits until the probe is ready.")


def session_runs(folder: str, programs: Sequence[str], log: str, over: bool) -> str:
    """Like `jlink_still_running`, when the session of that write shows it. `over`: the write has
    provably ended."""
    who = f" ({', '.join(programs)})" if programs else ""
    if over:
        end = "you may end that program" if programs and all("(JLink" in p for p in programs) else (
            "you may end that program if no other work needs it")
        return _nothing(
            "J-Link has ended an earlier write, but a program that was started with J-Link still "
            f"runs{who} or has {log} open") + (
            f" The write is over, so {end}. Keep the board switched on, and run "
            "the same command again.")
    return f"{jlink_still_running(folder)} J-Link{who} writes its output to {log}. {end_a_hanging_one('')}"


def sector_unread(addresses: Sequence[str]) -> str:
    return _nothing("tan could not read the data beside the new program at " + ", ".join(addresses)) + (
        " Run the same command again. If it fails again, contact Alp Lab support with the output "
        "of this run.")


BESIDE = "The data beside the new program"  # or the boot list: `flash_list_compare.WHAT`


def old_data_changed(
    transcript: str | None, tried_again: bool, told_to_end: bool = False, what: str = BESIDE,
    earlier: str | None = None) -> str:
    """The check failed two times, or one time and then came Ctrl-C or `told_to_end`. That nothing was written
    is only what J-Link says. `earlier`: as in `halt_refused`; then a load into the RAM is no good advice."""
    ram, why_yes = ("", "") if earlier else (
        ", or (on an Ensemble E8) stop the program on the board by starting a small program in RAM with "
        "`tan flash --ram --allow-incomplete-flash`",
        " That option is right here, because J-Link reported that nothing was written.")
    changed = f"{what} changed before the write"
    if not tried_again:
        return (
            f"{changed}, and tan did not read the board again, because "
            f"{TOLD_TO_END if told_to_end else 'you pressed Ctrl-C'}. Keep the board switched on and run the "
            "same command again.")
    return (
        f"{changed}, also when tan tried again. Keep the board switched on. Probably a program on the "
        "module writes there: the one that is on the board now, which runs between the J-Link sessions, or "
        "Linux on the Cortex-A32 cores. A wrong read by J-Link can also cause this. Stop Linux"
        f"{ram}, and then run the same command again at once.{why_yes} If it fails again, {_contact(transcript)}.")


def old_data_unchecked(error: str, transcript: str | None, what: str = BESIDE) -> str:
    """The check of the old data failed, but not because the data differs."""
    said = f"J-Link: {error}" if error else "J-Link gave no answer"
    return _nothing(f"J-Link could not check t{what[1:]} ({said})") + (
        " Run the same command again. If it fails again, contact Alp Lab support with "
        f"{transcript or 'the output of this run'}.")


def old_data_erased(count: int, first: str, folder: str) -> str:
    """tan read the old data two times, and J-Link said between them that it wrote nothing."""
    return (
        f"{count} bytes of the data beside the new program became 0xFF after tan had read them, "
        f"the first at {first}. J-Link may have started a write that its output does not show, so "
        "tan stopped, and the board may hold an incomplete program. The data from before is in "
        f"{folder}. {again('that folder', then=_THEN_ASKS)}")


def second_read_failed(why: str, folder: str | None, may_run: bool, what: str = BESIDE) -> str:
    """The old data had changed after tan had read it, and then tan could not read it again. So
    nothing shows that the write session before really wrote nothing."""
    return (
        f"{what} changed after tan had read it, and tan could not read it again: {why}. "
        f"The board may hold an incomplete program. {again(folder, wait=may_run)}")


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
    next_step = f"{old}. {again('that folder', then=_THEN_ASKS)}"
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
        "does not delete that folder. A program that runs on the chip can change its own data. "
        f"If the values are still different when you flash again, tan {_ASKS}.")


def backup_open(folders: Sequence[tuple[str, str]]) -> str:
    """`folders`: `(folder, time)` of the records that have data, the newest first."""
    many, which, them = ("An earlier flash", "it", "that folder") if len(folders) == 1 else (
        f"{len(folders)} earlier flashes", "each of them, the newest first,", "these folders")
    places = ", ".join(f"{folder} ({time_text(created)})" for folder, created in folders)
    return (
        f"{many} did not end properly or could not be checked, so data beside the programs on that "
        "board may already be erased. tan cannot know whether it is the board that is connected "
        f"now. The data from before {which} is in {places}. To put it back, flash the "
        "program again that you flashed then: tan asks when data is missing there. If you miss "
        f"nothing, move {them} to another place: then this warning ends.")


def time_text(created: str) -> str:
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
    if why == STOP_UNREAD:
        return (
            f"{head}tan could not read the board after the write of {after}. J-Link reported a good "
            f"write for {after}. Keep the board switched on, and flash only the entries that were not "
            "started.")
    if why in (STOP_CTRL_C, STOP_SIGNAL_GOOD):
        who = "you pressed Ctrl-C" if why == STOP_CTRL_C else TOLD_TO_END
        return (f"{head}{who} during the write of {after}. To write it, flash only the entries that were not "
                "started.")
    what = {
        STOP_SIGNAL: f"{TOLD_TO_END} during the write of",
        STOP_QUESTION: "tan needs an answer about the saved data for",
        STOP_PROGRAMS: "tan needs an answer about the programs on the board for",
        STOP_LIST: "the boot list on the board changed after your answer for",
        STOP_INCOMPLETE: "the board may hold an incomplete program after",
        STOP_NO_HALT: "the core was not proven to halt for",
        STOP_CHIP: "tan could not confirm that the expected chip was still connected for",
        STOP_UNCHECKED: "J-Link did not check the old data before the write of",
    }.get(why, "J-Link may still be running after")
    return f"{head}{what} {after}. First do what the message for {after} says."
