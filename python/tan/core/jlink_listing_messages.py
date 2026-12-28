# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says when a list of the J-Link probes fails after a write session of the run has started
(tan-cli#1693). One sentence says what is wrong, one that the data is not proven, and the next step writes
nothing: a second write, or a probe that is pulled out, can do harm then. Pure."""
from __future__ import annotations

from tan.core.flow_d_messages import NO_JLINK_RUNS

_THIS = "The data of this write may be on the board, but it is not proven."
_EARLIER = "The data that an earlier entry wrote may be on the board, but this list does not prove it."


def first_sentence(text: str) -> str:
    """The cause of a message that says the cause first, without its next step."""
    return f"{text.split('. ')[0].removesuffix('.')}."


def cause_in_list(text: str) -> str:
    """`first_sentence` for the words of `jlink_choice.list_problem`. Probes with one serial number need a
    wrapper before anything can read the board, so that stays."""
    cause = first_sentence(text)
    if cause.endswith("cannot tell them apart."):
        return f"{cause[:-1]} without a wrapper that shows only the wanted one."
    return cause


def after_a_write(cause: str, *, this_entry: bool, nothing: str, option: str, may_run: bool) -> str:
    """`this_entry`: its write session has started, else only that of an earlier entry. `nothing`: that
    this entry wrote nothing, or empty. `option`: how this run chose the probe. `may_run`: J-Link may still
    run."""
    data = _THIS if this_entry else " ".join(filter(None, (_EARLIER, nothing)))
    hold = f" until {NO_JLINK_RUNS}. Then" if may_run else ", and"
    return (f"{cause} {data} Keep the board switched on{hold} read the data with "
            f"`tan probe dump ADDR LENGTH --out FILE{option}` and compare it; do not start another flash "
            "before that.")
