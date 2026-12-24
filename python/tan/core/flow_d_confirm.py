# SPDX-License-Identifier: Apache-2.0
"""When a Flow D entry (`alif_mram_jlink`) writes, and when it only shows what it would do
(tan-cli#1712). Pure.

`tan flash` writes without `--confirm`. Two cases still need a yes, which `--confirm`,
`ALP_FLASH_FORCE=1` or `flash_args.confirm: true` gives:

* The project has `flash_args.confirm` with another value than `true`. tan never writes this key into
  a manifest, so a person did, and an empty value counts as `false`.
* The project has no `flash_args.expect_dpidr`. Then tan has no chip ID to compare the board with
  before the write. alp-sdk gives one for every chip whose ID was measured."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tan.core.flash_plan import confirm_gate_note, fa_bool_checked

NO_CHIP_ID = (
    "the project has no flash_args.expect_dpidr, so tan cannot check which chip is connected")


def writes(flash_args: Any, forced: bool) -> bool:
    """`forced`: `--confirm` or `ALP_FLASH_FORCE=1`. Raises `FlashPlanError` for a `confirm` that is
    not a boolean."""
    said = fa_bool_checked(flash_args, "confirm")
    if forced or said is True:
        return True
    keys = flash_args if isinstance(flash_args, dict) else {}
    return "confirm" not in keys and "expect_dpidr" in keys


def not_all_written(ids: Sequence[str]) -> str:
    """The last line of a run that wrote some entries and only planned the ones in `ids`."""
    return (f"flash: tan did not write {', '.join(ids)}, because {'they need' if len(ids) > 1 else 'it needs'} "
            "`--confirm`. Run the same command again with `--confirm` to write every entry.")


def why_not(flash_args: Any) -> str:
    """For the message of an entry that `writes` holds back."""
    keys = flash_args if isinstance(flash_args, dict) else {}
    return confirm_gate_note("flash_args.confirm is false" if "confirm" in keys else NO_CHIP_ID)
