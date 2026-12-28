# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash` says when J-Link reset the board on its own (connect under reset). Only a report:
the sessions, their scripts, the exit code and the entry's own error stay the same. The board and J-Link are
simulated."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_reset_fallback
from tan.commands.flash_sessions import OwnReset
from tests.commands import jlink_double
from tests.commands import test_flash_boot_list as boot_list
from tests.commands import test_flash_raw as raw
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED, NOT_HALTED
from tests.commands.test_flash_halted_read import _zeros
from tests.commands.test_flash_sector_guard import (
    APP_AT, JLink, _change_before, _codes, _flash, _issue, _jlink, _kind,
)
from tests.commands.test_flash_write_guard import _two_slices

CODE = "flash.reset-fallback"
MARK = "Attach to CPU failed. Executing connect under reset.\n"
CONNECT = "J-Link>connect\n"
NAMES = {"read": "halt check", "write": "MRAM write", "boot": "boot check", "compare": "read-back"}
FULL = list(NAMES)
CAUSE = ("J-Link could not connect to the core and reset the board on its own (connect under reset, in the {}), "
         "so Linux, if it was running, restarted too")
DURING = " and may have been starting during the write"
COMPARED = "tan compared the data with the chip, so no second flash is needed."
AFTER = "The write was finished before that, so this reset is no reason to write again."
NOTHING = "Nothing was written for this entry: follow its error."
FOLLOW = "Follow the error of this entry and keep the board switched on."
THERE = "Follow the error of this entry."
UNREAD = ("tan could not compare the data with the chip: follow the message about that, and do not write again "
          "only because of this.")
DUMP = ("tan did not compare the data with the chip. To compare it without another write, read it with `tan "
        "probe dump ADDR LENGTH --out FILE{}`. If it differs, keep the board switched on and run the same command "
        "again.")
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
posix = pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")


def _resets_in(*kinds, then=None):
    """J-Link connects under reset in every session of these `kinds`. `then` changes the text further."""
    def after(n, script, board, text):
        if _kind(script) in kinds:
            assert CONNECT in text
            text = text.replace(CONNECT, CONNECT + MARK, 1)
        return (then and then(n, script, board, text)) or text
    return after


def _said(out, n=0):
    """The warning without the ID of the entry, and it is in the text too."""
    issue = _issue(out, CODE)
    assert issue.severity == "warning" and issue.message in out[3]
    return issue.message.removeprefix(f"{out[1]['entries'][n]['id']}: ")


def _field(*sessions):
    return {"resetPin": 0, "connectUnderReset": len(sessions), "sessions": list(sessions)}


# ── Flow D ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kinds, where, during, step", [
    (["read"], "halt check", DURING, COMPARED), (["write"], "MRAM write", DURING, COMPARED),
    (["boot"], "boot check", "", AFTER), (["compare"], "read-back", "", AFTER),
    (["boot", "compare"], "boot check and the read-back", "", AFTER),
    (FULL, "halt check, the MRAM write, the boot check and the read-back", DURING, COMPARED)])
def test_a_good_flash_reports_it_once(tmp_path, monkeypatch, kinds, where, during, step):
    fake = JLink(monkeypatch, after=_resets_in(*kinds))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and out[1]["entries"][0]["status"] == "ok"
    assert fake.kinds == FULL and sum("loadbin" in s for s in fake.scripts) == 1
    assert _jlink(out)["resetFallbacks"] == _field(*[NAMES[k] for k in kinds])
    assert _codes(out).count(CODE) == 1
    assert _said(out) == f"{CAUSE.format(where)}{during}. {step}"


def test_a_clean_flash_says_nothing(tmp_path, monkeypatch):
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == [] and "resetFallbacks" not in _jlink(out)


@pytest.mark.parametrize("version", ["v974", "v1016"])
def test_what_j_link_prints_after_the_last_reset_of_a_good_write_is_no_warning(tmp_path, monkeypatch, version):
    """The recorded answer to `r`: it has the same line several times in every good flash."""
    text = (FIXTURES / f"jlink_flowd_write_m55_he_{version}.txt").read_text(encoding="utf-8")
    recorded = text.partition("J-Link>r\n")[2].partition("J-Link>g\n")[0]
    assert recorded.count("connect under reset") >= 4
    JLink(monkeypatch, after=lambda _n, script, _b, said: (
        said.replace("J-Link>r\n", f"J-Link>r\n{recorded}") if "loadbin" in script else None))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and CODE not in _codes(out) and "resetFallbacks" not in _jlink(out)


def test_the_field_of_the_connection_stays_as_it_is(tmp_path, monkeypatch):
    JLink(monkeypatch)
    keys = [set(r) for r in _flash(tmp_path, monkeypatch)[1]["connection"]["attempts"]]
    (tmp_path / "2").mkdir()
    JLink(monkeypatch, after=_resets_in(*FULL))
    assert [set(r) for r in _flash(tmp_path / "2", monkeypatch)[1]["connection"]["attempts"]] == keys


def test_every_round_before_the_write_counts(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, before=_change_before(1), after=_resets_in("read"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", *FULL]
    assert _jlink(out)["resetFallbacks"] == _field("halt check", "halt check")
    assert _said(out) == f"{CAUSE.format('halt check')}{DURING}. {COMPARED}"


def test_a_reset_in_the_extra_read_of_the_boot_list(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=boot_list._board(*boot_list.NOW))
    change = boot_list._change(boot_list.CRC, boot_list.ZERO, 0)

    def after(n, script, board, text):
        text = change(n, script, board, text) or text
        return text.replace(CONNECT, CONNECT + MARK, 1) if "list-" in script and "h\n" in script and n == 1 else text

    fake.after = after
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    assert out[0] == 0 and _jlink(out)["resetFallbacks"] == _field("boot list read")
    assert _said(out) == f"{CAUSE.format('boot list read')}{DURING}. {COMPARED}"


def test_a_board_that_cannot_be_compared_is_not_called_compared(tmp_path, monkeypatch):
    def unread(_n, script, _board, text):
        return text.replace("E000EDF0 = ", "x ") if _kind(script) == "compare" else None

    JLink(monkeypatch, after=_resets_in("read", then=unread))
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"readback": True})
    assert out[0] == 0 and _jlink(out)["freshReadback"]["state"] == "unreachable"
    assert "flash.readback-fresh-unconfirmed" in _codes(out)
    assert _said(out) == f"{CAUSE.format('halt check')}{DURING}. {UNREAD}"


def test_a_failed_halt_check_keeps_its_error_first(tmp_path, monkeypatch):
    def running(_n, _script, _board, text):
        return text.replace("00130003", "01010001")

    results = []
    for number, kinds in enumerate([(), ("read",)]):
        fake = JLink(monkeypatch, after=_resets_in(*kinds, then=running))
        (tmp_path / str(number)).mkdir()
        out = _flash(tmp_path / str(number), monkeypatch)
        assert out[0] == 1 and "write" not in fake.kinds
        results.append((fake.kinds, _codes(out), out))
    (clean, codes, _), (now, more, out) = results
    assert now == clean and [c for c in more if c != CODE] == codes and more[0] == codes[0] != CODE
    assert _jlink(out)["resetFallbacks"] == _field(*["halt check"] * len(now))
    assert _said(out) == f"{CAUSE.format('halt check')}. {NOTHING}"


def test_a_failed_write_keeps_its_error_first(tmp_path, monkeypatch):
    JLink(monkeypatch, after=_resets_in("write"),
          stop_at=lambda line: line.startswith("verifybin") and "new-" in line)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and out[2][0].severity == "error" and CODE in _codes(out)[1:]
    assert _jlink(out)["resetFallbacks"] == _field("MRAM write")
    assert _jlink(out)["failedWrite"]["state"] == "matches"  # so the error does not say to keep it on
    assert _said(out) == f"{CAUSE.format('MRAM write')}{DURING}. {THERE}"


def test_the_read_after_a_failed_write_counts_too(tmp_path, monkeypatch):
    """It writes its results to a block of its own (`flash_write_guard._explain`)."""
    fake = JLink(monkeypatch, stop_at=lambda line: line.startswith("verifybin") and "new-" in line,
                 after=lambda _n, script, _b, text: (
                     text.replace(CONNECT, CONNECT + MARK, 1) if "compare" in _kind(script) else None))
    out = _flash(tmp_path, monkeypatch)
    reads = [k for k in fake.kinds if "compare" in k]
    assert out[0] == 1 and reads
    assert _jlink(out)["resetFallbacks"] == _field(*["read-back"] * len(reads))
    assert _said(out) == f"{CAUSE.format('read-back')}. {THERE}"


def test_a_good_write_that_reads_back_other_data_is_not_called_unwritten(tmp_path, monkeypatch):
    def wrong(_n, script, board, _text):
        if "compare" in _kind(script):
            _zeros(script, APP_AT)

    JLink(monkeypatch, after=_resets_in("read", then=wrong))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _codes(out)[0] == "flash.readback-mismatch"
    assert _said(out) == f"{CAUSE.format('halt check')}{DURING}. {FOLLOW}"


# ── several entries ─────────────────────────────────────────────────────────


def test_nothing_is_carried_to_the_next_entry(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    first = _resets_in("read")
    fake = JLink(monkeypatch, after=lambda n, *a: first(n, *a) if n < 4 else None)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == FULL * 2 and _codes(out).count(CODE) == 1
    assert _jlink(out, 0)["resetFallbacks"] == _field("halt check")
    assert "resetFallbacks" not in _jlink(out, 1)


def test_an_entry_that_is_refused_early_inherits_nothing(tmp_path, monkeypatch):
    """The second entry has a device name that tan refuses before it starts any J-Link."""
    written = Path.write_text

    def bad_device(self, text, *a, **k):
        if self.name == "system-manifest.yaml":
            head, name, tail = text.partition("PART_PROFILE")
            assert name and "PART_PROFILE" in tail
            text = f'{head}"PART;PROFILE"{tail}'
        return written(self, text, *a, **k)

    monkeypatch.setattr(Path, "write_text", bad_device)
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, after=_resets_in("read"))
    out = _flash(tmp_path, monkeypatch)
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "failed"] and fake.kinds == FULL
    assert _jlink(out)["resetFallbacks"] == _field("halt check")
    assert "resetFallbacks" not in out[1]["entries"][1].get("jlink", {}) and _codes(out).count(CODE) == 1


# ── `--raw` ─────────────────────────────────────────────────────────────────


def _raw(tmp_path, monkeypatch, where=(), change=lambda _kind, out, _seen: out, **kw):
    """`where`: the sessions in which J-Link connects under reset. `change` can replace an outcome, also that
    of a list of the probes (kind `list`); `seen`: the kinds of the sessions so far."""
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    given = {k: kw.pop(k) for k in ("write_out", "write_rc", "halt_out", "read_back") if k in kw}
    fake = raw.FakeJlink(monkeypatch, **given)
    fake.blobs, seen = blobs, []

    def start(argv, script, *a, **k):
        out = fake._spawn(argv, script, *a, **k)
        if "ShowEmuList" in script:
            return change("list", out, seen)
        kind = ("write" if "loadbin" in script else "compare" if "savebin" in script else "read")
        seen.append(kind)
        out = change(kind, out, seen)
        return replace(out, stdout=CONNECT + MARK + out.stdout) if kind in where else out

    jlink_double.put(monkeypatch, start)
    return raw._run(tmp_path, raw._specs(paths), **kw), seen


@posix
@pytest.mark.parametrize("where", [["read"], ["write"], ["read", "write"]])
def test_a_raw_write_without_a_compare_names_the_dump(tmp_path, monkeypatch, where):
    out, seen = _raw(tmp_path, monkeypatch, where)
    assert out[0] == 0 and seen == ["read", "write"]
    names = [NAMES[k] for k in where]
    assert _jlink(out)["resetFallbacks"] == _field(*names)
    option = f" --probe-usb-path {raw.USB}"  # the run chose the probe with it
    assert _said(out) == f"{CAUSE.format(' and the '.join(names))}{DURING}. {DUMP.format(option)}"


@pytest.mark.parametrize("probe, option", [
    ({"source": "cli-usb-path", "usbPath": "3-4.2", "serial": "1"}, " --probe-usb-path 3-4.2"),
    ({"source": "cli-serial", "usbPath": "3-4.2", "serial": "1"}, " --probe-serial 1"),
    ({"source": "unpinned", "usbPath": "3-4.2", "serial": "1"}, ""), (None, "")])
def test_the_dump_gets_the_probe_option_only_when_the_run_had_one(probe, option):
    assert _note("ok", {}, probe).endswith(DUMP.format(option))


def _note(status, jlink, probe=None):
    sessions = SimpleNamespace(take_resets=lambda: [
        OwnReset("MRAM write", {"resetPin": 0, "connectUnderReset": 1}, True)])
    entry = SimpleNamespace(id="m55_he", status=status, probe=probe, extra={"jlink": jlink})
    (issue,) = flash_reset_fallback.notes(entry, sessions)
    return issue.message


@pytest.mark.parametrize("backup, step", [
    ({"state": "open"}, FOLLOW), ({"state": "closed"}, NOTHING), ({}, NOTHING)])
def test_an_open_backup_is_never_called_nothing_written(backup, step):
    """Then only J-Link says that nothing was written."""
    said = _note("failed", {"haltBeforeWrite": {"written": "nothing"}, "backup": backup})
    assert said.endswith(step) and (DURING in said) == (step == FOLLOW)


@posix
@pytest.mark.parametrize("where, during, step", [
    (["read"], DURING, COMPARED), (["write"], DURING, COMPARED), (["compare"], "", AFTER)])
def test_a_raw_write_that_was_read_back(tmp_path, monkeypatch, where, during, step):
    out, seen = _raw(tmp_path, monkeypatch, where, readback=True)
    assert out[0] == 0 and seen == ["read", "write", "compare"]
    assert _said(out) == f"{CAUSE.format(NAMES[where[0]])}{during}. {step}"


@posix
def test_a_clean_raw_write_says_nothing(tmp_path, monkeypatch):
    out, _seen = _raw(tmp_path, monkeypatch, readback=True)
    assert out[0] == 0 and CODE not in _codes(out) and "resetFallbacks" not in _jlink(out)


@posix
def test_a_raw_write_that_was_refused(tmp_path, monkeypatch):
    out, seen = _raw(tmp_path, monkeypatch, ["read"], halt_out=NOT_HALTED + DONE)
    assert out[0] == 1 and set(seen) == {"read"} and _codes(out)[0] == "flash.raw-failed"
    assert _said(out) == f"{CAUSE.format('halt check')}. {NOTHING}"


@posix
def test_a_raw_write_that_failed(tmp_path, monkeypatch):
    out, seen = _raw(tmp_path, monkeypatch, ["write"], write_out=HALTED + LOADED + DONE, write_rc=1)
    assert out[0] == 1 and seen.count("write") == 1 and _codes(out)[0] == "flash.raw-failed"
    assert _jlink(out)["failedWrite"]["state"] == "matches"  # so the error says to power-cycle the board
    assert _said(out) == f"{CAUSE.format('MRAM write')}{DURING}. {THERE}"
