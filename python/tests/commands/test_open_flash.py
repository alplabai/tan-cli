# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: `tan reset` and `tan flash --ram` ask once while an earlier flash of the board may be
incomplete. No hardware. The state folder is that of the test (`conftest._own_flash_backup_store`)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, flash_options, flash_raw, open_flash, other_core_notes
from tan.commands import reset_confirm
from tan.core import flash_backup as backup
from tan.core import open_flash_question as words
from tan.core.jlink_probe import JLinkProbe
from tan.core.sector_pad import Region
from tests.commands import test_flash_ram as ram
from tests.commands import test_reset_command as reset

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")
reset_env = reset.env
CODE, FLAG = "flash.earlier-flash-open", "--allow-incomplete-flash"


def record(serial=None, usb_path=None, *, runs=False, entry="m55_he", **kw):
    """A flash that did not end well; `runs`: nobody knows whether its J-Link has ended."""
    made = backup.save_record(
        backup.default_store(os.environ), entry, [(Region("atoc", 0x80300A50, 16), b"\1" * 16)],
        {0x80300000: b"\x33" * 0x4000}, probe_serial=serial, usb_path=usb_path, **kw)
    return made if runs else backup.set_jlink_may_run(made, False)


class Command:
    """One of the two commands, through the real command line."""

    def __init__(self, name, folder, jlink, serial, work):
        self.name, self.folder, self.jlink, self.serial, self.work = name, folder, jlink, serial, work
        self.asked: list[str] = []

    def run(self, *more, text=False):
        args = {"reset": ["reset", "--probe-usb-path", "3-4.2", "--project", str(self.folder)],
                "ram": ["flash", "--ram", "--confirm", "--core", "m55_he", "--probe-serial", self.serial,
                        "--project", str(self.folder), "--sdk-root", str(self.folder / "sdk")]}[self.name]
        done = CliRunner().invoke(app, [*args, *more, *([] if text else ["--format", "json"])])
        return (done.exit_code, done.output) if text else (done.exit_code, json.loads(done.stdout))

    def worked(self):
        return any(self.work in script for script in self.jlink.scripts)

    def facts(self, body):
        return (body["data"] if self.name == "reset" else body["data"]["entries"][0]).get("earlierFlash")


@pytest.fixture(params=["reset", "ram"])
def command(request, tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX executables / filenames")
    if request.param == "reset":
        folder = request.getfixturevalue("reset_env")
        return Command("reset", folder, reset.FakeJlink(monkeypatch), reset.SERIAL, "r0")
    ram._setup(tmp_path, monkeypatch)
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [JLinkProbe("3-4.2", ram.SERIAL)])
    return Command("ram", tmp_path, ram.FakeJlink(monkeypatch), ram.SERIAL, "loadbin")


@pytest.fixture
def answers(monkeypatch, command):
    """A person at the terminal, who types this."""
    def give(answer):
        monkeypatch.setattr(flash_options, "can_prompt", lambda **kw: not any(kw.values()))

        def typed(_seconds):
            assert command.jlink.scripts == [] and getattr(command.jlink, "listings", []) == []
            command.asked.append(answer)
            return answer
        monkeypatch.setattr(flash_options, "read_line", typed)
    return give


def codes(body):
    return [i["code"] for i in body["issues"]]


def without_times(body):
    """What must be the same in two runs."""
    return body["ok"], body["exitCode"], codes(body), [i["message"] for i in body["issues"]]


# ── no question ─────────────────────────────────────────────────────────────


def test_nothing_changes_without_an_open_record(command, answers):
    answers("no\n")
    rc, body = command.run()
    assert rc == 0 and command.worked() and command.facts(body) is None and CODE not in codes(body)
    assert command.asked == []


@pytest.mark.parametrize("state", ["done", "write-good", "another board"])
def test_a_record_that_does_not_count_is_no_question(command, state):
    made = record("000999000777" if state == "another board" else command.serial)
    if state == "write-good":
        backup.set_write_good(made, True)
    elif state == "done":
        backup.mark_done(made)
    rc, body = command.run()
    assert rc == 0 and command.worked() and command.facts(body) is None


def test_no_state_folder_is_no_question(monkeypatch):
    def none(*_a, **_k):
        raise backup.StoreError("there is no folder")
    monkeypatch.setattr(backup, "default_store", none)
    assert open_flash.find(words.RESET, "1", None) is None


# ── the question ────────────────────────────────────────────────────────────


def test_a_script_stops_before_any_jlink(command):
    made = record(command.serial, "3-4.2")
    rc, body = command.run()
    assert rc == 1 and body["ok"] is False and codes(body)[0] == CODE
    assert command.jlink.scripts == [] and getattr(command.jlink, "listings", []) == []
    said = body["issues"][0]["message"]
    assert "An earlier `tan flash` of m55_he did not end well" in said and str(made.path) in said
    assert "run that `tan flash` again first" in said and said.endswith(f"add `{FLAG}`.")
    facts = command.facts(body)
    assert facts["folder"] == str(made.path) and facts["entry"] == "m55_he"
    assert facts["answer"] is None and facts["answerFrom"] is None and facts["question"] in said
    assert backup.load_record(made.path) == made


@pytest.mark.parametrize("option", ["--non-interactive", "--ci"])
def test_an_option_that_forbids_the_question(command, answers, option):
    record(command.serial)
    answers("yes\n")
    rc, said = command.run(option, text=True)
    assert rc == 1 and command.asked == [] and not command.worked() and f"add `{FLAG}`." in said


@pytest.mark.parametrize("typed,why", [
    ("no\n", "because the answer was not yes"), ("y\n", "because the answer was not yes"),
    ("\n", "because the answer was not yes"), (None, "because there was no answer in 120 seconds")])
def test_only_yes_goes_on(command, answers, typed, why):
    made = record(command.serial)
    answers(typed)
    rc, said = command.run(text=True)
    assert rc == 1 and command.asked == [typed] and command.jlink.scripts == []
    assert "Type yes. Anything else, or no answer in 120 seconds, stops:" in said and why in said
    assert backup.load_record(made.path) == made


def test_yes_goes_on_as_before_and_is_asked_once(command, answers):
    made = record(command.serial)
    answers("yes\n")
    rc, said = command.run(text=True)
    assert rc == 0 and command.asked == ["yes\n"] and command.worked()
    assert CODE not in said and backup.load_record(made.path) == made


def test_the_flag_goes_on_as_before(command):
    _rc, before = command.run()
    sent, command.jlink.scripts[:] = len(command.jlink.scripts), []
    made = record(command.serial)
    rc, body = command.run(FLAG)
    assert rc == 0 and without_times(body) == without_times(before)
    assert len(command.jlink.scripts) == sent and backup.load_record(made.path) == made
    facts = command.facts(body)
    assert (facts["answer"], facts["answerFrom"]) == ("yes", "flag")


# ── the earlier J-Link comes first ──────────────────────────────────────────


@pytest.mark.parametrize("flag", [[], [FLAG]])
def test_a_jlink_that_may_still_write_is_refused_first(command, answers, flag):
    record(command.serial, runs=True, wrapper=True)
    answers("yes\n")
    rc, body = command.run(*flag)
    assert rc == 1 and codes(body)[0] == "flash.jlink-still-running"
    assert command.asked == [] and not command.worked() and command.facts(body) is None


# ── which board ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("serial,path,names", [
    (None, None, "a J-Link that tan could not name"), (None, "9-9", "USB port 9-9")])
def test_a_record_that_can_be_of_any_board_says_so(command, serial, path, names):
    record(serial, path)
    rc, body = command.run()
    said = body["issues"][0]["message"]
    assert rc == 1 and codes(body)[0] == CODE
    assert f"That flash used {names}, and tan cannot tell whether it was this board." in said


def test_a_run_without_a_name_for_its_probe_asks_about_every_record():
    record("000999000777", "9-9")
    what, _facts = open_flash.find(words.RESET, None, None)
    assert "J-Link 000999000777 at USB port 9-9, and tan cannot tell whether" in what


def test_the_same_probe_at_another_port_is_the_same_board(command):
    record(command.serial, "9-9")
    rc, body = command.run()
    said = body["issues"][0]["message"]
    assert rc == 1 and "cannot tell" not in said
    assert f" That flash used J-Link {command.serial} at USB port 9-9, and this run uses USB port 3-4.2. " in said


@pytest.mark.parametrize("theirs,ours,says", [
    ("3-4.2", "3-4.2", None), (None, "3-4.2", None), ("9-9", None, " at USB port 9-9. Keep")])
def test_a_port_is_named_only_when_the_record_has_another_one(theirs, ours, says):
    record("000999000001", theirs)
    what, _facts = open_flash.find(words.RESET, "999000001", ours)
    assert says in what if says else "That flash used" not in what


def test_the_newest_open_record_is_the_one_in_the_question(command):
    record(command.serial, entry="m55_hp")
    newest = record(command.serial)
    assert command.facts(command.run()[1])["folder"] == str(newest.path)


@pytest.mark.parametrize("serial,asks", [("ours", True), ("000999000777", False), (None, True)])
def test_a_record_that_tan_cannot_read(command, serial, asks):
    made = record(command.serial)
    raw = {"probeSerial": command.serial if serial == "ours" else serial} if serial else {}
    (Path(made.path) / backup.MANIFEST).write_text(json.dumps(raw), encoding="utf-8")
    rc, body = command.run()
    if asks:
        said = body["issues"][0]["message"]
        assert rc == 1 and codes(body)[0] == CODE and not command.worked()
        assert "tan cannot read the record of an earlier flash" in said and str(made.path) in said
        assert command.facts(body)["folder"] == str(made.path)
    else:
        assert rc == 0 and command.worked()


# ── the option ──────────────────────────────────────────────────────────────


def test_the_flag_is_refused_without_ram(tmp_path):
    done = CliRunner().invoke(app, ["flash", FLAG, "--project", str(tmp_path)])
    assert done.exit_code == 2 and "only means something with --ram" in " ".join(
        done.output.replace("│", " ").split())


@posix_only
def test_a_caller_that_cannot_answer_is_not_asked(tmp_path, monkeypatch):
    """`flash_cmd._run` without `old_data`, as tests and other code call it."""
    ram._setup(tmp_path, monkeypatch)
    ram.FakeJlink(monkeypatch)
    record(ram.SERIAL)
    rc, data, *_ = ram._run(tmp_path, probe_serial=ram.SERIAL, enumerate_probes=lambda: None)
    assert rc == 0 and "earlierFlash" not in data["entries"][0]


@posix_only
@pytest.mark.parametrize("more", [["--dry-run"], []])
def test_a_preview_does_not_ask(tmp_path, monkeypatch, more):
    ram._setup(tmp_path, monkeypatch)
    monkeypatch.delenv("ALP_FLASH_FORCE", raising=False)
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: None)
    jlink = ram.FakeJlink(monkeypatch)
    record(ram.SERIAL)
    done = CliRunner().invoke(app, [
        "flash", "--ram", "--core", "m55_he", "--project", str(tmp_path), "--sdk-root",
        str(tmp_path / "sdk"), "--format", "json", *more])
    assert jlink.scripts == [] and CODE not in codes(json.loads(done.stdout))


# ── only `tan reset` ────────────────────────────────────────────────────────


@posix_only
def test_the_console_is_not_opened_before_the_answer(reset_env, monkeypatch):
    reset.FakeJlink(monkeypatch)
    opened = []
    monkeypatch.setattr(reset_confirm, "open_console", lambda *_a: opened.append(1))
    record(reset.SERIAL)
    done = CliRunner().invoke(app, [
        "reset", "--probe-usb-path", "3-4.2", "--project", str(reset_env), "--confirm-console", "/dev/null",
        "--expect", "x", "--format", "json"])
    assert codes(json.loads(done.stdout)) == [CODE] and opened == []


@posix_only
def test_the_note_of_a_held_core_is_marked_only_after_the_pulse(reset_env, monkeypatch):
    reset.FakeJlink(monkeypatch)
    record(reset.SERIAL)
    names = (reset.SERIAL, "3-4.2")
    path = other_core_notes.halted(names, "m55_hp")
    monkeypatch.setattr(other_core_notes, "_own", set())
    sent = lambda: json.loads(path.read_text(encoding="ascii"))["resetSent"]  # noqa: E731
    args = ["reset", "--probe-usb-path", "3-4.2", "--project", str(reset_env)]
    assert CliRunner().invoke(app, args).exit_code == 1 and sent() is False
    assert CliRunner().invoke(app, [*args, FLAG]).exit_code == 0 and sent() is True


@posix_only
@pytest.mark.parametrize("lost", [True, False])
def test_a_reserved_place_is_checked_again_after_a_typed_yes(reset_env, monkeypatch, lost):
    jlink = reset.FakeJlink(monkeypatch)
    reset.as_wrapper(reset_env, monkeypatch)
    monkeypatch.setenv("JLINK_RUN_PLACE", "aen-evk-02")
    looks = []

    def held(_place, exe, _usb):
        looks.append(1)
        return ("another session has it." if lost and len(looks) > 1 else None), exe
    monkeypatch.setattr(flash_raw, "_reservation_refusal", held)
    monkeypatch.setattr(flash_raw, "reservation_refusal_when_seen", held)
    monkeypatch.setattr(flash_options, "can_prompt", lambda **_k: True)
    monkeypatch.setattr(flash_options, "read_line", lambda _s: "yes\n")
    record(reset.SERIAL)
    done = CliRunner().invoke(app, ["reset", "--probe-usb-path", "3-4.2", "--project", str(reset_env)])
    assert len(looks) == 2 and (done.exit_code, bool(jlink.scripts)) == ((1, False) if lost else (0, True))


# ── the texts ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command_name", [words.RESET, words.RAM])
def test_the_question_has_one_risk_one_step_and_one_question(command_name):
    made = record("000999000001", "3-4.2")
    what, _facts = open_flash.find(command_name, "000999000001", None)
    asked = words.ask(command_name, what, 120)
    assert asked.count("may not start again") == asked.count(" first: ") == asked.count("?") == 1
    assert str(made.path) in asked and "  " not in asked and ".." not in asked
