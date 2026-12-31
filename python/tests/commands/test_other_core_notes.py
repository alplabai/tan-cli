# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the note that tan halts the other M55. Only files, so these run on Windows too."""
from __future__ import annotations

import json
import os

import pytest

from tan.commands import other_core_notes as notes
from tan.core import flash_backup as backup
from tan.core import other_core_messages as messages
from tan.core.sector_pad import Region

PROBE = ("999000001", None)
#: `(names of the note, names of the later command)`
SURE = [
    (PROBE, PROBE), (PROBE, ("000999000001", "3-4.2")), ((None, "3-4.2"), (None, "3-4.2")),
    ((None, None), (None, None)),
]
PERHAPS = [
    ((None, None), PROBE), (PROBE, (None, None)), ((None, "3-4.2"), ("999000001", "3-4.2")),
    ((None, None), (None, "3-4.2")),
]
OTHER = [(PROBE, ("999000002", None)), (("999000001", "3-4.2"), ("999000001", "3-4.3"))]
EARLIER = "An earlier tan halted the M55-HP"


def _all():
    return notes.of((None, None))


def _files():
    folder = notes._folder()
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def _earlier(names, core="m55_hp"):
    """The command that made it was another process."""
    path = notes.halted(names, core)
    notes._own.clear()
    return path


def _refuses(names):
    return notes.refuses(names, None, lambda _core: "core-name")


def test_a_reset_keeps_the_note_quiet(capsys):
    notes.halted(PROBE, "m55_hp")
    notes.say(PROBE)
    assert capsys.readouterr().err == ""  # the run that made it tells its user itself
    notes._own.clear()
    notes.say(PROBE)
    assert EARLIER in capsys.readouterr().err
    assert _refuses(PROBE)
    notes.reset_sent(PROBE)
    notes.say(PROBE)
    assert capsys.readouterr().err == "" and len(_all()) == 1 and _refuses(PROBE) is None


@pytest.mark.parametrize("last", ["quiet", "active"])
def test_an_active_note_beside_a_quiet_one(monkeypatch, capsys, last):
    """The names of the files have no order, so tan must not only look at the last one."""
    first, second = "ab" if last == "active" else "ba"
    ids = iter([first, "part1", "part2", second, "part3"])
    monkeypatch.setattr(notes.uuid, "uuid4", lambda: type("Id", (), {"hex": next(ids)}))
    quiet = notes.halted(PROBE, "m55_hp")
    notes._save(notes.replace(notes._read(quiet), reset_sent=True))
    mine = notes.halted(PROBE, "m55_hp", before=True)
    notes._own.clear()
    assert [n.halted_before for n in _all()] == ([False, True] if last == "active" else [True, False])
    assert notes.by_tan(PROBE, "m55_hp", after_reset=True) and not notes.by_tan(PROBE, "m55_hp")
    notes.say(PROBE)
    assert EARLIER in capsys.readouterr().err and _refuses(PROBE)
    notes.put_back(PROBE, mine, may_be_open=False, good=False)
    assert _files() == [quiet.name] and _refuses(PROBE) is None


@pytest.mark.parametrize("may_be_open, good, left", [
    (True, False, ["quiet", "own"]), (True, True, ["quiet", "own"]),
    (False, False, ["quiet", "failed"]), (False, True, ["quiet"])])
def test_the_notes_at_the_end(may_be_open, good, left):
    """`failed`: the note that an earlier failed write left. All are there until the end of the entry."""
    paths = {"quiet": notes.halted(PROBE, "m55_hp")}
    notes.reset_sent(PROBE)
    paths["failed"] = notes.halted(PROBE, "m55_hp", before=True)
    paths["own"] = notes.halted(PROBE, "m55_hp", before=True)
    assert len(_files()) == 3
    notes.put_back(PROBE, paths["own"], may_be_open, good)
    assert _files() == sorted(paths[name].name for name in left)


def test_an_own_note_that_was_not_saved_replaces_nothing():
    failed = notes.halted(PROBE, "m55_hp", before=True)
    notes.put_back(PROBE, None, may_be_open=True, good=False)
    assert _files() == [failed.name]


def test_a_sure_note_goes_before_a_newer_doubtful_one(capsys):
    ours, other = _earlier(PROBE), _earlier((None, None), "m55_he")
    assert notes._read(other).at >= notes._read(ours).at
    notes.say(PROBE)
    said = capsys.readouterr().err
    assert EARLIER in said and "M55-HE" not in said and str(other) not in said
    ours.unlink()
    notes.say(PROBE)
    assert str(other) in capsys.readouterr().err


def _open_flash():
    """An earlier flash of the board on this probe that did not end well."""
    record = backup.save_record(
        backup.default_store(os.environ), "m55_he", [(Region("atoc", 0x80300A50, 16), b"\1" * 16)],
        {0x80300000: b"\x33" * 0x4000}, probe_serial=PROBE[0])
    backup.set_jlink_may_run(record, False)


def _damaged_record():
    """tan cannot read it, so it can be of this board."""
    _open_flash()
    (path,) = (p for p in backup.default_store(os.environ).rglob("*.json"))
    path.write_text("{", encoding="utf-8")


@pytest.mark.parametrize("before", [_open_flash, _damaged_record])
def test_no_restart_is_advised_while_a_write_may_be_open(capsys, before):
    _earlier(PROBE)
    notes.say(PROBE)
    said = capsys.readouterr().err
    assert messages.RESET in said and "`tan reset`" in _refuses(PROBE)
    notes.say(PROBE)
    assert capsys.readouterr().err == ""  # once in a run
    before()
    notes._told.clear()
    notes.say(PROBE)
    for text in (capsys.readouterr().err, _refuses(PROBE)):
        assert "keep it switched on" in text
        assert "tan reset" not in text and "off and on" not in text


@pytest.mark.parametrize("how", ["refused", "flash"])
@pytest.mark.parametrize("before", [None, _open_flash, _damaged_record])
@pytest.mark.parametrize("sure", [True, False])
def test_a_command_that_stops_or_a_flash_gets_no_way_out(capsys, before, how, sure):
    path = _earlier(PROBE if sure else (None, None))
    if before:
        before()
    notes.say(PROBE, **{how: True})
    said, fact = capsys.readouterr().err.strip(), "so it may still be halted."
    doubt = " It is not sure that this was the same probe"
    assert said.startswith(EARLIER)
    if sure:
        assert said.endswith(fact)
    elif how == "refused":
        assert said.endswith(f"{fact}{doubt}.")
    else:  # it can go on, and the note would come back at each flash
        assert said.endswith("another board.") and f"{fact}{doubt}, so tan keeps this note: delete {path} when" in said


@pytest.mark.parametrize("text", ["", "{", "[]", json.dumps({"serial": "1"})])
def test_a_damaged_note_is_no_note(text):
    notes.halted(PROBE, "m55_hp").write_text(text, encoding="ascii")
    assert _all() == []


@pytest.mark.parametrize("made, names", SURE)
def test_the_same_probe(capsys, made, names):
    path = _earlier(made)
    notes.say(names)
    said = capsys.readouterr().err
    assert EARLIER in said and str(path) not in said
    assert [n.path for n in notes.sure(names)] == [path]
    notes.clear(names)
    assert _files() == []


@pytest.mark.parametrize("made, names", PERHAPS)
def test_perhaps_another_probe(capsys, made, names):
    """tan says it, and how to end that, but takes nothing from it and removes nothing."""
    path = _earlier(made)
    notes.say(names)
    said = capsys.readouterr().err
    assert EARLIER in said and f"delete {path} when" in said
    refused = _refuses(names)
    assert notes.sure(names) == [] and f"delete {path}." in refused and "tan reset" not in refused
    notes.reset_sent(names)
    notes.clear(names)
    notes.halted(names, "m55_hp")
    assert path.is_file() and not json.loads(path.read_bytes())["resetSent"]
    # The note of the entry itself counts, also when tan knew the probe only later.
    notes.clear(names, path)
    assert not path.exists()


@pytest.mark.parametrize("made, names", OTHER)
def test_another_probe(capsys, made, names):
    path = _earlier(made)
    notes.say(names)
    notes.clear(names)
    assert capsys.readouterr().err == "" and path.is_file() and _refuses(names) is None


def test_a_new_note_replaces_the_old_one():
    old = _earlier(PROBE)
    new = notes.halted(PROBE, "m55_hp")
    assert new != old and _files() == [new.name]


@pytest.mark.parametrize("fails", ["replace", "write"])
def test_a_note_that_cannot_be_saved(monkeypatch, capsys, fails):
    """The old one stays, no half file stays, and the user hears it."""
    old = _earlier(PROBE)

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    if fails == "replace":
        monkeypatch.setattr(os, "replace", full)
    else:
        real = json.dumps
        monkeypatch.setattr(notes.json, "dumps", lambda x: full() if "core" in x else real(x))
    assert notes.halted(PROBE, "m55_hp") is None
    assert _files() == [old.name]
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "tan cannot save the note on this computer that it halts the M55-HP" in said


def test_without_a_folder(monkeypatch, capsys):
    monkeypatch.setattr(notes, "_folder", lambda: None)
    assert notes.halted(PROBE, "m55_hp") is None and "cannot save the note" in capsys.readouterr().err
