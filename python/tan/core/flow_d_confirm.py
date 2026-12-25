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

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from itertools import combinations
from typing import Any

from tan.core.flash_plan import (
    _BOARD_KEYS, FLOW_D_METHOD, SLICE, FlashPlanError, FlashTarget, confirm_gate_note, confirm_remedy,
    fa_bool_checked, fa_str_checked, flash_args_has_tbd, select_flash_method,
    validate_flow_d_preflight_args,
)
from tan.core.jlink_output import same_id
from tan.core.jlink_probe import canon_serial
from tan.core.probe_plan import AEN_DPIDR, DEFAULT_DEVICE

E8_ID = f"0x{AEN_DPIDR:08X}"
NO_CHIP_ID = (
    "the project has no flash_args.expect_dpidr, so tan cannot check which chip is connected. Set "
    "flash_args.expect_dpidr and flash_args.jlink_device (`tan probe identify` shows the ID of a "
    "connected board)")
#: A slice with one of these brings its own boot list.
_OWN_PACKAGE = ("atoc", "atoc_map", "atoc_address")
#: For two boards and a probe from the command line.
_ONE_OF_TWO = "Choose one of them with `--core`, or leave out `--probe-serial` and `--probe-usb-path`."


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


def with_sdk_id(flash_args: dict[str, Any], known: Any, sku: Any) -> dict[str, Any]:
    """`flash_args` of `--raw`, with the keys of the chip ID check. `known`: `debug.expect_dpidr` of
    the SKU in the SDK. Without a readable one the project decides, as for a chip that tan does not
    know. Raises `FlashPlanError` for a key without a usable value, and when the project names
    another chip than the SDK."""
    sure = isinstance(known, str) and re.fullmatch(r"0x[0-9A-Fa-f]{8}", known)
    if sure:
        flash_args = {"expect_dpidr": known, "jlink_device": DEFAULT_DEVICE, **flash_args}
    validate_flow_d_preflight_args(flash_args)
    said = fa_str_checked(flash_args, "expect_dpidr", True)
    if not sure or said is None:
        return flash_args
    if not same_id(said, known):
        raise FlashPlanError(
            f"flash_args.expect_dpidr is {said}, but this project is for {sku}, whose chip has the ID "
            f"{known} in the SDK. Remove the key, or use the project of the right module.")
    return {**flash_args, "expect_dpidr": known}  # one spelling


def writes(flash_args: Any, forced: bool) -> bool:
    """`forced`: `--confirm` or `ALP_FLASH_FORCE=1`. Raises `FlashPlanError` for a `confirm` that is
    not a boolean."""
    said = fa_bool_checked(flash_args, "confirm")
    if forced or said is True:
        return True
    keys = flash_args if isinstance(flash_args, dict) else {}
    return "confirm" not in keys and "expect_dpidr" in keys


def _pairs(targets: Sequence[FlashTarget], one_probe: bool) -> list[tuple[FlashTarget, FlashTarget]]:
    """The Flow D slices that go to one board in more than one write. Only two different
    `jlink_serial` mean two boards, and not when the command line chose the probe."""
    ours = [t for t in targets if t.kind == SLICE and select_flash_method(t) == FLOW_D_METHOD
            and isinstance(t.flash_args, dict) and not flash_args_has_tbd(t.flash_args)]
    return [(a, b) for a, b in combinations(ours, 2) if one_probe or not _two_serials(a, b)]


def _serial(target: FlashTarget) -> str:
    return canon_serial(str(target.flash_args.get("jlink_serial") or ""))


def _two_serials(a: FlashTarget, b: FlashTarget) -> bool:
    return len({_serial(a), _serial(b)} - {""}) == 2


def split_lists(targets: Sequence[FlashTarget], one_probe: bool) -> dict[str, str]:
    """`{slice: refusal}` for slices of one board that tan cannot put into one boot list. Each write
    replaces the whole list, so the later one would drop the program of the earlier one. Slices that
    all bring a package of their own are left alone: tan does not know what is meant to be in it."""
    said: dict[str, str] = {}
    for pair in _pairs(targets, one_probe):
        a, b = (t.flash_args for t in pair)
        own = sorted({k for t in (a, b) for k in _OWN_PACKAGE if t.get(k) is not None})
        differ = [f"flash_args.{k} ({' vs '.join(repr(t[k]) if k in t else 'not set' for t in (a, b))})"
                  for k in _BOARD_KEYS if a.get(k) != b.get(k)
                  and (k != "jlink_serial" or _serial(pair[0]) != _serial(pair[1]))]
        if all(any(t.get(k) is not None for k in _OWN_PACKAGE) for t in (a, b)) or not (own or differ):
            continue
        todo = [f"Make this the same in both: {', '.join(differ)}."] if differ else []
        todo += [f"Remove flash_args.{', '.join(own)}, so that tan signs both."] if own else []
        names = f"{pair[0].id} and {pair[1].id}"
        text = (f"{names} are for one board, but tan cannot put them into one boot list, and the later "
                f"list would replace the earlier one. {' '.join(todo)}")
        if _two_serials(*pair):
            text = (f"{names} have different flash_args.jlink_serial, but this run writes both to one "
                    f"board, and the later boot list would replace the earlier one. {_ONE_OF_TWO}")
        for one in pair:
            said.setdefault(one.id, text)
    return said


def refuse_split(said: Mapping[str, str], entry_id: str) -> None:
    if entry_id in said:
        raise FlashPlanError(said[entry_id])


def not_all_written(rows: Sequence[Mapping[str, Any]], targets: Sequence[FlashTarget] = (),
                    one_probe: bool = False) -> str:
    """For a run that only planned some of its entries (`rows`) and wrote, or tried to write, others."""
    planned = [r["id"] for r in rows if r["status"] == "planned"]
    tried = {r["id"] for r in rows if r["status"] in ("ok", "failed")}
    held = {}  # `--confirm` would replace the boot list that this run wrote
    for a, b in _pairs(targets, one_probe):
        for one, other in ((a, b), (b, a)):
            if one.id in planned and other.id in tried:
                held[one.id] = (
                    f"{one.id} and {other.id} have different flash_args.jlink_serial, but this run "
                    f"writes to one board. {_ONE_OF_TWO}" if _two_serials(a, b) else
                    f"{one.id} and {other.id} must go into one boot list, or the later one replaces the "
                    "earlier. Give both the same flash_args.expect_dpidr, jlink_device and confirm, and "
                    "no package of their own (flash_args.atoc).")
    said = [f"tan did not write {one}. Do not add `--confirm` for it: {why}" for one, why in held.items()]
    rest = [one for one in planned if one not in held]
    if rest:
        said.append(f"tan did not write {', '.join(rest)}, because "
                    f"{'they need' if len(rest) > 1 else 'it needs'} `--confirm`.")
    if any(r["status"] == "failed" for r in rows):
        said.insert(0 if held else len(said), "First solve the failure of the other entry.")
    elif not held:
        said.append("Run the same command again with `--confirm` to write every entry.")
    return " ".join(said)


def why_not(flash_args: Any) -> str:
    """For the message of an entry that `writes` holds back."""
    if isinstance(flash_args, dict) and "confirm" in flash_args:
        return confirm_gate_note("flash_args.confirm is false")
    return f"{NO_CHIP_ID}. Or, {confirm_remedy('write without this check')}"
