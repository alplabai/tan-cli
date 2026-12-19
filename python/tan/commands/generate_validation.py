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
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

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
    from tan.commands.generate_cmd import EXECUTOR_ENV  # noqa: PLC0415

    try:
        _status, stderr, result = validate_cmd.run_in_process_engine(
            str(board_path), sdk_root, load=bool(gated - ROUTE_TABLE_MODES)
        )
    except (Exception, SystemExit) as err:  # noqa: BLE001 -- tan's fault, not the board's
        return BoardGate(notice=_not_validated(f"{type(err).__name__}: {err}"))
    if result.crashed:
        return BoardGate(notice=_not_validated(stderr.strip().splitlines()[-1]))
    if result.outcome == validate_cmd.OUTCOME_CLEAN:
        return BoardGate()
    # A checkout without these fails every SKU and `preset:` as unknown.
    missing = [d for d in CATALOGUE_DIRS if not (sdk_root / d).is_dir()]
    if missing:
        return BoardGate(notice=_not_validated(f"{sdk_root / missing[0]} is missing"))

    if result.link_code is not None:
        issues = [Issue(result.link_code, f.severity, f.message) for f in result.findings]
    else:
        issues = validate_cmd.verdict_issues(result)
    skew = validate_cmd.skew_warning(sdk_root, EXECUTOR_ENV)
    if skew is not None:
        issues.append(Issue("validate.sdk-validator-newer", "warning", skew))
    return BoardGate(refusal=tuple(issues))


def _not_validated(cause: str) -> Issue:
    return Issue(
        "generate.board-not-validated",
        "warning",
        "board.yaml was not validated before generating: tan's built-in validator "
        "could not read this alp-sdk. This is not a verdict on board.yaml. "
        f"Underlying error: {cause}",
    )
