# SPDX-License-Identifier: Apache-2.0
"""Messages built from parts, so that one can be said without the parts that tell the user to flash again or
to unplug the probe (tan-cli#1693): after a write of `tan flash` that step can do harm. Nothing is ever cut
out of a finished message, so a quoted line of a wrapper stays as it is. Pure."""
from __future__ import annotations

from typing import NamedTuple


class Rerun(NamedTuple):
    """A part that says to run the command again, or to unplug the probe first. `instead`: what stands in
    its place after a write."""

    words: str
    instead: str = ""


class Words(str):
    """The parts in a row. The `str` itself is the whole message; `kept` is the one after a write."""

    kept: str

    def __new__(cls, *parts: str | Rerun) -> Words:
        self = super().__new__(cls, "".join(p.words if isinstance(p, Rerun) else p for p in parts))
        self.kept = "".join(p.instead if isinstance(p, Rerun) else kept(p) for p in parts)
        return self


def sentences(first: str, second: str) -> Words:
    """With a space between them. After a write, a second one that only says to run again is not there."""
    return Words(first, " ", second) if kept(second) else Words(first, Rerun(f" {second}"))


def kept(text: str) -> str:
    """`text` without the parts that say to run again. A plain string has none."""
    return getattr(text, "kept", text)
