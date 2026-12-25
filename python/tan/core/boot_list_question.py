# SPDX-License-Identifier: Apache-2.0
"""The one question of `tan flash` about the programs that a board starts (tan-cli#1712), and the
words around it. Pure.

`tan.core.atoc_decision` says whether there is a question, `tan.commands.flash_boot_question` asks
it. A message has one sentence for what is lost and one for what to do."""
from __future__ import annotations

from collections.abc import Collection, Sequence

from tan.core.atoc_decision import LOST, NOT_READABLE, AtocDecision
from tan.core.atoc_guard_messages import FACTORY_MCUBOOT_ATOC_NAME
from tan.core.atoc_replacement import DEVICE_ENTRY
from tan.core.atoc_table import DAMAGED, EMPTY, UNKNOWN_FORMAT, AtocTable
from tan.core.flash_plan import ATOC_ACK_FLAG
from tan.core.flow_d_messages import FLOW_D

#: Only this word lets the flash go on.
YES = "yes"
#: `bootList.decision.answerFrom`.
FLAG, MANIFEST, TERMINAL = "flag", "manifest", "terminal"


def _list(parts: Sequence[str]) -> str:
    return " and ".join(filter(None, (", ".join(parts[:-1]), parts[-1])))


def _programs(names: Collection[str], a32: Collection[str]) -> str:
    """tan knows only the core of a program for the A32 cores, so it says `normally`."""
    own = [f"the boot loader {n}" if n == FACTORY_MCUBOOT_ATOC_NAME else n
           for n in names if n not in a32]
    linux = [n for n in names if n in a32]
    return _list([*own, *(
        [f"the programs of the A32 cores, normally Linux ({', '.join(linux)})"] if linux else [])])


def _lost(table: AtocTable, decision: AtocDecision, new_names: Collection[str]) -> str:
    a32 = {e.name for e in table.entries if (e.core or "").startswith("A32")}
    programs = [n for n in dict.fromkeys(decision.lost) if n != DEVICE_ENTRY]
    gone = [n for n in programs if n not in new_names]
    other = [n for n in programs if n in new_names]
    erased = [n for n in dict.fromkeys(decision.overwritten)
              if n != DEVICE_ENTRY or n not in decision.lost]
    said = []
    if gone:
        said.append(f"the board no longer starts {_programs(gone, a32)}")
    if other:
        said.append(f"the board starts {_programs(other, a32)} from another place or in another way")
    if DEVICE_ENTRY in decision.lost:
        said.append("the board has another device configuration (DEVICE)" if DEVICE_ENTRY in new_names
                    else "the board has no device configuration (DEVICE) any more")
    if erased:
        many = len(erased) > 1
        who = _list(erased) if set(erased) != set(programs) else "they" if many else "it"
        said.append(f"{who} must be flashed again, because this flash overwrites "
                    f"{'them' if many else 'it'}")
    if decision.doubts:
        said.append("tan cannot tell whether every other program still starts")
    return f"After this flash {', and '.join(said)}."


def _list_is(table: AtocTable) -> str:
    return {
        EMPTY: "its boot list reads as empty, and a failed read can look the same",
        DAMAGED: "its boot list is damaged",
        UNKNOWN_FORMAT: "its boot list has a format that tan does not know",
    }.get(table.state, f"its boot list could not be read: {table.reason or table.state}")


def sentence(table: AtocTable, decision: AtocDecision, new_names: Collection[str]) -> str:
    """What the flash would cost. `table`: the list of the board. `new_names`: the programs in the
    new one."""
    if decision.because == LOST:
        return _lost(table, decision, new_names)
    if decision.because == NOT_READABLE:
        return (f"tan cannot read which programs this board starts ({_list_is(table)}), so other "
                "programs may no longer start after this flash.")
    why = "; ".join(decision.doubts) or "it could not compare the boot lists"
    return f"tan cannot tell whether every program of the board still starts after this flash: {why}."


def _keep(decision: AtocDecision, left_out: Collection[str]) -> str:
    """`left_out`: the programs of this project that `--core` leaves out of the run."""
    ours = [n for n in decision.lost if n in left_out]
    return f"To keep {_list(ours)}, run the command without `--core`. " if ours else ""


def ask(what: str, decision: AtocDecision, left_out: Collection[str], seconds: float) -> str:
    return (f"{what}\n{_keep(decision, left_out)}{FLOW_D.nothing} yet. Continue? Type {YES}. "
            f"Anything else, or no answer in {seconds:g} seconds, stops:")


def refusal(
    what: str, decision: AtocDecision, left_out: Collection[str], why: str = "",
) -> str:
    """`why`: what happened at the terminal; empty when tan could not ask."""
    # After a power cycle with a bad list the cores stay off, and tan cannot reach the board.
    to = ("Keep the board switched on, and to" if decision.because == NOT_READABLE else "To")
    return (f"{what} {FLOW_D.nothing}{f', because {why}' if why else ''}. {_keep(decision, left_out)}"
            f"{to} flash anyway, {f'type {YES} next time, or ' if why else ''}add `{ATOC_ACK_FLAG}`.")


def since(what: str) -> str:
    """`what` after the write."""
    return what.replace("After this flash", "Since this flash", 1).replace(
        "because this flash overwrites", "because this flash overwrote")


NOT_YES = f"the answer was not {YES}"


def no_answer(seconds: float) -> str:
    return f"there was no answer in {seconds:g} seconds"


CHANGED = (
    "The boot list on the board is not the same any more as when tan asked, so your answer does not "
    f"count for it. {FLOW_D.nothing}. Keep the board switched on, and run the same command again.")


def another_chip(before: str, now: str) -> str:
    return (
        f"{FLOW_D.nothing}: the connected chip had the ID {before} when tan asked, and has {now} now. "
        "Check that the right board is connected and that its cable sits firmly, and run the same "
        "command again.")


#: For a preview: a dry run starts no J-Link.
PREVIEW = (
    "NOTE: a real write REPLACES the ENTIRE ATOC (boot list) of the board. The real run first reads "
    "which programs the board starts, and asks before it writes when one of them would no longer "
    f"start or tan cannot tell. A run that cannot ask stops then, unless you add {ATOC_ACK_FLAG} (or "
    "set flash_args.atoc_unqueryable: true).")
