# SPDX-License-Identifier: Apache-2.0
"""`data.plannedCommands` can be pasted without `>=` becoming a redirect (tan-cli#1616)."""
from __future__ import annotations

import shlex

import pytest

from tan.core.bootstrap import fallback_facts
from tan.core.planned_command import planned_command


@pytest.mark.parametrize("spec", [
    *fallback_facts((3, 12)).pip_sdk_extras, "west>=0.14.0", 'foo<2; python_version < "3.13"',
])
def test_a_requirement_survives_a_shell(spec):
    argv = ["python", "-m", "pip", "install", "-q", spec]
    line = planned_command(argv)
    # `punctuation_chars` makes an unquoted `>` its own token, as a shell does.
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    assert list(lexer) == argv


def test_plain_arguments_paths_and_notes_are_unchanged():
    for argv in (["C:\\R&D\\py.exe", "-m", "pip", "wheel", "C:\\ws\\r.txt"], ["#", "tan", "a<b"]):
        assert planned_command(argv) == " ".join(argv)
