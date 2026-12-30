# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the note that tan halts the other M55. Only files, so these run on Windows too."""
from __future__ import annotations

import json
import os

import pytest

from tan.commands import other_core_notes as notes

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


def test_a_reset_that_nobody_saw_keeps_the_note_quiet(capsys):
    notes.halted(PROBE, "m55_hp")
    notes.say(PROBE)
    assert capsys.readouterr().err == ""  # the run that made it tells its user itself
    notes._own.clear()
    notes.say(PROBE)
    assert EARLIER in capsys.readouterr().err
    notes.reset_sent(PROBE, False)
    notes.say(PROBE)
    assert capsys.readouterr().err == "" and len(_all()) == 1
    notes.reset_sent(PROBE, True)
    assert _all() == []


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
    assert notes.sure(names) == [] and notes.refuses(names, None)
    notes.reset_sent(names, False)
    notes.reset_sent(names, True)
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
    assert capsys.readouterr().err == "" and path.is_file() and notes.refuses(names, None) is None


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
