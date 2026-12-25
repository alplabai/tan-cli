# SPDX-License-Identifier: Apache-2.0
"""When a Flow D entry (`alif_mram_jlink`) writes, and when it only shows what it would do
(tan-cli#1712). Pure.

`tan flash` writes without `--confirm`. Two cases still need a yes, which `--confirm`,
`ALP_FLASH_FORCE=1` or `flash_args.confirm: true` gives:

* The project has `flash_args.confirm` with another value than `true`. tan never writes this key into
  a manifest, so a person did, and an empty value counts as `false`.
* There is no `flash_args.expect_dpidr` to compare the chip with before the write. On an Ensemble E8
  tan knows the ID (`with_known_id`), so this is only about other chips."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from tan.core.flash_plan import (
    FLOW_D_METHOD, FlashPlanError, FlashTarget, confirm_gate_note, fa_bool_checked, fa_str_checked,
    select_flash_method,
)
from tan.core.jlink_output import same_id
from tan.core.probe_plan import AEN_DPIDR, DEFAULT_DEVICE

E8_ID = f"0x{AEN_DPIDR:08X}"
NO_CHIP_ID = (
    "the project has no flash_args.expect_dpidr, so tan cannot check which chip is connected "
    "(`tan probe identify` shows the ID of a connected board)")


def with_known_id(target: FlashTarget) -> FlashTarget:
    """`target` of an Ensemble E8 with the keys of the chip ID check. Before the slices are merged:
    those that differ in one of these keys would become two boot lists."""
    args = target.flash_args
    if select_flash_method(target) != FLOW_D_METHOD or not isinstance(args, dict):
        return target
    args = {"expect_dpidr": E8_ID, "jlink_device": DEFAULT_DEVICE, **args}
    if args["expect_dpidr"] == AEN_DPIDR or str(args["expect_dpidr"]).lower() == E8_ID.lower():
        args["expect_dpidr"] = E8_ID  # one spelling
    return replace(target, flash_args=args)


def refuse_another_id(flash_args: Any) -> None:
    """For an Ensemble E8, after the form of the ID was checked."""
    said = fa_str_checked(flash_args, "expect_dpidr", True)
    if said is not None and not same_id(said, E8_ID):
        raise FlashPlanError(
            f"flash_args.expect_dpidr is {said}, but this project is for an Ensemble E8, which has "
            f"the ID {E8_ID}. Remove the key, or build the project for the right module.")


def writes(flash_args: Any, forced: bool) -> bool:
    """`forced`: `--confirm` or `ALP_FLASH_FORCE=1`. Raises `FlashPlanError` for a `confirm` that is
    not a boolean."""
    said = fa_bool_checked(flash_args, "confirm")
    if forced or said is True:
        return True
    keys = flash_args if isinstance(flash_args, dict) else {}
    return "confirm" not in keys and "expect_dpidr" in keys


def not_all_written(ids: Sequence[str], failed: bool = False) -> str:
    """For a run that only planned the entries in `ids` and wrote, or tried to write, others."""
    said = (f"tan did not write {', '.join(ids)}, because "
            f"{'they need' if len(ids) > 1 else 'it needs'} `--confirm`.")
    if failed:
        return f"{said} First solve the failure of the other entry."
    return f"{said} Run the same command again with `--confirm` to write every entry."


def why_not(flash_args: Any) -> str:
    """For the message of an entry that `writes` holds back."""
    keys = flash_args if isinstance(flash_args, dict) else {}
    return confirm_gate_note("flash_args.confirm is false" if "confirm" in keys else NO_CHIP_ID)
