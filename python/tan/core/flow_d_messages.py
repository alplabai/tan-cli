# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when an MRAM write did not succeed (tan-cli#1712). Pure.

Never advise a reset, a power cycle or a second write while the board may hold an incomplete
program, and always end with a step that is still open to the user. The details (DHCSR, J-Link's
last lines, the reset at the end) are in the JSON output and in `docs/setools.md`."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tan.core.probe_plan import CORES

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
    "--no-reset: no reset command was sent, but the core is not stopped. Until you reset the board "
    "or switch it off and on, the new program may already run, or a mix of the old and the new one")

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


@dataclass(frozen=True)
class Wording:
    """What differs between Flow D and `--raw`: the next step when the data is complete, and how
    to say that this entry wrote nothing. An earlier entry of the run may have written, and the
    prefix of every message names the entry."""

    start: str
    nothing: str
    wrote_nothing: str


FLOW_D = Wording(
    "run `tan reset` to start the new program; no second flash is needed",
    "Nothing was written for this entry", "tan wrote nothing for this entry")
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


def _identify(core: str) -> str:
    """`tan probe identify` without `--attach` reads only the debug port, which also answers
    when the core does not."""
    name = core if core in CORES else "|".join(CORES)
    return (
        f"run `tan probe identify --attach --core {name}` (J-Link may reset the board if the core "
        "does not answer)")


def _support(transcript: str | None) -> str:
    return f"No answer: contact Alp Lab support with {transcript or 'the output of this run'}."


def _wait(core: str, transcript: str | None, board: str = "it") -> str:
    return (
        f"Keep {board} switched on, do not reset it and do not flash until {NO_JLINK_RUNS}. "
        f"Then {_identify(core)}; if it answers, run the same command again. "
        f"{_support(transcript)}")


def no_reset_note(good: bool) -> str:
    """`jlink.resetNote` of a `--no-reset` run. The advice only fits a complete write."""
    if not good:
        return ("--no-reset: no reset command was sent. J-Link's exit may still resume the core; "
                "the board is not held in reset.")
    return f"{NO_RESET}."


def halt_refused(
    words: Wording, core: str, transcript: str | None, what: str = "The core did not halt",
) -> str:
    return (
        f"{what}, so {words.wrote_nothing}. If every earlier flash ended without an error, "
        "run `tan reset` and then the same command again at once. If not, or if that does not "
        f"help, keep the board switched on, do not reset it, and {_identify(core)}. "
        f"{_support(transcript)}")


def check_unfinished(
    words: Wording, check: str, core: str, transcript: str | None, halts: bool = False,
) -> str:
    """A check before the write whose J-Link may still run. `halts`: the check halts the core."""
    holds = " and may hold the core" if halts else ""
    return (
        f"The {check} did not finish, so {words.wrote_nothing}. J-Link may still be "
        f"running{holds}. {_wait(core, transcript, 'the board')}")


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


def still_writing(core: str, transcript: str | None) -> str:
    return (
        "J-Link may still be writing, so the board may hold an incomplete program. "
        f"{_wait(core, transcript)}")


def ctrl_c_ignored() -> str:
    return (
        "tan does not stop yet, because J-Link is writing the flash and the board could be left "
        "with an incomplete program. Press Ctrl-C again to stop all the same.")


def write_interrupted(folder: str | None) -> str:
    old = f" The old data is in {folder}." if folder else ""
    return (
        "The write was interrupted, so the board may hold an incomplete program. Keep it switched "
        f"on and do not reset it.{old} Run the same command again.")


def data_is_there(words: Wording) -> str:
    return (
        "The write failed, but tan read the board and it holds all the new data. Next step: "
        f"{words.start}.")


def data_differs(differ: Sequence[str]) -> str:
    return (
        f"The write failed and tan read other data at {', '.join(differ)}, so the board may hold "
        "an incomplete program. Keep it switched on, do not reset it, and run the same command "
        "again.")


def data_unknown(may_run: bool, core: str, transcript: str | None) -> str:
    head = "The write failed and tan could not read the board, so it may hold an incomplete program."
    if may_run:
        return f"{head} J-Link may still be running. {_wait(core, transcript)}"
    step = _identify(core)
    return (
        f"{head} Keep it switched on and do not reset it. {step[0].upper()}{step[1:]}; if it "
        f"answers, run the same command again. {_support(transcript)}")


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


def previous_program_runs(stopped: bool) -> str:
    """`stopped`: something in this run went wrong, so a power cycle can do harm now."""
    step = ("Switching the board's power off and on starts the new one, but first do what the other "
            "messages of this run say." if stopped else
            "Switch the board's power off and on to start the new one.")
    return f"{OTHER_RUNS[0].upper()}{OTHER_RUNS[1:]}. {step}"


def write_differs(differ: Sequence[str]) -> str:
    """`--readback` read other data although J-Link reported a good write."""
    return (
        f"J-Link reported a good write, but the read-back read other data at {', '.join(differ)}, "
        "so the board may hold an incomplete program. Keep it switched on, do not reset it, and "
        "run the same command again.")


def new_session_differs(differ: Sequence[str], no_reset: bool) -> str:
    """J-Link reported a good write. If the chip does not hold the data all the same, a reset
    would start an incomplete program."""
    cause = (
        " The previous program may have run and changed the memory, because J-Link's exit can "
        "resume the core." if no_reset else "")
    return (
        "J-Link reported a good write, but a new J-Link session read other data at "
        f"{', '.join(differ)}, so the board may hold an incomplete program.{cause} Keep it "
        "switched on, do not reset it, and run the same command again.")


def difference_unconfirmed(where: Sequence[str], kept: str | None = None) -> str:
    """The first read found other data, or a core in lockup; no read with a halted core. `kept`:
    where the data from before the write is, when data beside the program looked different."""
    found = f"it read other data at {', '.join(where)}" if where else "the core was in lockup"
    saved = f" The data from before the write is in {kept}." if kept else ""
    return (
        f"{NOT_CHECKED}: {found}, but a read can be wrong while the core is not halted, and tan "
        f"could not halt it to read again.{saved} Keep the board switched on, do not reset it, and "
        "run the same command again.")


def new_session_unreadable(read_before: bool) -> str:
    """`read_before`: `--readback` read the data in the write session."""
    known = (
        " The read-back in the write session was good, but J-Link may have read its own copy "
        "there." if read_before else "")
    return (
        f"{NOT_CHECKED}, because a new J-Link session could not read it.{known} A program that "
        "sleeps can cause this; it is no reason to flash again.")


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


def jlink_still_running(folder: str, seen: bool) -> str:
    if seen:
        return _nothing(
            "An earlier flash did not end properly, and a J-Link still runs on this PC") + (
            " It may still be writing: keep the board switched on and do not reset it. When "
            f"{NO_JLINK_RUNS}, run the same command again. The data from before that flash is in "
            f"{folder}.")
    return _nothing(
        "An earlier flash did not end properly, and tan cannot list the programs of this PC") + (
        " A J-Link may still be writing: keep the board switched on and do not reset it. Look "
        f"yourself whether a J-Link runs. When {NO_JLINK_RUNS}, move the folder {folder} to "
        "another place and run the same command again. Keep that folder: it has the data from "
        "before that flash.")


def sector_unread(addresses: Sequence[str]) -> str:
    return _nothing(
        "tan could not read the data beside the new program at " + ", ".join(addresses)) + (
        " Run the same command again. If it fails again, contact Alp Lab support with the output "
        "of this run.")


def old_data_changed(transcript: str | None) -> str:
    """The check before the write failed two times."""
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
        f"{folder}. Keep the board switched on, do not reset it, do not flash it again, and "
        "contact Alp Lab support with that folder.")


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
    support = (
        "keep the board switched on, do not reset it, do not flash it again, and contact Alp Lab "
        "support with that folder.")
    if good_write and not differ:
        return (
            f"After the write, {beside}. J-Link may have erased them, or a program on the chip "
            f"formats its own storage there. {old}. If your program does not do that, {support}")
    next_step = f"{old}. {support[0].upper()}{support[1:]}"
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
        "does not delete that folder, also when you flash again. A program that runs on the chip can "
        "change its own data. If nothing should have written there, check that data when the flash "
        "has worked.")


def backup_open(folders: Sequence[tuple[str, str]]) -> str:
    """`folders`: `(folder, time)` of the records that have data, the newest first."""
    many, which, them = ("An earlier flash", "it", "that folder") if len(folders) == 1 else (
        f"{len(folders)} earlier flashes", "each of them, the newest first,", "these folders")
    return (
        f"{many} did not end properly or could not be checked, so data beside the programs on that "
        "board may already be erased. tan cannot know whether it is the board that is connected "
        f"now. The data from before {which} is in {_folders(folders)}. If you miss data on the "
        f"board, contact Alp Lab support with {them}. If you miss nothing, move {them} to another place: then this "
        "warning ends.")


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


def not_started(entry_id: str, after: str, why: str) -> str:
    """An entry after one that stopped the run."""
    head = f"{entry_id}: not started, nothing was written for it, because "
    if why == STOP_CHECK:
        return (
            f"{head}J-Link may still be running after the check of {after}. J-Link reported a "
            f"good write for {after}. When {NO_JLINK_RUNS}, flash only the entries that were not "
            "started.")
    what = {
        STOP_INCOMPLETE: "the board may hold an incomplete program after",
        STOP_NO_HALT: "the core was not proven to halt for",
        STOP_UNCHECKED: "J-Link did not check the old data before the write of",
    }.get(why, "J-Link may still be running after")
    return f"{head}{what} {after}. First do what the message for {after} says."
