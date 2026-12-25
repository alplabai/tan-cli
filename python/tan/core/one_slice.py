# SPDX-License-Identifier: Apache-2.0
"""The one slice of `tan flash --ram` and `tan flash --raw` (tan-cli#1693). Pure.

Without `--core`, `--ram` takes the slice of the core that tan can RAM-run (`ram_run.runs_in_ram`), and
never guesses between two."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from tan.core.flash_plan import SLICE, Manifest, Slice, TargetPlan
from tan.core.ram_run import core_refusal, runs_in_ram

#: `app` in the manifest for a core that has no program of the user: alp-sdk's own for an M core and
#: for Linux (`STOCK_SHIM_APP` and `STOCK_IMAGE_APP` of the planner).
STOCK_PROGRAM, STOCK_IMAGE = "alp-stock-shim", "alp-image-edge"


@dataclass(frozen=True)
class Picked:
    """`core`: the slice that a `--ram` run without `--core` takes. `refusal`: why it takes none.
    Neither: the plan of all slices decides (`narrow`). `line`: for the user, before the load."""

    core: str | None = None
    refusal: str | None = None
    line: str | None = None
    data: dict[str, Any] | None = None


def _own(row: Slice) -> bool:
    return bool(row.app) and row.app not in (STOCK_PROGRAM, STOCK_IMAGE) and row.os != "off"


def pick(manifest: Manifest, core: str | None, helper: str | None) -> Picked:
    """For `--ram`. `data` is `data.ramSlice` of the JSON output."""
    rows = [s for s in manifest.slices if s.core_id and s.os != "off" and runs_in_ram(s.core_id)]
    if core is not None or helper is not None or not rows:
        return Picked(core)
    if len(rows) > 1:
        return Picked(refusal=_pick_one([s.core_id for s in rows]))
    row, stock = rows[0], rows[0].app == STOCK_PROGRAM
    if stock and (own := [s.core_id for s in manifest.slices if _own(s)]):
        return Picked(refusal=(
            f"{row.core_id} is the only core that tan can RAM-run, but it has only alp-sdk's stock "
            f"program; your own program is on {', '.join(own)}. Set `app:` of `cores.{row.core_id}` in "
            f"board.yaml to your program and build again, or add --core {row.core_id} to run the stock "
            "program."))
    others = [s.core_id for s in manifest.slices if s is not row and s.core_id]
    others += [h.name for h in manifest.helper_mcus if h.name]
    program = "alp-sdk's stock program" if stock else f"app {row.app}" if row.app else (
        "tan cannot tell whose program it is, because the build does not name its app")
    return Picked(
        row.core_id,
        line=(f"flash: --ram takes {row.core_id}, the only core that tan can RAM-run: {program}, "
              f"{row.output_artefact or 'no image'}."
              + (f" Left alone: {', '.join(others)}." if others else "")),
        data={"core": row.core_id, "app": row.app, "artefact": row.output_artefact,
              "stockProgram": stock, "leftAlone": others})


def _pick_one(matched: Sequence[str]) -> str:
    named = f": {', '.join(matched)}" if matched else ""
    return ("tan flash --ram RAM-runs exactly one slice: pick it with --core <id> (and no --helper); "
            f"{len(matched)} slice(s) matched{named}.")


def narrow(plan: TargetPlan) -> TargetPlan:
    """Without the helper MCUs: `--ram` and `--raw` never touch one."""
    return replace(plan, targets=tuple(t for t in plan.targets if t.kind == SLICE))


def ram_refusal(
    manifest: Manifest, plan: TargetPlan, core: str | None, helper: str | None,
) -> str | None:
    """`core`: also the one that `pick` took."""
    if helper is None and len(plan.targets) == 1:
        return None
    if helper is not None or (core is not None and plan.targets):
        return _pick_one([t.id for t in plan.targets])
    row = next((s for s in manifest.slices if s.core_id == core), None) if core else None
    if row is None:  # `pick` found no slice for a core that tan can RAM-run
        there = ", ".join(s.core_id for s in manifest.slices if s.core_id and s.os != "off") or "none"
        return (f"The build has no program for {core or 'the M55 HE core, the only one that tan can RAM-run'}"
                f" (it has: {there}). Give that core your program in board.yaml and build it first "
                "(`tan build`).")
    if row.os == "off":
        return (f"{core} is switched off in board.yaml (`os: \"off\"`), so it has no program. Remove that "
                "line and build it first (`tan build`).")
    if why := " ".join((*plan.refused, *plan.refused_skipped)):
        # The planner's text for a skipped slice says that the same build here skips it again.
        first = "" if plan.refused_skipped else "Build it first (`tan build`). "
        return (f"{core} has the build status '{row.status}', so there is no program that tan can load. "
                f"{first}{why}")
    return (f"The `boot_order` of this build does not name {core}, so tan does not load its program. Add "
            f"{core} to `boot_order` in alp-sdk's metadata/e1m_modules/{manifest.sku or '<SKU>'}.yaml and "
            "build again (`tan build`).")


def unsupported(plan: TargetPlan, core: str | None, helper: str | None) -> str | None:
    """`--ram --core` with a core that tan cannot RAM-run and that has no built program: no build of it
    can help. With a built one, `flash_ram` says the same."""
    return core_refusal(core) if core is not None and helper is None and not plan.targets else None


def raw_refusal(plan: TargetPlan, helper: str | None) -> str | None:
    if helper is None and len(plan.targets) == 1:
        return None
    return ("tan flash --raw writes through exactly one slice's J-Link part profile: pick it with "
            f"--core <id> (and no --helper); {len(plan.targets)} slice(s) matched.")
