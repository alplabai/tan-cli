# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1611: `--help` must not print a metavar after an on/off flag.

typer 0.29's rich help panel rendered `--offline <bool>` and `--help <bool>`
for every flag, which reads as if the flag took a value and broke alp-sdk's
`scripts/check_tan_docs_surface.py` (it reads the metavar column to decide
whether an option takes one). Value options must keep theirs.
"""
from __future__ import annotations

import re

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.command_table import COMMAND_TABLE

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _help(*argv: str) -> str:
    result = CliRunner().invoke(app, [*argv, "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return _ANSI.sub("", result.output)


@pytest.mark.parametrize("argv", [(), *((spec.name,) for spec in COMMAND_TABLE)],
                         ids=lambda a: " ".join(a) or "<root>")
def test_no_bool_metavar_in_help(argv: tuple[str, ...]) -> None:
    out = _help(*argv)
    assert "--help" in out
    assert "<bool>" not in out


#: Maintainer vocabulary that leaked into command docstrings, which `--help`
#: prints: the deleted Rust CLI's clap global args, its source paths, and the
#: retired oracle. It belongs in a `#` comment beside the code.
_MAINTAINER_NOTES = ("clap", "GlobalArgs", "global = true", "crates/", "oracle")


@pytest.mark.parametrize("argv", [(), *((spec.name,) for spec in COMMAND_TABLE)],
                         ids=lambda a: " ".join(a) or "<root>")
def test_help_carries_no_maintainer_notes(argv: tuple[str, ...]) -> None:
    out = _help(*argv)
    assert [w for w in _MAINTAINER_NOTES if w in out] == []


def test_value_options_keep_their_metavar() -> None:
    rows = {line.split()[1]: line for line in _help("validate").splitlines()
            if line.lstrip("│ ").startswith("--")}
    assert re.search(r"--board-yaml\s+PATH\s", rows["--board-yaml"])
    assert re.search(r"--format\s+<text\|json\|diagnostic-v1\|sarif>\s", rows["--format"])
    assert re.match(r"--offline\s{2,}Run only", rows["--offline"].strip("│ "))
