# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1446: `tan flash --raw <file>@<addr>` -- a byte-exact MRAM sector write.

No hardware: `jlink_double` puts in a stub JLinkExe that records every Commander script."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_raw
import json
import stat as _stat
import socket

from tan.commands import build_output
from tan.core import raw_write
from tan.core.jlink_probe import JLinkProbe
from tan.core.raw_write import RawError, RawSpec
from tests.commands import jlink_double
from tests.commands.fake_board import with_new_checks
from tests.commands.flow_d_transcripts import (
    DONE, HALTED, LOADED, NOT_HALTED, is_halt_check, is_halted_read,
)

_real_window = flash_raw._mram_window
_real_preflight = flash_cmd._flow_d_preflight

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

SECTOR = 0x4000
MRAM = 0x580000  # 5.5 MiB, the E8 window [0x80000000, 0x80580000)
SLOT0 = 0x80010000
BASE = 0x80000000
ME = (
    f"{socket.gethostname()}/{__import__('pwd').getpwuid(os.getuid()).pw_name}"
    if os.name != "nt" else "host/user"
)
NONCE = "ab" * 24
CHANGED = "2026-10-09 17:12:47.796610"
OTHER_NONCE = "cd" * 24
SERIAL = "000999000001"
USB = "3-4.3"
WRAPPER = '#!/bin/bash\nJLINK_RUN_STANDIN=1 exec jlink-run.sh "$@"\n'
ATOC = 0x8057C000


def _lease(directory, place, nonce, mode=0o600):
    path = directory / f"{place}.lease"
    path.write_text(f"place={place}\nnonce={nonce}\nchanged={CHANGED}\n", encoding="utf-8")
    os.chmod(path, mode)
    return path


def _show(holder=ME, path=USB, changed=CHANGED):
    block = f"Acquired resource 'swd' (e/p/NetworkUSBDebugger/swd):\n  {{'path': '{path}'}}\n" if path else ""
    return f"Place 'p':\n  matches:\n    e/NetworkUSBDebugger/swd\n  acquired: {holder}\n  changed: {changed}\n{block}"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── the pure logic ──────────────────────────────────────────────────────────


def test_parse_splits_on_the_last_at_and_wants_an_explicit_hex_address():
    spec = raw_write.parse_raw("/b/he@slot0.bin@0x80010000")
    assert spec == RawSpec("/b/he@slot0.bin", 0x80010000)
    for bad in ("nofile", "@0x80010000", "x.bin@", "x.bin@80010000", "x.bin@0xZZ", "x.bin@2147549184"):
        with pytest.raises(RawError):
            raw_write.parse_raw(bad)


@pytest.mark.parametrize(
    "specs,why",
    [
        ([RawSpec("a", SLOT0 + 4, SECTOR)], "sector-aligned"),
        ([RawSpec("a", SLOT0, SECTOR + 1)], "byte-exact"),
        ([RawSpec("a", SLOT0, 0)], "empty"),
        ([RawSpec("a", 0x7FFFC000, SECTOR)], "outside MRAM"),
        ([RawSpec("a", 0x80580000, SECTOR)], "outside MRAM"),
        ([RawSpec("a", ATOC, 2 * SECTOR)], "outside MRAM"),
        ([RawSpec("a", SLOT0, 2 * SECTOR), RawSpec("b", SLOT0 + SECTOR, SECTOR)], "overlap"),
        ([], "at least one"),
    ],
)
def test_ranges_are_refused(specs, why):
    with pytest.raises(RawError, match=why):
        raw_write.validate_ranges(specs, MRAM, BASE)


def test_the_atoc_sector_is_accepted_only_at_the_address_given():
    raw_write.validate_ranges([RawSpec("atoc", ATOC, SECTOR), RawSpec("s", SLOT0, 2 * SECTOR)], MRAM, BASE)


def test_the_script_writes_verifies_and_never_resets_or_runs():
    script = raw_write.raw_script(
        "si SWD\nspeed 4000\ndevice PART\nconnect\n",
        [RawSpec("/b/a.bin", SLOT0, SECTOR), RawSpec("/b/b.bin", ATOC, SECTOR)],
    )
    assert script == (
        "si SWD\nspeed 4000\ndevice PART\nconnect\n"
        "exec SetSkipProgOnCRCMatch = 0\nh\nmem32 0xE000EDF0, 0x1\n"
        "loadbin /b/a.bin 0x80010000, noreset\nloadbin /b/b.bin 0x8057C000, noreset\n"
        "verifybin /b/a.bin 0x80010000\nverifybin /b/b.bin 0x8057C000\nexit\n"
    )


# ── the command ─────────────────────────────────────────────────────────────


class FakeJlink:
    def __init__(self, monkeypatch, *, read_back=None, write_rc=0,
                 write_out=HALTED + LOADED + DONE, halt_out=HALTED + DONE):
        self.scripts: list[str] = []
        self.halt_checks: list[str] = []  # kept apart from `scripts` (tan-cli#1712)
        self.halt_out = halt_out
        self.read_back, self.write_rc, self.write_out = read_back or {}, write_rc, write_out
        self.blobs: list[bytes] = []
        jlink_double.put(monkeypatch, self._spawn)

    def _spawn(self, argv, script, *a, **k):
        if is_halt_check(script):
            self.halt_checks.append(script)
            return flash_cmd._Outcome(success=True, stdout=self.halt_out, returncode=0)
        self.scripts.append(script)
        if "ShowEmuList" in script:
            line = f"J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link"
            return flash_cmd._Outcome(success=True, stdout=line, returncode=0)
        if "savebin" in script:
            for n, m in enumerate(re.finditer(r'savebin\s+("[^"]+"|\S+)\s+', script)):
                Path(m.group(1).strip('"')).write_bytes(self.read_back.get(n, self.blobs[n]))
            state = "E000EDF0 = " + ("00130003 \n" if is_halted_read(script) else "01010001 \n")
            return flash_cmd._Outcome(success=True, stdout=state * 2 + "O.K.\n" + DONE, returncode=0)
        good = self.write_rc == 0
        return flash_cmd._Outcome(
            success=good, returncode=self.write_rc,
            stdout=with_new_checks(script, self.write_out) if good else self.write_out)

    def kinds(self):
        return ["read" if "savebin" in s else "write" for s in self.scripts if "ShowEmuList" not in s]


def _setup(tmp_path, monkeypatch, *, blobs=None):
    build = tmp_path / "build"
    build.mkdir(exist_ok=True)
    (tmp_path / "sdk" / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "sdk" / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    (build / "system-manifest.yaml").write_text(
        "schema_version: 1\nhw_info: {sku: S}\nslices:\n"
        "- {core_id: m55_he, os: zephyr, output_artefact: a.bin, status: ok,\n"
        "   flash_method: alif_mram_jlink, flash_args: {jlink_flash_device: PART}}\n"
        "helper_mcus: []\nboot_order: []\n",
        encoding="utf-8", newline="",
    )
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    stub = tools / "JLinkExe"
    stub.write_text(WRAPPER, encoding="utf-8")
    os.chmod(stub, 0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.delenv("TAN_JLINK", raising=False)
    monkeypatch.delenv("ALP_FLASH_REQUIRE_DPIDR", raising=False)
    monkeypatch.setenv(flash_raw.RESERVATION_ENV, "e1m-aen-evk-02")
    monkeypatch.setenv(flash_raw.WRAPPER_ENV, str(stub))
    monkeypatch.setattr(flash_cmd, "venv_bin_dir", lambda *_a, **_k: None)
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", lambda *_a, **_k: None)
    leases = tmp_path / "leases"
    leases.mkdir(mode=0o700, exist_ok=True)
    os.chmod(leases, 0o700)
    _lease(leases, "e1m-aen-evk-02", NONCE)
    monkeypatch.setattr(flash_raw, "LEASE_DIR", str(leases))
    monkeypatch.setenv(flash_raw.NONCE_ENV, NONCE)
    monkeypatch.setattr(flash_raw, "_mram_window", lambda _ctx: (BASE, MRAM))
    monkeypatch.setattr(flash_raw, "_labgrid_show", lambda place: (_show(), ""))
    data = blobs or [os.urandom(2 * SECTOR), os.urandom(SECTOR)]
    paths = []
    for i, blob in enumerate(data):
        p = tmp_path / f"blob{i}.bin"
        p.write_bytes(blob)
        paths.append(p)
    return data, paths


def _run(tmp_path, raw, **kw):
    kw.setdefault("confirm_flag", True)
    kw.setdefault("probe_usb_path", USB)
    kw.setdefault("enumerate_probes", lambda: [JLinkProbe(USB, SERIAL)])
    return flash_cmd._run(
        app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"), board_yaml=None,
        core="m55_he", helper=None, dry_run=kw.pop("dry_run", False), skip_missing_tools=False,
        capture=True, cwd=str(tmp_path), raw=tuple(raw), **kw,
    )


def _codes(issues):
    return [i.code for i in issues]


def _specs(paths):
    return [f"{paths[0]}@0x80010000", f"{paths[1]}@0x8057C000"]


HALTED_IT = " -- the core was halted for the write"
START_IT = f"{HALTED_IT}; power-cycle the board to start it with the new contents"


def test_a_raw_write_loads_verifies_hashes_and_never_resets(tmp_path, monkeypatch):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _lines, _sdk = _run(tmp_path, _specs(paths))
    assert rc == 0, (data, issues)
    entry = data["entries"][0]
    assert entry["method"] == "mram_raw" and entry["status"] == "ok"
    assert [w["sha256"] for w in entry["raw"]["writes"]] == [_sha(b) for b in blobs]
    assert [w["address"] for w in entry["raw"]["writes"]] == ["0x80010000", "0x8057C000"]
    assert [w["sectorSpan"]["count"] for w in entry["raw"]["writes"]] == [2, 1]
    assert entry["raw"]["resetCommands"] is False
    assert entry["jlink"]["reservation"] == {
        "env": "JLINK_RUN_PLACE", "place": "e1m-aen-evk-02", "verified": "labgrid+session-lease",
        "usbPath": USB}
    assert jl.kinds() == ["write"]
    script = jl.scripts[-1]
    assert "/raw-80010000.bin 0x80010000, noreset\n" in script  # a copy: `test_flash_raw_guard.py`
    assert "/raw-8057C000.bin 0x8057C000" in script and len(jl.halt_checks) == 1
    assert "device PART" in script
    assert not any(w in script for w in ("RSetType", "\nr\n", "\ng\n"))
    assert entry["message"].endswith(
        "; J-Link compared the data with its own copy, not with the chip; no reset command was "
        "sent; to compare with the chip itself, add `--readback` to the next flash (it writes "
        "again)" + HALTED_IT)  # nothing was compared with the chip: no advice to start it
    assert entry["jlink"]["verification"] == "cache-verified"
    assert entry["jlink"]["reset"] == "not-sent"


def test_a_raw_run_never_sends_the_connect_retry_inhibit(tmp_path, monkeypatch):
    """tan-cli#1661: `--raw` shares the DPIDR preflight builder with `--ram`, not the setting."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", _real_preflight)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "{jlink_flash_device: PART}",
        "{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}",
    ), encoding="utf-8")
    found = "Found SW-DP with ID 0x4C013477\n" + HALTED
    jl = FakeJlink(monkeypatch, write_out=found + LOADED + DONE, halt_out=found + DONE)
    rc, data, issues, _lines, _sdk = _run(tmp_path, _specs(paths))
    assert rc == 0, (data, issues)
    preflight, write = [s for s in jl.scripts if "ShowEmuList" not in s]
    head = [f"SelectEmuBySN {SERIAL}", "si SWD", "speed 4000"]
    assert preflight.splitlines() == [*head, "SWDSelect", "SWDReadDP 0", "exit"]
    # tan-cli#1712: the halt check runs on the device of the write.
    assert [s.splitlines() for s in jl.halt_checks] == [
        [*head, "device PART", "connect", "h", "mem32 0xE000EDF0, 0x1", "mem32 0xE001E014, 0x1", "exit"]]
    assert "loadbin" in write
    assert not any("InhibitConnectRetries" in s for s in [*jl.halt_checks, *jl.scripts])
    assert data["entries"][0]["jlink"]["idCheck"]["dpidr"] == "0x4C013477"


def test_a_raw_write_to_the_wrong_chip_names_raw_and_the_two_ids(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", _real_preflight)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "{jlink_flash_device: PART}",
        "{jlink_flash_device: PART, expect_dpidr: '0x0BE12477', jlink_device: Cortex-M55}",
    ), encoding="utf-8")
    jl = FakeJlink(monkeypatch, write_out="Found SW-DP with ID 0x4C013477\n" + DONE)
    rc, data, issues, _lines, _sdk = _run(tmp_path, _specs(paths))
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues) == ["flash.entry-failed"], issues
    assert entry["message"] == (
        "mram_raw[m55_he]: No --raw region was written: the connected chip reports the ID "
        "0x4C013477, but this build is for 0x0BE12477. Check that the project is for this board; if "
        "several boards are connected, choose the probe with --probe-serial, or on Linux with "
        "--probe-usb-path.")
    assert entry["jlink"]["idCheck"]["dpidr"] == "0x4C013477"
    assert jl.halt_checks == [] and not any("loadbin" in s for s in jl.scripts)


def test_readback_is_a_fresh_session_without_a_reset(tmp_path, monkeypatch):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    jl.blobs = blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), readback=True)
    assert rc == 0, (data, issues)
    entry = data["entries"][0]
    assert jl.kinds() == ["write", "read"]
    read = jl.scripts[-1]
    assert "loadbin" not in read and not any(w in read for w in ("RSetType", "\nr\n", "\ng\n"))
    assert read.splitlines()[-1] == "exit"
    assert entry["jlink"]["verification"] == "readback-verified"
    assert "own copy" not in entry["message"]  # the read-back compared with the chip
    assert entry["message"].endswith(
        "; no reset command was sent; read back in a fresh J-Link session (sha256 match)" + START_IT)
    assert entry["jlink"]["readback"]["ok"] is True
    assert [r["sha256Actual"] for r in entry["jlink"]["readback"]["regions"]] == [_sha(b) for b in blobs]
    assert entry["jlink"]["reset"] == "not-sent"


def test_a_readback_that_differs_fails_with_its_code(tmp_path, monkeypatch):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, read_back={1: b"\xff" * SECTOR})
    jl.blobs = blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), readback=True)
    assert rc == 1 and _codes(issues) == ["flash.readback-mismatch"]
    assert data["entries"][0]["jlink"]["verification"] == "not-verified"


def test_a_raw_write_that_reads_other_data_and_cannot_halt_is_not_good(tmp_path, monkeypatch):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, read_back={1: b"\xff" * SECTOR})
    jl.blobs, spawn = blobs, jl._spawn

    def no_halt(argv, script, *a, **k):
        out = spawn(argv, script, *a, **k)
        if not is_halted_read(script):
            return out
        return flash_cmd._Outcome(
            success=True, returncode=0, stdout=out.stdout.replace("00130003", "01010001"))

    jlink_double.put(monkeypatch, no_halt)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), readback=True)
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues) == ["flash.readback-failed", "flash.session-retried"]
    assert entry["jlink"]["verification"] == "not-verified"
    assert "a read found other data at 0x8057C000, but such a read can" in entry["message"]
    assert "power-cycle" not in entry["message"]


def test_a_crashed_raw_read_back_runs_once_more_and_the_write_never(tmp_path, monkeypatch):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    jl.blobs, spawn, crashes = blobs, jl._spawn, []

    def crash(argv, script, *a, **k):
        if "savebin" in script and not crashes:
            crashes.append(jl.scripts.append(script))
            return flash_cmd._Outcome(success=False, returncode=139, stdout="S/N: 1\n")
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, crash)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), readback=True)
    assert rc == 0 and jl.kinds() == ["write", "read", "read"]
    assert "flash.session-retried" in _codes(issues)
    retry, = data["entries"][0]["jlink"]["sessionRetries"]
    assert (retry["session"], retry["exitStatus"]) == ("read-back", "139")


@pytest.mark.parametrize(
    "specs",
    [
        lambda p: [f"{p[0]}@0x80010004"],  # unaligned
        lambda p: [f"{p[0]}@0x80580000"],  # past the end
        lambda p: [f"{p[0]}@0x8057C000"],  # 2 sectors from the ATOC sector: out of MRAM
        lambda p: [f"{p[0]}@0x80010000", f"{p[1]}@0x80014000"],  # overlap
        lambda p: [f"{p[0]}@80010000"],  # no 0x
    ],
)
def test_a_bad_range_is_refused_before_any_spawn(tmp_path, monkeypatch, specs):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    for dry in (False, True):  # a preview refuses too
        rc, data, issues, _l, _s = _run(tmp_path, specs(paths), dry_run=dry)
        assert rc == 1 and _codes(issues) == ["flash.raw-invalid"], (dry, data, issues)
    assert jl.scripts == []


def test_a_missing_file_is_refused(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, [f"{tmp_path}/nope.bin@0x80010000"])
    assert rc == 1 and _codes(issues) == ["flash.raw-invalid"] and jl.scripts == []


def test_without_confirm_it_only_plans(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, lines, _s = _run(tmp_path, _specs(paths), confirm_flag=False)
    assert data["entries"][0]["status"] == "planned"
    assert rc == 1 and _codes(issues) == ["flash.confirm-required", "flash.nothing-flashed"]
    assert jl.scripts == []
    # The manifest and the environment are no advice here: only `--confirm`.
    message = data["entries"][0]["message"]
    assert message.endswith(
        "NOT written: --confirm was not given (flash_args.confirm does not arm --raw) -- to "
        "actually flash, add `--confirm` to the command line")
    assert not any("flash_args.confirm: true" in text for text in [*lines, *(i.message for i in issues)])
    assert lines[-1] == "flash: nothing was written, because the run was not confirmed."
    assert "failure(s)" not in "\n".join(lines)


def test_a_dry_run_previews_the_script_and_spawns_nothing(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), dry_run=True)
    assert rc == 0 and jl.scripts == []
    plan = data["entries"][0]["plan"]["jlinkScript"]
    assert any(l.startswith("loadbin ") for l in plan) and "RSetType 2" not in plan


def test_a_confirmed_write_without_a_reservation_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.delenv(flash_raw.RESERVATION_ENV)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert jl.scripts == []


def test_a_failed_write_session_is_flash_raw_failed(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, write_rc=1, write_out=HALTED + LOADED + "Verify failed\n" + DONE)
    jl.blobs = _blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-failed"]
    entry = data["entries"][0]
    assert "Verify failed" in entry["jlink"]["transcriptTail"]
    assert entry["message"].endswith(
        "The write failed, but tan read the board and it holds all the new data. Next step: "
        "power-cycle the board to start it with the new contents; no second write is needed.")
    assert entry["jlink"]["verification"] == "not-verified"


def test_a_raw_write_fails_on_a_reset_failure_after_exit_status_0(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, write_out=HALTED + LOADED + "Failed to halt CPU\n" + DONE)
    jl.blobs = _blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    jlink = data["entries"][0]["jlink"]
    assert rc == 1 and _codes(issues) == ["flash.raw-failed"] and jl.kinds() == ["write", "read"]
    assert jlink["resetFailures"] == ["Failed to halt CPU"]
    assert jlink["failedWrite"]["state"] == "matches"


def test_a_raw_write_never_starts_without_a_proven_halt(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, halt_out=NOT_HALTED + DONE)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    entry = data["entries"][0]
    assert rc == 1 and jl.kinds() == []
    assert _codes(issues) == ["flash.raw-failed", "flash.session-retried"]
    assert entry["message"].startswith(
        "mram_raw[m55_he]: The core did not halt in 3 tries, so tan wrote no --raw region. If every ")
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"


def test_a_raw_write_that_may_still_run_starts_no_new_session(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, write_out=HALTED + LOADED, write_rc=255)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues) == ["flash.raw-failed"] and jl.kinds() == ["write"]
    assert "J-Link may still be writing, so" in entry["message"]
    assert entry["jlink"]["reset"] == "not-sent"
    assert entry["jlink"]["failedWrite"] == {
        "state": "not-read", "reset": "not-planned",
        "reason": "J-Link's output of the write has no end"}
    assert Path(entry["jlink"]["transcriptPath"]).read_text(encoding="utf-8")
    assert entry["message"].endswith(entry["jlink"]["transcriptPath"] + ".")


@pytest.mark.parametrize("shown, write_rc", [(HALTED, 0), (HALTED, 1), (NOT_HALTED, 1), ("", 1)])
def test_a_raw_write_that_the_output_does_not_show_is_read(tmp_path, monkeypatch, shown, write_rc):
    """tan-cli#1712: the last command in the output is no failed step before the write."""
    monkeypatch.setitem(globals(), "with_new_checks", lambda _script, text: text)
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, write_out=shown + DONE, write_rc=write_rc)
    jl.blobs = blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues) == ["flash.raw-failed"] and jl.kinds() == ["write", "read"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "unknown"
    assert entry["jlink"]["failedWrite"]["state"] == "matches"
    assert "No --raw region was written" not in entry["message"]


def test_a_raw_write_on_a_running_core_fails_and_reads_the_sectors_back(tmp_path, monkeypatch):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, write_out=NOT_HALTED + LOADED + DONE, read_back={1: b"\xff" * SECTOR})
    jl.blobs = blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues) == ["flash.raw-failed"]
    assert jl.kinds() == ["write", "read", "read"]  # the second read halts the core
    assert "J-Link sent the write anyway" in entry["jlink"]["haltBeforeWrite"]["reason"]
    assert entry["message"].endswith(
        "The write failed and tan read other data at 0x8057C000, so the board may hold an "
        "incomplete program. Any new access can make the probe restart and reset the board. Keep the "
        "board switched on and run the same command again. If that fails too, tan cannot repair the "
        f"board: do not switch it off, and contact Alp Lab support with {entry['jlink']['transcriptPath']}.")
    assert entry["jlink"]["failedWrite"]["reset"] == "not-planned"


def test_raw_and_ram_cannot_be_combined(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), ram=True)
    assert rc == 1 and _codes(issues) == ["flash.raw-invalid"] and jl.scripts == []


@pytest.mark.parametrize("value", ["--help", "--confirm", "-h", "-odd.bin@0x80010000"])
def test_raw_refuses_an_option_as_its_value(tmp_path, monkeypatch, value):
    """tan-cli#1685: `--raw --help` read `--help` as the FILE@ADDR value and went on."""
    from typer.testing import CliRunner

    from tan.cli import app

    monkeypatch.chdir(tmp_path)
    jl = FakeJlink(monkeypatch)
    result = CliRunner().invoke(app, ["flash", "--raw", value], env={"COLUMNS": "400"})
    assert result.exit_code == 2 and jl.scripts == []
    assert "FILE@ADDR" in result.output and value in result.output
    assert "system-manifest" not in result.output


def test_a_file_name_with_a_leading_dash_works_behind_a_dot_slash():
    assert raw_write.option_as_value(["a.bin@0x80010000", "./-odd.bin@0x80010000"]) is None


def test_the_manifest_confirm_never_arms_a_raw_write(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(
        manifest.read_text().replace("{jlink_flash_device: PART}", "{jlink_flash_device: PART, confirm: true}"),
        encoding="utf-8", newline="",
    )
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), confirm_flag=False)
    assert data["entries"][0]["status"] == "planned" and jl.scripts == []


def _refused(tmp_path, monkeypatch, paths, text):
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"], (data, issues)
    assert text in data["entries"][0]["message"] and jl.scripts == []


def test_a_look_alike_jlinkexe_on_path_printing_the_marker_is_refused(tmp_path, monkeypatch):
    """Review: a marker string in whatever is on PATH is not an interlock."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    other = tmp_path / "other"
    other.mkdir()
    fake = other / "JLinkExe"
    fake.write_text("#!/bin/bash\n# JLINK_RUN_STANDIN JLINK_RUN_PLACE\n", encoding="utf-8")
    os.chmod(fake, 0o755)
    monkeypatch.setenv("PATH", str(other))  # it is what tan finds
    _refused(tmp_path, monkeypatch, paths, "is not the configured wrapper")


def test_no_configured_wrapper_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv(flash_raw.WRAPPER_ENV)
    _refused(tmp_path, monkeypatch, paths, "TAN_JLINK_WRAPPER is not set")


def test_a_relative_wrapper_path_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv(flash_raw.WRAPPER_ENV, "tools/JLinkExe")
    _refused(tmp_path, monkeypatch, paths, "is not an absolute path")


def test_a_relative_jlink_override_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(flash_raw.WRAPPER_ENV, str(tmp_path / "tools" / "JLinkExe"))
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), jlink_path="tools/JLinkExe")
    assert rc == 1 and jl.scripts == []


def test_a_wrapper_under_the_cwd_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    _refused(tmp_path, monkeypatch, paths, "lives under the current directory")


def test_a_world_writable_wrapper_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    os.chmod(tmp_path / "tools" / "JLinkExe", 0o777)
    _refused(tmp_path, monkeypatch, paths, "world-writable")


def test_a_symlink_to_an_untrusted_target_is_judged_by_its_target(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "tools" / "JLinkExe")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(flash_raw.WRAPPER_ENV, str(link))
    _refused(tmp_path, monkeypatch, paths, "lives under the current directory")


def test_labgrid_client_is_never_found_through_path(tmp_path, monkeypatch):
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    fake = shadow / "labgrid-client"
    fake.write_text(f"#!/bin/sh\necho '  acquired: {ME}'\n", encoding="utf-8")
    os.chmod(fake, 0o755)
    monkeypatch.setenv("PATH", f"{shadow}:/usr/bin:/bin")
    monkeypatch.delenv(flash_raw.LABGRID_ENV, raising=False)
    monkeypatch.setattr(flash_raw, "LABGRID_DIRS", ())
    assert flash_raw._labgrid_client() is None
    assert flash_raw._labgrid_show("p")[0] is None
    monkeypatch.setenv(flash_raw.LABGRID_ENV, str(fake))  # explicitly configured is used
    assert flash_raw._labgrid_client() == os.path.realpath(fake)
    assert ME in flash_raw._labgrid_show("p")[0]


def test_labgrid_client_from_a_world_writable_dir_is_not_used(tmp_path, monkeypatch):
    d = tmp_path / "ww"
    d.mkdir()
    fake = d / "labgrid-client"
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake, 0o755)
    os.chmod(d, 0o777)
    monkeypatch.setenv(flash_raw.LABGRID_ENV, str(fake))
    assert flash_raw._labgrid_client() is None


@pytest.mark.parametrize(
    "show,text",
    [
        ((None, "labgrid-client exited 1: no coordinator"), "no coordinator"),
        ((_show("other-host/someone"), ""), "do not hold the labgrid place"),
        (("Place 'p':\n", ""), "do not hold the labgrid place"),
        ((_show() + "  acquired: other/x\n", ""), "do not hold the labgrid place"),  # ambiguous
    ],
)
def test_a_lease_labgrid_does_not_show_as_ours_is_refused(tmp_path, monkeypatch, show, text):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.setattr(flash_raw, "_labgrid_show", lambda place: show)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert text in data["entries"][0]["message"] and jl.scripts == []


@pytest.mark.parametrize("usb, text", [
    ("3-4.2", "not the leased place's swd port"), (None, "labgrid shows no USB path for the swd port")])
def test_a_probe_that_is_not_the_leased_places_swd_port_is_refused(tmp_path, monkeypatch, usb, text):
    """Review: the lease must cover the probe actually selected."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.setattr(flash_raw, "_labgrid_show", lambda place: (_show(path=usb), ""))
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert text in data["entries"][0]["message"] and jl.scripts == []


def test_an_unknown_selected_usb_path_cannot_be_matched_to_the_lease(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    wrapper = os.environ[flash_raw.WRAPPER_ENV]
    refusal, verified = flash_raw._reservation_refusal("e1m-aen-evk-02", wrapper, None)
    assert verified is None and "not the leased place's swd port" in refusal
    assert flash_raw._reservation_refusal("e1m-aen-evk-02", wrapper, USB) == (None, os.path.realpath(wrapper))


def test_the_verified_path_is_what_every_spawn_uses(tmp_path, monkeypatch):
    """Review: the env var is not re-read after verification."""
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    seen = []
    real = flash_cmd._execute
    wrapper = os.path.realpath(os.environ[flash_raw.WRAPPER_ENV])

    def _spy(plan, *a, **k):
        seen.append(k.get("jlink_exe"))
        monkeypatch.setenv(flash_raw.WRAPPER_ENV, "/nonexistent/elsewhere")  # swapped after the check
        return real(plan, *a, **k)

    monkeypatch.setattr(flash_cmd, "_execute", _spy)
    jl.blobs = blobs
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), readback=True)
    assert rc == 0, (data, issues)
    assert seen and set(seen) == {wrapper}


def test_group_writable_by_a_shared_group_and_foreign_owners_are_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    tool = tmp_path / "tools" / "JLinkExe"
    monkeypatch.setattr(flash_raw, "_private_group", lambda gid: False)
    os.chmod(tool, 0o775)
    assert "group-writable" in flash_raw._unsafe(str(tool))
    os.chmod(tool, 0o755)
    monkeypatch.setattr(flash_raw.os, "getuid", lambda: os.stat(tool).st_uid + 12345)
    assert "owned by uid" in flash_raw._unsafe(str(tool))


def test_a_symlinks_own_directory_chain_is_checked_too(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    linkdir = tmp_path / "linkdir"
    linkdir.mkdir()
    link = linkdir / "JLinkExe"
    link.symlink_to(tmp_path / "tools" / "JLinkExe")
    os.chmod(linkdir, 0o777)
    assert "world-writable" in flash_raw._unsafe(str(link))


def test_a_session_that_is_the_same_user_but_never_acquired_the_place_is_refused(tmp_path, monkeypatch):
    """tan-cli#1457: labgrid says `host/user` holds the place -- true for every session of that
    user. Without THIS session's nonce the write is refused."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.delenv(flash_raw.NONCE_ENV)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert "tan-lease.sh acquire" in data["entries"][0]["message"] and jl.scripts == []


def test_another_sessions_nonce_is_refused(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.setenv(flash_raw.NONCE_ENV, OTHER_NONCE)  # the lease file holds NONCE
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert "does not match the lease" in data["entries"][0]["message"] and jl.scripts == []


def test_a_nonce_for_a_different_place_does_not_cover_this_one(tmp_path, monkeypatch):
    """The evk-03 incident: a valid lease for evk-02 must not authorise evk-03."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.setenv("JLINK_RUN_PLACE", "e1m-aen-evk-03")
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert "no readable regular lease file" in data["entries"][0]["message"] and jl.scripts == []


def test_the_matching_session_nonce_is_allowed(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 0, (data, issues)
    assert data["entries"][0]["jlink"]["reservation"]["verified"] == "labgrid+session-lease"
    assert jl.kinds() == ["write"]


@pytest.mark.parametrize("bad", ["short", "ZZ" * 24, "", "ab" * 24 + "\n; x"])
def test_a_malformed_nonce_is_refused(tmp_path, monkeypatch, bad):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv(flash_raw.NONCE_ENV, bad)
    assert flash_raw._lease_refusal("e1m-aen-evk-02")[0]


def test_lease_files_and_places_are_validated(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    leases = tmp_path / "leases"
    assert flash_raw._lease_refusal("e1m-aen-evk-02")[0] is None
    os.chmod(leases / "e1m-aen-evk-02.lease", 0o644)
    assert "mode 0600" in flash_raw._lease_refusal("e1m-aen-evk-02")[0]
    os.chmod(leases / "e1m-aen-evk-02.lease", 0o600)
    os.chmod(leases, 0o770)
    assert "mode 0700" in flash_raw._lease_refusal("e1m-aen-evk-02")[0]
    os.chmod(leases, 0o700)
    (leases / "x.lease").symlink_to(leases / "e1m-aen-evk-02.lease")
    assert "regular lease file" in flash_raw._lease_refusal("x")[0]
    for place in ("../e1m", "a/b", "", "-x"):
        assert "plain labgrid place name" in flash_raw._lease_refusal(place)[0]
    (leases / "e1m-aen-evk-02.lease").write_text(f"place=other\nnonce={NONCE}\nchanged={CHANGED}\n")
    os.chmod(leases / "e1m-aen-evk-02.lease", 0o600)
    assert "does not match" in flash_raw._lease_refusal("e1m-aen-evk-02")[0]


def test_the_user_comes_from_the_uid_not_the_environment(monkeypatch):
    monkeypatch.setenv("USER", "mallory")
    monkeypatch.setenv("LOGNAME", "mallory")
    assert flash_raw._current_user() == __import__('pwd').getpwuid(os.getuid()).pw_name


def test_labgrid_is_run_with_a_default_coordinator_and_no_python_steering(tmp_path, monkeypatch):
    fake = tmp_path / "labgrid-client"
    fake.write_text("#!/bin/sh\necho \"$LG_COORDINATOR|$PYTHONPATH|$PYTHONHOME\"\n", encoding="utf-8")
    os.chmod(fake, 0o755)
    monkeypatch.setenv(flash_raw.LABGRID_ENV, str(fake))
    monkeypatch.delenv("LG_COORDINATOR", raising=False)
    monkeypatch.setenv("PYTHONPATH", "/evil")
    monkeypatch.setenv("PYTHONHOME", "/evil")
    out, why = flash_raw._labgrid_show("p")
    assert out.strip() == "100.64.0.1:20408||" and why == ""
    monkeypatch.setenv("LG_COORDINATOR", "10.0.0.1:1")
    assert flash_raw._labgrid_show("p")[0].startswith("10.0.0.1:1|")


def test_a_failing_labgrid_client_explains_itself(tmp_path, monkeypatch):
    fake = tmp_path / "labgrid-client"
    fake.write_text("#!/bin/sh\necho 'no route to coordinator' >&2\nexit 1\n", encoding="utf-8")
    os.chmod(fake, 0o755)
    monkeypatch.setenv(flash_raw.LABGRID_ENV, str(fake))
    out, why = flash_raw._labgrid_show("p")
    assert out is None and "exited 1: no route to coordinator" in why


def test_the_swd_path_is_read_from_the_resource_block_not_the_matches_list():
    assert raw_write.lease_swd_path(_show(path="3-4.2")) == "3-4.2"
    assert raw_write.lease_swd_path(_show(path=None)) is None
    assert raw_write.lease_swd_path("Place 'p':\n  matches:\n    e/NetworkUSBDebugger/swd\n") is None


def test_readback_compares_against_the_recorded_hash_not_a_rehash(tmp_path, monkeypatch):
    """The file changing on disk after it was hashed must not move the expectation."""
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    jl.blobs = blobs
    original = jl._spawn

    def _tamper(argv, script, *a, **k):
        out = original(argv, script, *a, **k)
        if "loadbin" in script:
            for p in paths:
                p.write_bytes(b"\x00" * len(p.read_bytes()))
        return out

    jlink_double.put(monkeypatch, _tamper)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), readback=True)
    assert rc == 0, (data, issues)
    regions = data["entries"][0]["jlink"]["readback"]["regions"]
    assert [r["sha256Expected"] for r in regions] == [_sha(b) for b in blobs]


def test_the_lease_parser_is_strict():
    assert raw_write.lease_holder("x\n  acquired: h/u\n  y") == "h/u"
    assert raw_write.lease_holder("  acquired:\n") is None
    assert raw_write.lease_holder("  acquired: a/b\n  acquired: c/d\n") is None  # ambiguous
    assert raw_write.lease_holder("  acquired: a/b\n  acquired: a/b\n") == "a/b"
    assert raw_write.lease_holder("acquired: a/b\n") is None  # not the top-level field


def _soc(tmp_path, monkeypatch, variants, base=BASE):
    meta = tmp_path / "sdk" / "metadata" / "socs" / "alif" / "ensemble"
    meta.mkdir(parents=True)
    (meta / "e3.json").write_text(json.dumps({"soc_flash_base": base} if base else {}), encoding="utf-8")
    monkeypatch.setattr(
        build_output, "read_sdk_som_and_soc",
        lambda root, sku, **k: ("alif:ensemble:e3", "ORDER", variants, 5.5, []),
    )
    return type("Ctx", (), {"sdk_root": str(tmp_path / "sdk"), "sku": "S"})()


def test_the_mram_window_is_the_skus_own_variant_and_the_documents_base(tmp_path, monkeypatch):
    ctx = _soc(tmp_path, monkeypatch, [{"order_code": "ORDER", "mram_mb": 1.5}])
    window = _real_window(ctx)
    assert window == (BASE, int(1.5 * 1024 * 1024))


def test_an_unresolved_variant_or_missing_base_is_refused_not_defaulted(tmp_path, monkeypatch):
    ctx = _soc(tmp_path, monkeypatch, [{"order_code": "OTHER", "mram_mb": 5.5}])  # no match
    with pytest.raises(RawError, match="does not resolve"):
        _real_window(ctx)
    ctx = _soc(tmp_path / "b", monkeypatch, [{"order_code": "ORDER", "mram_mb": 5.5}], base=0)
    with pytest.raises(RawError, match="soc_flash_base"):
        _real_window(ctx)


def test_a_symlinks_own_0777_mode_is_not_a_finding(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    link = tmp_path / "ok-link"
    link.symlink_to(tmp_path / "tools" / "JLinkExe")
    assert flash_raw._unsafe(str(link)) is None


def test_no_reset_is_refused_up_front_when_any_entry_is_not_flow_d(tmp_path, monkeypatch):
    """tan-cli#1445 review: refused before anything is flashed, not after the first entry."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(
        manifest.read_text().replace(
            "slices:\n",
            "slices:\n- {core_id: m55_hp, os: zephyr, output_artefact: b.bin, status: ok,\n"
            "   flash_method: yocto_wic, flash_args: {}}\n",
            1,
        ),
        encoding="utf-8", newline="",
    )
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = flash_cmd._run(
        app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"), board_yaml=None,
        core=None, helper=None, dry_run=False, skip_missing_tools=False, capture=True,
        cwd=str(tmp_path), confirm_flag=True, no_reset=True,
    )
    assert rc == 1 and _codes(issues) == ["flash.no-reset-invalid"]
    assert "m55_hp" in issues[0].message and jl.scripts == []


def test_a_lease_from_an_earlier_acquisition_is_stale(tmp_path, monkeypatch):
    """Review: bind the lease to the labgrid acquisition via its `changed:` timestamp."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    monkeypatch.setattr(flash_raw, "_labgrid_show", lambda place: (_show(changed="2026-10-10 01:00:00.000001"), ""))
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-reservation-required"]
    assert "earlier acquisition" in data["entries"][0]["message"] and jl.scripts == []


def test_labgrid_reporting_no_changed_value_fails_closed(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    text = "\n".join(l for l in _show().splitlines() if "changed" not in l) + "\n"
    monkeypatch.setattr(flash_raw, "_labgrid_show", lambda place: (text, ""))
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and "earlier acquisition" in data["entries"][0]["message"] and jl.scripts == []


def test_a_lease_without_a_changed_value_or_with_a_malformed_nonce_is_refused(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    path = tmp_path / "leases" / "e1m-aen-evk-02.lease"
    path.write_text(f"place=e1m-aen-evk-02\nnonce={NONCE}\n")
    assert "records no labgrid `changed`" in flash_raw._lease_refusal("e1m-aen-evk-02")[0]
    path.write_text(f"place=e1m-aen-evk-02\nnonce=not-hex\nchanged={CHANGED}\n")
    assert "does not match" in flash_raw._lease_refusal("e1m-aen-evk-02")[0]


def test_the_lease_file_is_opened_without_following_symlinks(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    leases = tmp_path / "leases"
    real = leases / "real.lease"
    _lease(leases, "real", NONCE)
    (leases / "evil.lease").symlink_to(real)
    refusal, _ = flash_raw._lease_refusal("evil")
    assert "symlinks are refused" in refusal


def test_lease_changed_parser_is_strict():
    assert raw_write.lease_changed("  changed: 2026-10-09 17:12:47.796610\n") == "2026-10-09 17:12:47.796610"
    assert raw_write.lease_changed("  changed: a\n  changed: b\n") is None
    assert raw_write.lease_changed("  changed:\n") is None
    assert raw_write.lease_changed("nothing") is None


def test_a_relative_blob_path_is_the_file_hashed_and_the_file_written(
        tmp_path, tmp_path_factory, monkeypatch):
    """tan-cli#1513: J-Link runs in the west topdir, so the script must carry an absolute path."""
    blobs, _paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    bench = tmp_path_factory.mktemp("bench")  # tan's cwd, away from the J-Link stub dir
    (bench / "a.bin").write_bytes(blobs[0])
    (bench / "b.bin").write_bytes(blobs[1])
    monkeypatch.chdir(bench)
    rc, data, issues, _lines, _sdk = _run(tmp_path, ["a.bin@0x80010000", "b.bin@0x8057C000"])
    assert rc == 0, (data, issues)
    loads = re.findall(r"^(?:loadbin|verifybin) (\S+) ", jl.scripts[-1], re.M)
    assert len(loads) == 4 and all(os.path.isabs(path) for path in loads)
    assert [(w["path"], w["sha256"]) for w in data["entries"][0]["raw"]["writes"]] == [
        (str(bench / name), _sha(b)) for name, b in zip(("a.bin", "b.bin"), blobs)]


def _ram_only(tmp_path, monkeypatch, debug, args="{expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}"):
    """A project linked for RAM: its manifest names no MRAM device, the SDK metadata does."""
    _blobs, paths = _setup(tmp_path, monkeypatch)
    _soc(tmp_path, monkeypatch, [{"order_code": "ORDER", "mram_mb": 5.5, "debug": debug}])
    (tmp_path / "build" / "system-manifest.yaml").write_text(
        "schema_version: 1\nhw_info: {sku: S}\nslices:\n"
        "- {core_id: m55_he, os: zephyr, output_artefact: a.bin, status: ok,\n"
        f"   flash_method: ram_run_only, flash_args: {args}}}\n"
        "- {core_id: m55_hp, os: zephyr, output_artefact: b.bin, status: ok,\n"
        "   flash_method: alif_mram_jlink, flash_args: {jlink_flash_device: OTHER}}\n"
        "helper_mcus: []\nboot_order: []\n",
        encoding="utf-8", newline="",
    )
    return paths


def test_a_raw_write_works_with_a_project_linked_for_ram(tmp_path, monkeypatch):
    """tan-cli#1719: --raw uses the board data of the project, never its image."""
    paths = _ram_only(tmp_path, monkeypatch, {"jlink_flash_device": "PART"})
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths), dry_run=True)
    assert rc == 0 and jl.scripts == []
    assert not {c for c in _codes(issues) if c.startswith(("flash.ram", "flash.raw"))}
    script = data["entries"][0]["plan"]["jlinkScript"]
    assert "device PART" in script and not any("a.bin" in line for line in script)


@pytest.mark.parametrize("debug, args", [
    ({}, "{}"),
    ({"jlink_flash_device": None}, "{}"),
    ({"jlink_flash_device": "PART"}, "{jlink_flash_device: null}"),
])
def test_a_ram_only_project_without_an_mram_device_is_refused(tmp_path, monkeypatch, debug, args):
    paths = _ram_only(tmp_path, monkeypatch, debug, args)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert rc == 1 and _codes(issues) == ["flash.raw-invalid"] and jl.scripts == []
    assert "jlink_flash_device" in data["entries"][0]["message"]


def test_a_raw_write_with_two_slices_still_asks_for_the_core(tmp_path, monkeypatch):
    paths = _ram_only(tmp_path, monkeypatch, {"jlink_flash_device": "PART"})
    rc, _d, issues, _l, _s = flash_cmd._run(
        app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"), board_yaml=None,
        core=None, helper=None, dry_run=True, skip_missing_tools=False, capture=True,
        cwd=str(tmp_path), raw=tuple(_specs(paths)),
    )
    assert rc == 1 and _codes(issues) == ["flash.raw-invalid"] and "--core" in issues[0].message


@pytest.mark.parametrize("chip, written", [("0x4C013477", True), ("0x0BE12477", False)])
def test_a_raw_write_with_a_ram_only_project_checks_the_chip_first(
    tmp_path, monkeypatch, chip, written,
):
    paths = _ram_only(tmp_path, monkeypatch, {"jlink_flash_device": "PART"})
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", _real_preflight)
    jl = FakeJlink(monkeypatch, halt_out=f"Found SW-DP with ID {chip}\n" + HALTED + DONE,
                   write_out=f"Found SW-DP with ID {chip}\n" + HALTED + LOADED + DONE)
    jl.blobs = [p.read_bytes() for p in paths]
    rc, data, issues, _l, _s = _run(tmp_path, _specs(paths))
    assert data["entries"][0]["jlink"]["idCheck"]["dpidr"] == chip
    assert any("loadbin" in s for s in jl.scripts) is written
    assert (rc == 0) is written, issues
