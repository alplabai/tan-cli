# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1670: `tan probe dump ADDR LENGTH --out FILE`.

No hardware: the stub J-Link of `test_probe_command.py`, which here also writes the file a
`savebin` names."""
from __future__ import annotations

import hashlib
import json
import os

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, jlink_runner, probe_dump
from tan.commands.jlink_runner import Spawned
from tan.core import probe_dump as pd
from tan.core import probe_plan as pp
from tan.core.ram_run import KEEP_HALTED
from tan.core.raw_write import RawSpec, parse_raw, validate_ranges
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    ALLOWED, HEALTHY, LOCKUP, RESTARTED, FakeJlink, _manifest, _run, assert_inhibit_order, codes, env,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

SECTOR = 0x4000


class DumpJlink(FakeJlink):
    """`short`: bytes missing from the file; `None` writes no file. `rc` / `extra`: how the
    `savebin` session ends and what else it prints. `said`: J-Link's word for the `savebin`."""

    def __init__(self, monkeypatch, *, short=0, rc=0, extra="", said="O.K.", **kw):
        super().__init__(monkeypatch, **kw)
        self.short, self.rc, self.extra, self.said = short, rc, extra, said
        self.timeouts: list[float] = []
        self.staged: list[str] = []

    def _spawn(self, argv, script, timeout, exe, **kw):
        out = super()._spawn(argv, script, timeout, exe, **kw)
        lines = [ln.split() for ln in script.splitlines() if ln.startswith("savebin ")]
        if not lines:
            return out
        [(_verb, path, address, size)] = lines
        self.timeouts.append(timeout)
        self.staged.append(path)
        if self.short is not None:
            with open(path, "wb") as fh:
                fh.write(content(int(address, 16), int(size, 16))[: int(size, 16) - self.short])
        done = (f"J-Link>savebin {path} {address} {size}\nReading {int(size, 16)} bytes from addr "
                f"0x{int(address, 16):08X} into file...{self.said}\n")
        return Spawned(stdout=self.extra + done + out.stdout, returncode=self.rc)


def content(address, size):
    return bytes((address // 0x100 + i * 7) & 0xFF for i in range(size))


def _dump(env, address="0x80010000", length=hex(SECTOR), out=None, **kw):
    return _run(env, "dump", address, length, out=str(out or env / "slot0.bin"), **kw)


def _files(env):
    return sorted(p.name for p in env.iterdir() if p.is_file())


def test_a_dump_writes_the_region_and_reports_its_hash(env, monkeypatch):
    jl = DumpJlink(monkeypatch)
    rc, data, issues, lines = _dump(env, core="m55_he", build_root=_manifest(env))
    assert rc == 0 and issues == [], issues
    want = content(0x80010000, SECTOR)
    assert (env / "slot0.bin").read_bytes() == want
    assert data["dump"] == {
        "address": "0x80010000", "length": SECTOR, "path": str(env / "slot0.bin"),
        "sha256": hashlib.sha256(want).hexdigest(),
    }
    assert data["writes"] is False and data["dump"]["sha256"] in lines[0]
    assert _files(env) == ["slot0.bin"] and not os.path.exists(os.path.dirname(jl.staged[0]))


def test_the_dump_script_only_reads(env, monkeypatch):
    jl = DumpJlink(monkeypatch)
    _dump(env, core="m55_he")  # no manifest: the core-name pin
    dp, script = jl.probe_scripts()
    assert "SWDReadDP" in dp and "connect" not in dp.split()  # the DP gate of `probe read`
    assert_inhibit_order(script)
    read = "mem32 0xE000EDF0, 0x1"
    assert script.splitlines()[-6:] == [
        "connect", KEEP_HALTED, read, f"savebin {jl.staged[0]} 0x80010000 0x4000", read, "exit"]
    assert set(pp.script_verbs(script)) <= ALLOWED | {"savebin"}
    [argv] = [a for a, s in zip(jl.argvs, jl.scripts) if "savebin" in s]
    assert argv[-3:] == ["-ExitOnError", "1", "-CommanderScript"]


def test_the_file_is_one_flash_raw_accepts(env, monkeypatch):
    DumpJlink(monkeypatch)
    _rc, data, _i, _l = _dump(env, out=env / "with space.bin")
    spec = parse_raw(f"{data['dump']['path']}@{data['dump']['address']}")
    size = os.path.getsize(spec.path)
    validate_ranges([RawSpec(spec.path, spec.address, size)], 0x580000, 0x80000000)


# ── nothing is left behind by a failed dump ─────────────────────────────────


@pytest.mark.parametrize("jlink,text", [
    ({"short": 100}, "only 16284 bytes instead of 16384"),
    ({"short": None}, "no file instead of 16384"),
    ({"rc": 1}, ""),
    ({"rc": 1, "short": 100}, ""),
    ({"extra": "Could not read memory.\n"}, "could not read the memory"),  # exit 0, full file
    ({"said": "A new error."}, "did not confirm that it read the whole region"),
    ({"said": ""}, "did not confirm that it read the whole region"),
])
@pytest.mark.parametrize("existing", [False, True])
def test_a_failed_read_leaves_no_partial_file(env, monkeypatch, jlink, text, existing):
    jl = DumpJlink(monkeypatch, **jlink)
    if existing:
        (env / "slot0.bin").write_bytes(b"backup")
    rc, data, issues, _ = _dump(env, force=existing)
    assert rc == 1 and codes(issues) == ["probe.read-failed"] and "dump" not in data
    assert text in issues[0].message and "was not written" in issues[0].message
    assert issues[0].message.endswith(pp.PORT_MAY_BE_STUCK)  # the core was attached (tan-cli#1749)
    assert _files(env) == (["slot0.bin"] if existing else [])
    if existing:
        assert (env / "slot0.bin").read_bytes() == b"backup"
    assert not os.path.exists(os.path.dirname(jl.staged[0]))


@pytest.mark.parametrize("jlink,core,code", [
    ({"dpidr": "0x0BE12477"}, "m55_he", "probe.dpidr-mismatch"),
    ({"ap": "hp"}, "m55_he", "probe.core-mismatch"),
])
def test_another_board_or_core_writes_no_file(env, monkeypatch, jlink, core, code):
    DumpJlink(monkeypatch, **jlink)
    rc, _d, issues, _ = _dump(env, core=core, build_root=_manifest(env))
    assert rc == 1 and codes(issues) == [code] and _files(env) == []


def test_a_wrong_board_is_never_attached_by_a_core_name_pin(env, monkeypatch):
    jl = DumpJlink(monkeypatch, dpidr="0x0BE12477")
    rc, _d, issues, _ = _dump(env, core="m55_he")
    assert rc == 1 and codes(issues) == ["probe.dpidr-mismatch"] and jl.staged == []


# ── the state of the core (tan-cli#1755) ────────────────────────────────────


@pytest.mark.parametrize("states,cause,halt", [
    ((LOCKUP, HEALTHY), "in lockup (DHCSR 0x02190001)", True),
    ((HEALTHY, LOCKUP), "in lockup (DHCSR 0x02190001)", True),
    ((HEALTHY, RESTARTED), "the core restarted during the read (DHCSR 0x03110001)", True),
    ((HEALTHY,), "J-Link did not show the state of the core", False),
    ((), "J-Link did not show the state of the core", False),
    ((HEALTHY, 0xFFFFFFFF), "DHCSR reads 0xFFFFFFFF", False),
    ((0xFFFFFFFF, HEALTHY), "DHCSR reads 0xFFFFFFFF", False),
    ((HEALTHY, 0), "DHCSR reads 0x00000000", False),
])
@pytest.mark.parametrize("existing", [False, True])
def test_a_dump_that_can_have_wrong_words_writes_no_file(env, monkeypatch, states, cause, halt, existing):
    jl = DumpJlink(monkeypatch, dhcsr=states)
    if existing:
        (env / "slot0.bin").write_bytes(b"backup")
    rc, data, issues, lines = _dump(env, force=existing)
    assert rc == 1 and codes(issues) == ["probe.dump-unreliable"] and issues[0].severity == "error"
    assert "dump" not in data and data["coreState"]["dump"]["reliable"] is False
    said = issues[0].message
    assert said.startswith(f"{env / 'slot0.bin'} was not written, because ") and cause in said
    assert ("again with `--halt --core m55_he`: it stops the program" in said) is halt
    assert ("Check the debug cable" in said) is not halt and said in lines[0]
    assert _files(env) == (["slot0.bin"] if existing else [])
    if existing:
        assert (env / "slot0.bin").read_bytes() == b"backup"
    assert not os.path.exists(os.path.dirname(jl.staged[0]))


@pytest.mark.parametrize("core", [None, "m55_he"])
def test_a_core_that_tan_cannot_halt_gets_no_advice_to_halt_it(env, monkeypatch, core):
    DumpJlink(monkeypatch, dhcsr=(LOCKUP, LOCKUP), ap="unidentified")
    rc, _d, issues, _ = _dump(env, core=core)
    assert rc == 1 and codes(issues) == ["probe.dump-unreliable"]
    assert "--halt" not in issues[0].message and "cannot make a safe dump" in issues[0].message


def test_the_next_step_names_no_core_that_the_user_gave(env, monkeypatch):
    DumpJlink(monkeypatch, dhcsr=(LOCKUP, LOCKUP))
    _rc, _d, issues, _ = _dump(env, core="m55_he")
    assert "again with `--halt`: it" in issues[0].message


@pytest.mark.parametrize("first", [HEALTHY, RESTARTED])  # S_RESET_ST stays set until it is read
def test_a_dump_of_a_healthy_core_has_no_issue(env, monkeypatch, first):
    DumpJlink(monkeypatch, dhcsr=(first, HEALTHY))
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and issues == [] and _files(env) == ["slot0.bin"]
    assert data["coreState"]["dump"] == {
        "dhcsr": [f"0x{first:08X}", "0x01010001"], "reliable": True}


# ── refused before any spawn ────────────────────────────────────────────────


def test_an_existing_file_needs_force(env, monkeypatch):
    jl = DumpJlink(monkeypatch)
    (env / "slot0.bin").write_bytes(b"backup")
    rc, _d, issues, _ = _dump(env)
    assert rc == 2 and codes(issues) == ["probe.out-exists"] and jl.scripts == []
    assert (env / "slot0.bin").read_bytes() == b"backup" and "--force" in issues[0].message
    rc, _d, issues, _ = _dump(env, force=True)
    assert rc == 0 and (env / "slot0.bin").read_bytes() == content(0x80010000, SECTOR), issues


def test_a_file_that_appears_during_the_dump_is_not_overwritten(env, monkeypatch):
    jl = DumpJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        if "savebin" in script:
            (env / "slot0.bin").write_bytes(b"other")
        return real(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, _d, issues, _ = _dump(env)
    assert rc == 1 and codes(issues) == ["probe.out-exists"]
    assert (env / "slot0.bin").read_bytes() == b"other" and _files(env) == ["slot0.bin"]


@pytest.mark.parametrize("address,length", [
    ("0x4FFFFFFC", "0x8"), ("0x4E000000", "0x4000000"), ("0x50000000", "4"),
    ("0x5FFFFFFC", "0x4000"), ("0x58000000", "0x1000"),
])
@pytest.mark.parametrize("core", [None, "m55_he", "m55_hp"])
def test_the_unsafe_window_is_checked_for_the_whole_range(env, monkeypatch, address, length, core):
    jl = DumpJlink(monkeypatch)
    rc, _d, issues, _ = _dump(env, address, length, core=core)
    assert rc == 2 and codes(issues) == ["probe.read-unsafe-region"] and jl.scripts == []
    assert "tan probe dump" in issues[0].message


@pytest.mark.parametrize("address", ["0x4FFFFF00", "0x60000000"])
def test_a_range_that_only_touches_the_window_is_read(env, monkeypatch, address):
    DumpJlink(monkeypatch)
    rc, _d, issues, _ = _dump(env, address, "0x100")
    assert rc == 0, issues


@pytest.mark.parametrize("address,length,code", [
    (None, None, "probe.bad-argument"), ("0x80010000", None, "probe.bad-argument"),
    ("0x80010002", "4", "probe.bad-argument"), ("0x80010000", "6", "probe.bad-argument"),
    ("0x80010000", "0", "probe.bad-argument"), ("0x80010000", "-4", "probe.bad-argument"),
    ("0xFFFFFFFC", "8", "probe.bad-argument"), ("0x80000000", "0x4000004", "probe.read-too-large"),
])
def test_bad_ranges_are_refused(env, monkeypatch, address, length, code):
    jl = DumpJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, "dump", address, length, out=str(env / "x.bin"))
    assert rc == 2 and codes(issues) == [code] and jl.scripts == []


def test_bad_output_paths_are_refused(env, monkeypatch):
    jl = DumpJlink(monkeypatch)
    for out in (None, "", "--force", str(env), str(env / "none" / "x.bin"), str(env / 'a"b.bin')):
        rc, _d, issues, _ = _run(env, "dump", "0x80010000", "4", out=out)
        assert rc == 2 and codes(issues) == ["probe.bad-argument"], out
    for kw in ({"out": str(env / "x.bin")}, {"force": True}, {"halt": True}):
        rc, _d, issues, _ = _run(env, "read", "0x80010000", "1", **kw)
        assert rc == 2 and codes(issues) == ["probe.bad-argument"]
    assert jl.scripts == []


def test_a_failed_write_of_the_file_is_reported_and_leaves_nothing(env, monkeypatch):
    DumpJlink(monkeypatch)

    def no_space(*_a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(probe_dump.os, "replace", no_space)
    rc, _d, issues, _ = _dump(env)
    assert rc == 1 and codes(issues) == ["probe.read-failed"] and _files(env) == []
    assert "No space left" in issues[0].message


# ── time limit, CLI ─────────────────────────────────────────────────────────


def test_a_large_dump_gets_a_longer_time_limit(env, monkeypatch):
    jl = DumpJlink(monkeypatch)
    _dump(env)
    assert jl.timeouts == [flash_cmd._FLASH_TIMEOUT_S]
    assert pd.dump_timeout_s(pd.MAX_BYTES, 4000, 900.0) == 900.0
    assert pd.dump_timeout_s(pd.MAX_BYTES, 1000, 900.0) == pytest.approx(2147.48, abs=0.01)


def test_a_dump_says_how_long_it_works(env, monkeypatch):
    """tan-cli#1693: J-Link is not started when the command has less time left than that."""
    DumpJlink(monkeypatch)
    jobs, run = [], jlink_runner.JlinkRunner.run
    monkeypatch.setattr(jlink_runner.JlinkRunner, "run",
                        lambda self, job: jobs.append(job) or run(self, job))
    _dump(env)
    assert jobs[-1].label == "dump" and jobs[-1].work_s == pd.dump_timeout_s(SECTOR, 4000, 0.0) > 0


def test_the_cli_takes_out_and_force(env, monkeypatch):
    DumpJlink(monkeypatch)
    (env / "slot0.bin").write_bytes(b"old")
    args = ["probe", "dump", "0x80010000", "0x4000", "--out", str(env / "slot0.bin"),
            "--project", str(env), "--format", "json"]
    doc = json.loads(CliRunner().invoke(app, args).stdout)
    assert doc["exitCode"] == 2 and doc["issues"][0]["code"] == "probe.out-exists"
    doc = json.loads(CliRunner().invoke(app, [*args, "--force"]).stdout)
    assert doc["ok"] is True and doc["data"]["verb"] == "dump"
    assert doc["data"]["dump"]["length"] == SECTOR
