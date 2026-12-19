# SPDX-License-Identifier: Apache-2.0
"""The validator gate in front of `tan build`'s planner (tan-cli#1626).

Planning a board.yaml runs `load_board_yaml`, which is only the second half of
`tan validate`: a board the diagnostics half refuses used to build. This asks
`tan generate`'s gate for both halves, so the three commands give one verdict.

alp-sdk has no equivalent to match: `alp_orchestrate --emit build-plan` runs
`load_board_yaml` alone and `west alp-build` is retired, so nothing else on the
build path refuses such a board.

`--plan-from` and `--board` runs never get here: neither plans a board.yaml.
"""

from __future__ import annotations

from pathlib import Path

from tan.commands.generate_validation import BoardGate, judge
from tan.envelope import Issue


def judge_board_for_build(board_path: Path, sdk_root: Path) -> BoardGate:
    # No file is no verdict: the planner's own refusal for that stays.
    if not board_path.exists():
        return BoardGate()
    from tan.commands.validate_cmd import VALIDATE_ENGINE_ENV  # noqa: PLC0415 -- heavy

    return judge(
        board_path,
        sdk_root,
        load=True,
        not_validated=_not_validated,
        # `tan build` always plans in-process, so it has no engine switch itself.
        skew={"engine_env": VALIDATE_ENGINE_ENV, "run": "run `tan validate`"},
    )


def _not_validated(cause: str) -> Issue:
    return Issue(
        "build.board-not-validated",
        "warning",
        "board.yaml was not validated before building: tan's built-in validator "
        "could not read this alp-sdk. This is not a verdict on board.yaml. "
        f"Underlying error: {cause}",
    )
