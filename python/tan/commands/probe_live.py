# SPDX-License-Identifier: Apache-2.0
"""The state of the core around a `tan probe` read without a halt (tan-cli#1755).
`tan.core.probe_live` decides; this module takes the samples out of a session and reports them."""
from __future__ import annotations

from typing import Any

from tan.core import dhcsr
from tan.core import jlink_session as js
from tan.core import probe_live as live
from tan.core.jlink_crash import last_start
from tan.core.ram_run import ap_verdict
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


def core_to_name(run: Any, res: js.SessionResult) -> str | None:
    """The `--core` for a command with `--halt`: the user's, else the core that J-Link attached to.
    `None` when J-Link does not show which one that is."""
    return run.core or {"he": "m55_he", "hp": "m55_hp"}.get(ap_verdict(res.facts.attached))


def read_doubt(run: Any, res: js.SessionResult, address: int, words: int) -> list[Issue]:
    """The warning of `tan probe read`, if any."""
    if live.shows_dhcsr(address, words):
        return []
    doubt = look(run, "read", res)
    command = live.dump_command(address, 4 * words, core_to_name(run, res))
    return [] if doubt is None else [
        Issue("probe.read-unreliable", "warning", live.read_warning(doubt, command))]
