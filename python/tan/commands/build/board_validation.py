# SPDX-License-Identifier: Apache-2.0
"""The validator gate in front of `tan build`'s planner (tan-cli#1626).

Planning a board.yaml runs `load_board_yaml`, which is only the second half of
`tan validate`: a board the diagnostics half refuses used to build. This asks
`tan generate`'s gate for both halves, so the three commands give one verdict.

alp-sdk has no equivalent to match: `alp_orchestrate --emit build-plan` runs
`load_board_yaml` alone and `west alp-build` is retired, so nothing else on the
build path refuses such a board.

`TAN_VALIDATE_ENGINE=subprocess` picks the engine here as it does for
`tan validate`: the SDK's own `validate_board_yaml.py`. That is the way past a
refusal tan's port makes and the bound SDK would not.

`--plan-from` and `--board` runs never get here: neither plans a board.yaml.
"""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from tan.commands.generate_validation import BoardGate, judge
from tan.envelope import Issue


def judge_board_for_build(board_path: Path, sdk_root: Path) -> BoardGate:
    # No file is no verdict: the planner's own refusal for that stays.
    if not board_path.exists():
        return BoardGate()
    # Imported here: heavy, and `validate_cmd` imports the command modules.
    from tan.commands.validate_cmd import (  # noqa: PLC0415
        VALIDATE_ENGINE_ENV,
        subprocess_engine_requested,
    )

    own = subprocess_engine_requested()
    return judge(
        board_path,
        sdk_root,
        load=True,
        not_validated=_not_validated,
        skew=None if own else {"engine_env": VALIDATE_ENGINE_ENV, "run": "run `tan build`"},
        engine=_sdk_validator if own else None,
    )


def _sdk_validator(board_path: Path, sdk_root: Path, _load: bool) -> tuple[str, Any]:
    """`(stderr, result)` from the SDK's own validator, spawned as `tan validate`
    spawns it. Raises when it cannot run; a crash or timeout is no verdict."""
    from tan.commands import validate_cmd  # noqa: PLC0415
    from tan.commands.doctor_cmd import resolve_manifest_python_floor  # noqa: PLC0415
    from tan.commands.generate_cmd import _python_too_old  # noqa: PLC0415
    from tan.core.sdk_discovery import _planner_python_resolution  # noqa: PLC0415
    from tan.core.subprocess_env import spawn_env  # noqa: PLC0415

    script = sdk_root.joinpath(*validate_cmd.VALIDATOR_SCRIPT)
    if not script.is_file():
        raise FileNotFoundError(f"{script} is missing")
    python, _venv = _planner_python_resolution(str(board_path.parent), str(sdk_root))
    floor, _source = resolve_manifest_python_floor(str(sdk_root))
    if (too_old := _python_too_old(python, floor)) is not None:
        raise RuntimeError(too_old)
    out = subprocess.run(  # noqa: S603
        [python, str(script), "--input", str(board_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=validate_cmd.VALIDATOR_TIMEOUT_S,
        env=spawn_env(),
        check=False,
    )
    result = validate_cmd.analyze_validator_output(out.returncode, out.stderr)
    if result.outcome == validate_cmd.OUTCOME_FAILED:
        result = replace(result, crashed=True)
    return out.stderr, _without_the_itcm_refusal(result, validate_cmd.OUTCOME_CLEAN)


#: What the SDK's loader says of EVERY `diagnostics.link` board: only tan's
#: planner implements it (ADR-0026). Its last check, so nothing else failed.
_SDK_ITCM_REFUSAL = "consistency: diagnostics.link: itcm is implemented by `tan build` only"


def _without_the_itcm_refusal(result: Any, clean: str) -> Any:
    """*result* minus that refusal, which is about the SDK's planner, not the
    board: tan's planner then judges the link under its `build.link-itcm-*`."""
    errors = [f for f in result.findings if f.severity == "error"]
    if len(errors) != 1 or not errors[0].message.startswith(_SDK_ITCM_REFUSAL):
        return result
    return replace(result, outcome=clean, findings=())


def _not_validated(cause: str) -> Issue:
    # Not "not a verdict": a later step (planning included) may still fail.
    return Issue(
        "build.board-not-validated",
        "warning",
        "board.yaml was not checked by the validator before building, because "
        "the validator could not run on this alp-sdk; any error reported with "
        "this one comes from a later step, not from the validator. Underlying "
        f"error: {cause}",
    )
