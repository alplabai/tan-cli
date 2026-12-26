# SPDX-License-Identifier: Apache-2.0
"""What the user must know when a Ctrl-C ends the run (tan-cli#1712).

A `KeyboardInterrupt` reaches `tan.cli.main` only as the exit code 130, so the command that was
running leaves its text here for the JSON output."""
from __future__ import annotations

_note: str | None = None


def leave(text: str) -> None:
    global _note
    _note = text


def is_left() -> bool:
    return _note is not None


def added_to(message: str) -> str:
    """`message` with the text after it. The text is used once."""
    global _note
    text, _note = _note, None
    return f"{message}: {text}" if text else message
