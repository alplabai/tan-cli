# SPDX-License-Identifier: Apache-2.0
"""The state of the core around a `tan probe` read without a halt (tan-cli#1755).
`tan.core.probe_live` decides; this module takes the samples out of a session and reports them."""
from __future__ import annotations

from typing import Any

from tan.core import dhcsr
from tan.core import jlink_session as js
from tan.core import probe_live as live
from tan.core.jlink_crash import last_start
from tan.core.probe_regs import cpuid_refusal
from tan.core.ram_run import M55_CPUID, ap_verdict
from tan.envelope import Issue


def transcript(res: js.SessionResult) -> str:
    out = res.outputs[-1]
    return last_start(out.stdout, out.stderr)


def look(run: Any, label: str, res: js.SessionResult) -> live.Doubt | None:
    """Why the words of the session `label` can be wrong. Fills `data.coreState`."""
    samples = dhcsr.samples(transcript(res))
    doubt = live.judge(samples)
    run.report.setdefault("coreState", {})[label] = {
        "dhcsr": [f"0x{v:08X}" for v in samples], "reliable": doubt is None}
    return doubt


def halt_option(run: Any, res: js.SessionResult, *, short: bool = False) -> str | None:
    """`--halt` with the `--core` it needs, or `None` when J-Link is not attached to an M55-HE or
    M55-HP: tan halts no other core. `short`: without a `--core` that the user gave already."""
    found = res.facts.attached or {}
    core = {"he": "m55_he", "hp": "m55_hp"}.get(ap_verdict(found))
    if core is None or cpuid_refusal(found.get("cpuid"), M55_CPUID):
        return None
    return "--halt" if short and run.core else f"--halt --core {core}"


def read_doubt(run: Any, res: js.SessionResult, address: int, words: int) -> list[Issue]:
    """The warning of `tan probe read`, if any."""
    if live.shows_dhcsr(address, words):
        return []
    doubt = look(run, "read", res)
    if doubt is None:
        return []
    command = live.dump_command(address, 4 * words, halt_option(run, res))
    return [Issue("probe.read-unreliable", "warning", live.read_warning(doubt, command))]
