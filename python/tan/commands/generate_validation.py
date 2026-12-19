# SPDX-License-Identifier: Apache-2.0
"""`tan generate`'s validator gate: judge board.yaml once, before any write
(tan-cli#1618).

alp-sdk's `scripts/alp_project.py` runs its rich validator
(`_validate_and_load`) before every board.yaml emit except the project-level
ones `main()` dispatches first -- `UNGATED_MODES` is the part of that set `tan
generate` serves. The emits that then go through `load_board_yaml` are refused
by its checks too; the two route-table emits never call it. This gate matches
both rules, and takes its engine, issue codes and messages from `tan validate`,
so one board gets one verdict.

Only an in-process run is gated here. A spawned `alp_project.py` runs the bound
SDK's own validator, which is also why `TAN_GENERATE_EXECUTOR=subprocess` is the
way out when the port and an SDK of another version disagree.

Not a verdict on the board, so never a refusal: the port crashing on this
checkout, or refusing a board against a checkout without its SoM, board or SoC
catalogue. The run continues as it did before the gate, with one warning.

Validator warnings are not reported on a run that generates: `alp_project.py`
prints none there either. `tan validate` is where they are read. A refusal lists
them beside its errors.

`judge` is the part `tan build` shares (`build/board_validation.py`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tan.envelope import Issue

#: Emits `alp_project.py` serves without running its validator.
UNGATED_MODES = frozenset({"ipc-contract-h", "os-topology"})

#: Emits it validates but renders without `load_board_yaml`.
ROUTE_TABLE_MODES = frozenset({"carrier-netlist", "composed-route-table"})

#: What the validator looks a SKU, a `preset:` and a SoC up in. Only directories
#: every supported alp-sdk has: `metadata/camera_modules` came with v0.17.0.
CATALOGUE_DIRS = ("metadata/e1m_modules", "metadata/boards", "metadata/socs")


@dataclass(frozen=True)
class BoardGate:
    """`refusal` is non-empty when nothing may be written. `notice` is the
    warning for a board nobody could judge."""

    refusal: tuple[Issue, ...] = ()
    notice: Issue | None = None


def judge_board(board_path: Path, sdk_root: Path, engine: Mapping[str, str]) -> BoardGate:
    """The verdict for a run whose `{mode: engine}` is *engine*."""
    gated = {mode for mode, how in engine.items() if how == "in-process"} - UNGATED_MODES
    if not gated:
        return BoardGate()
    # Imported here: `generate_cmd` imports this module.
    from tan.commands.generate_cmd import EXECUTOR_ENV  # noqa: PLC0415

    return judge(
        board_path,
        sdk_root,
        load=bool(gated - ROUTE_TABLE_MODES),
        not_validated=_not_validated,
        skew={"engine_env": EXECUTOR_ENV},
    )


def judge(
    board_path: Path,
    sdk_root: Path,
    *,
    load: bool,
    not_validated: Callable[[str], Issue],
    skew: Mapping[str, str] | None,
    engine: Callable[[Path, Path, bool], tuple[str, Any]] | None = None,
) -> BoardGate:
    """The verdict itself, shared with `tan build` (tan-cli#1626). The caller
    words what is its own: the *not_validated* warning, given the cause, and the
    way to the SDK's own validator (*skew*, for `validate_cmd.skew_warning`).
    *engine* returns `(stderr, result)` and defaults to tan's port; with the
    SDK's own validator *skew* is None, as there is no port to drift."""
    # Ahead of the engine, as `tan validate` does: an undecodable file is the
    # user's to fix and would otherwise look like a crash of the port.
    try:
        board_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        return BoardGate(
            refusal=(
                Issue(
                    "validate.board-yaml-unreadable",
                    "error",
                    f"could not read board.yaml: {err}",
                ),
            )
        )

    # Imported here: `validate_cmd` imports `generate_cmd` at module scope.
    from tan.commands import validate_cmd  # noqa: PLC0415

    try:
        if engine is None:
            _status, stderr, result = validate_cmd.run_in_process_engine(
                str(board_path), sdk_root, load=load
            )
        else:
            stderr, result = engine(board_path, sdk_root, load)
    except (Exception, SystemExit) as err:  # noqa: BLE001 -- tan's fault, not the board's
        return BoardGate(notice=not_validated(f"{type(err).__name__}: {err}"))
    if result.crashed:
        last = stderr.strip().splitlines() or ["the validator printed nothing"]
        return BoardGate(notice=not_validated(last[-1]))
    if result.outcome == validate_cmd.OUTCOME_CLEAN:
        return BoardGate()
    # A checkout without these fails every SKU and `preset:` as unknown.
    missing = [d for d in CATALOGUE_DIRS if not (sdk_root / d).is_dir()]
    if missing:
        return BoardGate(notice=not_validated(f"{sdk_root / missing[0]} is missing"))

    if result.link_code is not None:
        # The planner's own refusal text, as before the gate existed.
        issues = [
            Issue(result.link_code, f.severity, f.message.removeprefix("consistency: "))
            for f in result.findings
        ]
    else:
        # Located, since `data` carries no position (tan-cli#1626).
        issues = validate_cmd.verdict_issues(
            _yaml_located(result, stderr), where=_shown(board_path)
        )
    advisory = None if skew is None else validate_cmd.skew_warning(sdk_root, **skew)
    if advisory is not None:
        issues.append(Issue("validate.sdk-validator-newer", "warning", advisory))
    return BoardGate(refusal=tuple(issues))


def _shown(board_path: Path) -> str:
    """*board_path* relative to the current directory, so a terminal or IDE can
    open `path:line:col`; absolute when there is no relative path (another
    drive)."""
    try:
        return Path(os.path.relpath(board_path)).as_posix()
    except ValueError:
        return board_path.as_posix()


#: PyYAML's own 1-based mark, as the validator prints it under `ALP-B000`.
_YAML_MARK = re.compile(r"line (\d+), column (\d+)")


def _yaml_located(result: Any, stderr: str) -> Any:
    """*result* with a YAML parse error placed where PyYAML found it. Its
    message keeps only the first line, which drops that mark."""
    mark = _YAML_MARK.search(stderr)
    if mark is None:
        return result
    line, col = int(mark.group(1)), int(mark.group(2))
    return replace(
        result,
        findings=tuple(
            replace(f, line=line, col=col) if f.alp_code == "ALP-B000" and not f.line else f
            for f in result.findings
        ),
    )


def _not_validated(cause: str) -> Issue:
    return Issue(
        "generate.board-not-validated",
        "warning",
        "board.yaml was not validated before generating: tan's built-in validator "
        "could not read this alp-sdk. This is not a verdict on board.yaml. "
        f"Underlying error: {cause}",
    )
