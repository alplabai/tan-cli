# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1756: `tan flash --ram` loads nothing into the core with the DTCM of the other one, and the
halt check before an MRAM write reports which core it halted. No hardware."""
from __future__ import annotations

import os
import types

import pytest

from tan.commands import build_output, core_sizes, flash_cmd
from tan.commands.flash_read_session import HALT
from tan.core import core_proof
from tests.commands import test_flash_raw as raw
from tests.commands.flow_d_transcripts import DONE, HALTED
from tests.commands.test_flash_ram import HALT_OUT, RELEASE_OUT, _codes
from tests.commands.test_flash_ram import DONE as RAM_DONE
from tests.commands.test_flash_ram_no_bus_read import _go
from tests.commands.test_flash_ram_session_retry import _kinds
from tests.commands.test_flash_write_guard import DP, GOOD_CHECK, _entry, _sessions
from tests.commands.test_flash_write_guard import _kinds as flow_d_kinds
from tests.core.test_core_proof import BANKS, SIZES, halted

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

PROBE = "S/N: 600000000\n"
READ = f"J-Link>{core_proof.READ_LINE}\n"
UNREAD = READ + "Could not read memory.\n"
HE_WORD, HP_WORD = (READ + f"E001E014 = {word} \n" for word in ("00000049", "00000059"))
WRONG = (
    "ram_run[m55_he]: nothing was loaded, because the halted core is the M55-HP and not the M55-HE "
    "(its DTCM has 1024 KB, and that of the M55-HE has 256 KB). Check that the project is for the "
    "connected module; if it is, tan cannot use `--ram` on it, so build the program for the flash "
    "memory and write it with `tan flash`.")
NOTHING = {"state": "not-proven", "core": None, "dtcmcr": None, "dtcmKb": None}


def _halt(answer, status=0):
    end = "J-Link>exit\n\n" if not status else "\n"
    return PROBE + HALT_OUT.partition("J-Link>exit")[0] + answer + end + RAM_DONE, status


# ── --ram ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_ram_loads_into_the_core_with_the_size_of_the_he(tmp_path, monkeypatch, version):
    text = PROBE + halted(version, "he").partition("J-Link>si SWD\n")[2]
    jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, halt=[(text, 0)])
    assert rc == 0, entry["message"]
    assert _kinds(jl) == ["preflight", "check", "halt", "load"]
    assert entry["ram"]["haltCheck"]["coreProof"] == {
        "state": "proven", "core": "m55_he", "expectedCore": "m55_he", "dtcmcr": "0x00000049",
        "dtcmKb": 256}


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_ram_refuses_the_size_of_the_hp_and_lets_the_core_run(tmp_path, monkeypatch, version):
    """The banner names the port of the HE all the same: on an AEN301 to AEN701 nobody measured it."""
    text = PROBE + halted(version, "hp").partition("J-Link>si SWD\n")[2]
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, halt=[(text, 0)])
    assert rc == 1 and entry["message"] == WRONG
    assert _codes(issues) == ["flash.ram-core-mismatch"]
    assert _kinds(jl) == ["preflight", "check", "halt", "release"]
    assert entry["ram"]["haltCheck"]["halted"] is True and "loaded" not in entry["ram"]
    assert entry["ram"]["haltCheck"]["coreProof"]["state"] == "other-core"


def test_ram_says_when_the_other_core_may_still_be_halted(tmp_path, monkeypatch):
    _jl, _rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, halt=[_halt(HP_WORD)], release=[(PROBE + HALT_OUT, 0)])
    assert entry["message"] == (
        WRONG + " The program on the board may still be halted, and `tan reset` starts it again.")


def _blind(text):
    """The banner without the line that proves the port: `--assume-he` replaces that evidence."""
    return text.replace("AP map detection skipped. User specified AP map and usage.\n", "")


@pytest.mark.parametrize("word, loads", [(HE_WORD, True), (UNREAD, True), (HP_WORD, False)])
def test_assume_he_does_not_cover_the_size_of_the_hp(tmp_path, monkeypatch, word, loads):
    check = PROBE + _blind(HALT_OUT.partition("J-Link>halt\n")[0]) + RAM_DONE
    text, status = _halt(word)
    jl, _rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, silicon="alif:ensemble:e4", assume_he=True,
        check=[(check, 0)], halt=[(_blind(text), status)],
        release=[(PROBE + _blind(RELEASE_OUT), 0)])
    assert entry["ram"]["coreCheck"]["assumed"] is True
    assert ("load" in _kinds(jl)) is loads
    if not loads:
        assert _codes(issues) == ["flash.ram-core-mismatch"] and entry["message"] == WRONG


@pytest.mark.parametrize("answer, status", [
    ("", 0), (UNREAD, 0), (UNREAD, 1),  # `-ExitOnError 1` can end the script there
    (READ + "ERROR: words of a new version\n", 1),
    (READ + "E001E014 = FFFFFFFF \n", 0), (READ + "E001E014 = 00000051 \n", 0),
])
def test_ram_goes_on_as_before_without_a_proof(tmp_path, monkeypatch, answer, status):
    jl, rc, entry, issues, data = _go(tmp_path, monkeypatch, halt=[_halt(answer, status)])
    assert rc == 0, entry["message"]
    assert _kinds(jl) == ["preflight", "check", "halt", "load"] and data["connection"]["cause"] is None
    assert entry["ram"]["haltCheck"]["coreProof"]["state"] == "not-proven"
    assert not {"flash.ram-session-retried", "flash.ram-failed"} & set(_codes(issues))


def test_a_failed_last_read_does_not_hide_a_halt_that_is_not_proven(tmp_path, monkeypatch):
    text, _status = _halt(UNREAD, 1)
    jl, rc, _e, _i, _d = _go(
        tmp_path, monkeypatch, halt=[(text.replace("E000EDF0 = 00130003", "E000EDF0 = 00110001"), 1)])
    assert rc == 1 and "load" not in _kinds(jl)


@pytest.mark.parametrize("word", [HE_WORD, HP_WORD])
def test_ram_loads_nothing_when_the_value_was_read_and_j_link_still_failed(
        tmp_path, monkeypatch, word):
    """Something else failed, and nothing says what."""
    jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, halt=[_halt(word, 1)])
    assert rc == 1 and "load" not in _kinds(jl) and "loaded" not in entry["ram"]
    assert entry["ram"]["haltCheck"]["halted"] is False


# ── the halt check before an MRAM write ─────────────────────────────────────

WARNED = "flash.other-core-halted"
DEVICE = "AE822FA0E5597LS0_M55_HE"
ARGS = (f'{{jlink_flash_device: {DEVICE}, slot0_load_address: "0x80010000", atoc: atoc.bin, '
        'atoc_address: "0x8057F5B0", confirm: true, atoc_unqueryable: true}')


def _check(answer, status=0):
    end = DONE if not status else "\nScript processing completed.\n"
    return flash_cmd._Outcome(
        success=status == 0, stdout=DP + "J-Link>connect\n" + HALTED + answer + end, returncode=status)


@pytest.mark.parametrize("answer, status, proof", [
    (HE_WORD, 0, {"state": "proven", "core": "m55_he", "dtcmcr": "0x00000049", "dtcmKb": 256}),
    (HP_WORD, 0, {"state": "other-core", "core": "m55_hp", "dtcmcr": "0x00000059", "dtcmKb": 1024}),
    ("", 0, NOTHING), (UNREAD, 0, NOTHING), (UNREAD, 1, NOTHING),
])
def test_flow_d_only_reports_the_core(tmp_path, monkeypatch, answer, status, proof):
    """The slice is the M55-HP and the device is that of the HE: the device counts."""
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: SIZES)
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARGS, halt=_check(answer, status))
    assert out[0] == 0, _entry(out)["message"]
    assert flow_d_kinds(seen) == ["halt", "write", "boot", "read"]  # the same starts as before
    jlink = _entry(out)["jlink"]
    assert jlink["haltCheck"]["coreProof"] == {**proof, "expectedCore": "m55_he"}
    halts = [r for r in out[1]["connection"]["attempts"] if r["session"] == HALT]
    assert [(r["outcome"], r["returncode"]) for r in halts] == [("ok", status)]
    halt, write = seen[0][1].splitlines(), seen[1][1]
    assert halt[-3:] == ["mem32 0xE000EDF0, 0x1", core_proof.READ_LINE, "exit"]
    assert core_proof.READ_LINE not in write
    warned = [i.message for i in out[2] if i.code == WARNED]
    assert len(warned) == (proof["state"] == "other-core")
    assert all("a program on the M55-HE may run while J-Link writes" in text for text in warned)


@pytest.mark.parametrize("word", [HE_WORD, HP_WORD])
def test_flow_d_writes_nothing_when_the_value_was_read_and_j_link_still_failed(
        tmp_path, monkeypatch, word):
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: SIZES)
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARGS, halt=_check(word, 1))
    assert out[0] == 1 and "write" not in flow_d_kinds(seen)
    halts = [r for r in out[1]["connection"]["attempts"] if r["session"] == HALT]
    assert halts and all(r["outcome"] != "ok" for r in halts)
    assert WARNED not in _codes(out[2])  # nothing was written


@pytest.mark.parametrize("answer, at", [
    (READ, " at its last read, `mem32 0xE001E014, 0x1`"),  # no word about it
    (HE_WORD, " at its last read, `mem32 0xE001E014, 0x1`"),
    (HE_WORD + "J-Link>exit\n", ""), ("", "")])
def test_flow_d_names_the_read_at_which_j_link_stopped(tmp_path, monkeypatch, answer, at):
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: SIZES)
    _seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARGS, halt=_check(answer, 1))
    assert out[0] == 1
    assert f"The halt check failed{at}, so tan wrote nothing for this entry." in _entry(out)["message"]


def test_flow_d_still_refuses_a_failed_halt_with_a_failed_last_read(tmp_path, monkeypatch):
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: SIZES)
    bad = _check(UNREAD, 1)
    bad = flash_cmd._Outcome(success=False, returncode=1,
                             stdout=bad.stdout.replace("00130003", "00110003"))
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARGS, halt=bad)
    assert out[0] == 1 and "write" not in flow_d_kinds(seen)
    assert _entry(out)["jlink"]["haltCheck"]["coreProof"] == {**NOTHING, "expectedCore": "m55_he"}


def test_a_device_without_a_core_in_its_name_proves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: SIZES)
    good = flash_cmd._Outcome(
        success=True, stdout=GOOD_CHECK.stdout.replace("J-Link>exit", HE_WORD + "J-Link>exit"),
        returncode=0)
    _seen, out = _sessions(tmp_path, monkeypatch, halt=good)
    proof = _entry(out)["jlink"]["haltCheck"]["coreProof"]
    assert (proof["state"], proof["core"], proof["expectedCore"]) == ("not-proven", "m55_he", None)


class RawJlink(raw.FakeJlink):
    """`answer` and `status`: how the halt check ends."""

    def __init__(self, monkeypatch, answer, status=0):
        super().__init__(monkeypatch)
        self.checked = _check(answer, status)

    def _spawn(self, argv, script, *a, **k):
        out = super()._spawn(argv, script, *a, **k)
        return self.checked if raw.is_halt_check(script) else out


def _raw(tmp_path, monkeypatch, answer, status=0):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("PART", DEVICE), encoding="utf-8")
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: SIZES)
    jl = RawJlink(monkeypatch, answer, status)
    return jl, *raw._run(tmp_path, raw._specs(paths))


@pytest.mark.parametrize("word, status, state", [
    (HE_WORD, 0, "proven"), (HP_WORD, 0, "other-core"), (UNREAD, 1, "not-proven")])
def test_raw_only_reports_the_core(tmp_path, monkeypatch, word, status, state):
    jl, rc, data, issues, _l, _s = _raw(tmp_path, monkeypatch, word, status)
    assert rc == 0 and jl.kinds() == ["write"] and len(jl.halt_checks) == 1
    assert data["entries"][0]["jlink"]["haltCheck"]["coreProof"]["state"] == state
    assert (WARNED in _codes(issues)) is (state == "other-core")


@pytest.mark.parametrize("word", [HE_WORD, HP_WORD])
def test_raw_writes_nothing_when_the_value_was_read_and_j_link_still_failed(
        tmp_path, monkeypatch, word):
    jl, rc, _data, issues, _l, _s = _raw(tmp_path, monkeypatch, word, 1)
    assert rc == 1 and "write" not in jl.kinds() and WARNED not in _codes(issues)


# ── the sizes ───────────────────────────────────────────────────────────────


def test_the_sizes_come_from_the_variant_of_the_sku(tmp_path, monkeypatch):
    (tmp_path / "metadata").mkdir()
    variants = [{"order_code": "OTHER"}, {"order_code": "V", "sram_banks_kb": dict(BANKS)}]
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc",
                        lambda *_a, **_k: ("alif:ensemble:e4", "V", variants, 0, []))
    assert core_sizes.from_sdk(str(tmp_path), "S") == SIZES
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc", lambda *_a, **_k: None)
    assert core_sizes.from_sdk(str(tmp_path), "S") == {}
    assert core_sizes.from_sdk(None, "S") == {} and core_sizes.from_sdk(str(tmp_path), "") == {}


@pytest.mark.parametrize("present, silicon, sdk, known", [
    (False, None, {}, True),  # no manifest: the values measured on the E8
    (True, "alif:ensemble:e8", {}, True),  # an E8 that this SDK does not describe
    (True, "alif:ensemble:e4", {}, False),  # never the values of another chip
    (True, "alif:ensemble:e4", SIZES, True),
])
def test_where_probe_regs_takes_the_sizes_from(monkeypatch, present, silicon, sdk, known):
    monkeypatch.setattr(core_sizes, "from_sdk", lambda _root, _sku: sdk)
    monkeypatch.setattr(build_output, "resolve_metadata_sdk_root", lambda *_a: None)
    run = types.SimpleNamespace(where=(".", None), part=("S", None), report={
        "manifestPresent": present, "apPin": {"silicon": silicon}})
    assert core_sizes.for_probe(run) == (SIZES if known else {})
