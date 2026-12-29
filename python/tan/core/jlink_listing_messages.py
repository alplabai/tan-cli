# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says when a list of the J-Link probes fails after a write session of the run has started
(tan-cli#1693): what is wrong with its repair hint, then what is true about the data, then a next step that
writes nothing. A second write, or a probe that is pulled out, can do harm then. Pure."""
from __future__ import annotations

from tan.core.flow_d_messages import FLOW_D

_THIS = "The data of this write may be on the board, but it is not proven."
_EARLIER = "The data that an earlier entry wrote may be on the board, but it is not proven."
_NOTHING = f"{FLOW_D.nothing}."
#: After the next step of an entry that wrote nothing: the earlier ones are compared and need no more.
_THE_REST = "After that, flash only the entries that were not written."

#: The words of every command that say to flash again, or to unplug the probe first, and what stays of them.
#: In this order: a longer one before its own end.
_AGAIN = (
    (" Unplug the probe, plug it in and run the command again.", ""),
    ("Unplug the others, or use ", "Use "),
    (", or unplug it and plug it in", ""),
    ("Check its cable and run the command again.", "Check its cable and connect it again."),
    (" Run `tan reset`, then run the command again, and update the J-Link software.",
     " Update the J-Link software."),
    (" Run `tan reset`, then run the command again.", ""),
    ("Run the command again, and update the J-Link software", "Update the J-Link software"),
    (" Run the command again, and update the J-Link software.", " Update the J-Link software."),
    (" Run the command again.", ""),
    (", then run the command again", ""),
    (", then run the same command again", ""),
    (", and run the command again", ""),
    (", and run the same command again", ""),
    (" and run the command again", ""),
    (" and run the same command again", ""),
)


def without_run_again(text: str) -> str:
    """The cause and the repair hint of a message for a list that failed before any write."""
    for words, stays in _AGAIN:
        text = text.replace(words, stays)
    return text


def after_a_write(what: str, *, this_entry: bool, unproven: bool, option: str, later: str = "") -> str:
    """`what`: the cause and its repair hint. `this_entry`: its write session has started. `unproven`: tan
    did not compare what an earlier entry wrote. `option`: how to choose the probe of this run. `later`:
    what is still to do after the compare."""
    nothing = "" if FLOW_D.wrote_nothing in what else _NOTHING
    if not this_entry and not unproven:
        return " ".join(filter(None, (what, nothing, later, _THE_REST)))
    data = _THIS if this_entry else " ".join(filter(None, (_EARLIER, nothing)))
    step = ("Keep the board switched on. Then read the data with "
            f"`tan probe dump ADDR LENGTH --out FILE{option}` and compare it; do not start another flash "
            "before that.")
    return " ".join(filter(None, (what, data, step, later)))
