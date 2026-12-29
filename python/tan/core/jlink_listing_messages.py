# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says when a list of the J-Link probes fails after a write session of the run has started
(tan-cli#1693): what is wrong with its repair hint, then what is true about the data, then a next step that
writes nothing. A second write, or a probe that is pulled out, can do harm then. Pure."""
from __future__ import annotations

from tan.core.flow_d_messages import FLOW_D

#: For a cause whose text does not say which of its parts tell the user to flash again.
UNNAMED = "The list of the J-Link probes failed."
_THIS = "The data of this write may be on the board, but it is not proven."
_EARLIER = "The data that an earlier entry wrote may be on the board, but it is not proven."
_NOTHING = f"{FLOW_D.nothing}."
#: After the next step of an entry that wrote nothing: the earlier ones are compared and need no more.
_THE_REST = "After that, flash only the entries that were not written."

#: Before the compare, when probes share a serial number: J-Link opens a probe by that number only.
_WRAPPER_FIRST = "Let the J-Link wrapper show only the probe that tan wrote with. "


def probe_option(serial: str | None, path: str | None, unique: bool | None, *, several: bool) -> str:
    """The options of `tan probe dump` that can select the probe that tan wrote with, and no other one.
    A serial number alone only when no other probe had it then. Else the USB path too: then tan refuses
    another probe at that path, and does not take one with the same number at another path. `several`: the
    list shows more than one probe."""
    if serial and unique:
        return f" --probe-serial {serial}"
    option = f" --probe-usb-path {path}" if path else ""
    option += f" --probe-serial {serial}" if serial else ""
    return option or (" --probe-serial SERIAL" if several else "")


def after_a_write(
    what: str, *, this_entry: bool, unproven: bool, option: str, shared: bool = False, later: str = "",
) -> str:
    """`what`: the cause and its repair hint. `this_entry`: its write session has started. `unproven`: tan
    did not compare what an earlier entry wrote. `option`: how to choose the probe of this run. `shared`:
    probes share its serial number. `later`: what is still to do after the compare."""
    nothing = "" if FLOW_D.wrote_nothing in what else _NOTHING
    if not this_entry and not unproven:
        return " ".join(filter(None, (what, nothing, later, _THE_REST)))
    data = _THIS if this_entry else " ".join(filter(None, (_EARLIER, nothing)))
    step = (f"Keep the board switched on. {_WRAPPER_FIRST if shared else ''}Then read the data with "
            f"`tan probe dump ADDR LENGTH --out FILE{option}` and compare it; do not start another flash "
            "before that.")
    return " ".join(filter(None, (what, data, step, later)))
