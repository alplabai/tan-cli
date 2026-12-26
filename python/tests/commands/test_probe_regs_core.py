# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1756: `tan probe regs` returns no registers of the other M55. The harness is that of
`test_probe_regs.py`: no manifest, so the sizes are those measured on an E8."""
from __future__ import annotations

import os

import pytest

from tan.core import core_proof
from tests.commands import test_probe_regs as regs
from tests.commands.test_probe_command import codes, env  # noqa: F401 -- `env` fixture

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")


def _run(env, monkeypatch, word, **kw):  # noqa: F811
    if word is not None:
        monkeypatch.setitem(regs.SCB, core_proof.DTCMCR, (word,))
    jl = regs.RegsJlink(monkeypatch, **kw)
    return jl, *regs._regs(env)


def test_the_he_without_a_manifest_is_proven_by_its_size(env, monkeypatch):  # noqa: F811
    jl, rc, data, issues, _l = _run(env, monkeypatch, 0x49)
    assert rc == 0 and issues == [] and "PC" in data["regs"]["core"]
    assert data["attached"]["regs"]["coreProof"] == {
        "state": "proven", "core": "m55_he", "expectedCore": "m55_he", "dtcmcr": "0x00000049",
        "dtcmKb": 256}
    assert "coreProof" not in data["attached"]["state"]  # that session does not halt
    assert len(jl.scripts) == 3
    lines = jl.scripts[-1].splitlines()
    assert lines[-4:] == [core_proof.READ_LINE, "go", "mem32 0xE000EDF0, 0x1", "exit"]
    assert core_proof.READ_LINE not in jl.scripts[1]


@pytest.mark.parametrize("after_go", [regs.RUNNING, regs.HALTED])
def test_the_registers_of_the_hp_are_not_returned(env, monkeypatch, after_go):  # noqa: F811
    _jl, rc, data, issues, _l = _run(env, monkeypatch, 0x59, after_go=after_go)
    assert rc == 1 and "regs" not in data
    more = [] if after_go == regs.RUNNING else ["probe.resume-unconfirmed"]
    assert codes(issues) == ["probe.core-mismatch", *more]
    assert issues[0].message.startswith(
        "the halted core is the M55-HP and not the M55-HE (its DTCM has 1024 KB, and that of the "
        "M55-HE has 256 KB), so tan returns no registers. Check that --core and the project are for "
        "the connected module; no system manifest was found")


@pytest.mark.parametrize("word", [None, 0, 0xFFFFFFFF, 0x51])
def test_without_a_proof_the_registers_are_returned_as_before(env, monkeypatch, word):  # noqa: F811
    _jl, rc, data, issues, _l = _run(env, monkeypatch, word)
    assert rc == 0 and issues == [] and data["regs"]["missing"] == []
    assert data["attached"]["regs"]["coreProof"]["state"] == "not-proven"


def test_a_core_that_did_not_halt_is_not_judged_by_its_size(env, monkeypatch):  # noqa: F811
    _jl, rc, data, issues, _l = _run(
        env, monkeypatch, 0x59, halt_marker="WARNING: CPU could not be halted",
        after_halt=regs.RUNNING)
    assert rc == 1 and codes(issues) == ["probe.halt-failed"]
    assert data["attached"]["regs"]["coreProof"]["dtcmcr"] is None
