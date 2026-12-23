# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1700: no help text and no unknown-option hint may lead a user to a
retired option. Its own `--help` row still says what replaced it."""

from __future__ import annotations

import re

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from tan.cli import app, is_retired_option
from tan.command_table import COMMAND_TABLE
from tan.commands.build_cmd import _RETIRED_FLAGS
from tan.commands.completion_cmd import script_for

_COMMANDS = [spec.name for spec in COMMAND_TABLE]


def _load(name: str):
    root = get_command(app)
    return root.get_command(root.make_context("tan", [], resilient_parsing=True), name)


def _retired(command) -> set[str]:
    return {o for p in command.params if is_retired_option(p) for o in p.opts}


def _hint(argv: list[str]) -> str:
    result = CliRunner().invoke(app, argv, env={"COLUMNS": "400"})
    assert result.exit_code == 2, result.output
    assert "No such option" in result.output
    return result.output


def test_build_marks_exactly_the_options_it_refuses() -> None:
    assert _retired(_load("build")) == set(_RETIRED_FLAGS)


@pytest.mark.parametrize("name", _COMMANDS)
def test_no_help_text_names_a_retired_option(name: str) -> None:
    command = _load(name)
    texts = {"<command>": command.help or ""}
    texts |= {p.name: getattr(p, "help", None) or "" for p in command.params
              if not is_retired_option(p)}
    named = {(where, opt) for where, text in texts.items() for opt in _retired(command)
             if re.search(rf"{re.escape(opt)}(?![\w-])", text)}
    assert named == set()


@pytest.mark.parametrize("name", [n for n in _COMMANDS if _retired(_load(n))])
def test_no_hint_names_a_retired_option(name: str) -> None:
    retired = _retired(_load(name))
    for opt in sorted(retired):
        for typo in (opt + "x", opt[:-1], opt[:3] + opt[4:]):
            _, _, hint = _hint([name, typo]).partition("Possible options:")
            offered = set(re.findall(r"--[\w-]+", hint))
            assert offered & retired == set(), typo


def test_a_live_option_is_still_suggested() -> None:
    assert "No such option: --plam (Possible options: --plan-from)" in _hint(["build", "--plam"])


def test_no_hint_is_printed_when_only_retired_options_are_close() -> None:
    assert "Possible options" not in _hint(["build", "--no-auto-bootstrapx"])


def test_the_retired_option_itself_still_names_its_replacement() -> None:
    result = CliRunner().invoke(app, ["build", "--plan"])
    assert result.exit_code == 2
    assert "`--plan` is retired: run `tan build --plan-from FILE`" in result.output


def _completion_lines(shell: str, name: str) -> str:
    """What the script offers after `tan <name>`."""
    script = script_for(shell)
    if shell == "fish":
        return "\n".join(line for line in script.splitlines()
                         if re.search(rf"seen_subcommand_from [^']*\b{name}\b", line))
    return "\n".join(re.findall(rf"^ *{re.escape(name)}\)\n(.*?);;", script, re.M | re.S))


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish"])
@pytest.mark.parametrize("name", [n for n in _COMMANDS if _retired(_load(n))])
def test_no_completion_script_offers_a_retired_option(name: str, shell: str) -> None:
    offered = _completion_lines(shell, name)
    flag = "-l " if shell == "fish" else "--"
    assert f"{flag}plan-from" in offered
    assert [o for o in sorted(_retired(_load(name)))
            if re.search(rf"{flag}{re.escape(o[2:])}(?![\w-])", offered)] == []
