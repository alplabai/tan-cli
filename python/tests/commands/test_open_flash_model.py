# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: a live `tan model run` or `ab` on a board loads into the RAM as `tan flash --ram` does, so
it has the same question, option and issue code. No hardware. The state folder is that of the test."""
from __future__ import annotations

import os
import shutil
from dataclasses import replace

import pytest

from tan.commands import flash_cmd, flash_options
from tan.core.jlink_probe import JLinkProbe
from tests.commands import test_flash_ram as ram
from tests.commands.test_model_device_live import CONSOLE, invoke
from tests.commands.test_open_flash import CODE, FLAG, codes, record

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")
pytestmark = posix_only


SIZE = 0x400
TEXT = CONSOLE.replace("{n}", "10").encode()


class Board(ram.FakeJlink):
    """With a RAM console that has room for the text of a benchmark program."""

    def _spawn(self, argv, script, timeout, exe, **kw):
        out = super()._spawn(argv, script, timeout, exe, **kw)
        if self.kind(script) != "read":
            return out
        full = TEXT.ljust(SIZE, b"\0")
        rows = "".join(f"{ram.CONSOLE_ADDR + at:08X} = {full[at:at + 16].hex(' ').upper()}\n"
                       for at in range(0, SIZE, 16))
        probe, end = f"S/N: {ram.SERIAL.lstrip('0')}\n", f"{ram.CONSOLE_ADDR + 0x30:08X} = "
        return replace(out, stdout=probe + rows + out.stdout.partition(end)[2].partition("\n")[2])


class Bench:
    """Two projects that are built for the RAM, and one stand-in board."""

    def __init__(self, folder, monkeypatch):
        self.patch, self.asked = monkeypatch, []
        a = folder / "a"
        a.mkdir()
        ram._setup(a, monkeypatch, elf=ram.make_elf(symbols={"ram_console_buf": (ram.CONSOLE_ADDR, SIZE)}),
                   manifest=ram._manifest().replace("flash_method: zephyr_west_flash", "flash_method: ram_run_only"))
        (a / "board.yaml").write_text("som: {sku: S}\n", encoding="utf-8")
        shutil.copytree(a, folder / "b")
        self.a, self.b = str(a), str(folder / "b")
        self.jlink = Board(monkeypatch, console=b"")
        monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [JLinkProbe("3-4.2", ram.SERIAL)])

    def answers(self, answer, then=None):
        """A person at the terminal. `then`: runs when the answer is typed."""
        self.patch.setattr(flash_options, "can_prompt", lambda **_kw: True)

        def typed(_seconds):
            self.asked.append(self.jlink.order.count("load"))
            if then is not None:
                then()
            return answer
        self.patch.setattr(flash_options, "read_line", typed)

    def run(self, what, *more):
        both = ["--against-project", self.b] if what == "ab" else []
        return invoke(what, "--device", "--confirm", "--project", self.a, *both, "--wait", "0",
                      "--sdk-root", f"{self.a}/sdk", "--probe-serial", ram.SERIAL, *more)

    @property
    def loads(self):
        return self.jlink.order.count("load")


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


COMMANDS = pytest.mark.parametrize("what,loads", [("run", 1), ("ab", 2)])


@COMMANDS
def test_nothing_changes_without_an_open_record(bench, what, loads):
    bench.answers("no\n")
    rc, body = bench.run(what)
    assert rc == 0, body["issues"]
    assert bench.loads == loads and bench.asked == [] and "earlierFlash" not in str(body)


@COMMANDS
def test_a_script_stops_before_any_jlink(bench, what, loads):
    made = record(ram.SERIAL)
    rc, body = bench.run(what)
    assert rc == 1 and codes(body)[0] == CODE and bench.jlink.order == []
    said = body["issues"][0]["message"]
    assert str(made.path) in said and said.endswith(f"add `{FLAG}`.") and "flash" not in body["data"]


@COMMANDS
def test_one_yes_is_enough_and_comes_before_the_first_load(bench, what, loads):
    record(ram.SERIAL)
    bench.answers("yes\n")
    rc, body = bench.run(what)
    assert rc == 0 and bench.asked == [0] and bench.loads == loads and CODE not in codes(body)
    rows = [body["data"]["result"]] if what == "run" else [body["data"]["a"], body["data"]["b"]]
    assert [(r["flash"]["earlierFlash"]["answer"], r["flash"]["earlierFlash"]["answerFrom"])
            for r in rows] == [("yes", "terminal")] * loads


@COMMANDS
def test_no_stops(bench, what, loads):
    record(ram.SERIAL)
    bench.answers("no\n")
    rc, body = bench.run(what)
    assert rc == 1 and codes(body)[0] == CODE and bench.asked == [0] and bench.jlink.order == []


@COMMANDS
def test_the_flag(bench, what, loads):
    record(ram.SERIAL)
    bench.answers("no\n")
    rc, _body = bench.run(what, FLAG)
    assert rc == 0 and bench.asked == [] and bench.loads == loads


@COMMANDS
@pytest.mark.parametrize("flag", [[], [FLAG]])
def test_a_jlink_that_may_still_write_is_refused_first(bench, what, loads, flag):
    record(ram.SERIAL, runs=True, wrapper=True)
    bench.answers("yes\n")
    rc, body = bench.run(what, *flag)
    assert rc == 1 and codes(body)[0] == "flash.jlink-still-running" and bench.asked == [] and not bench.loads


@pytest.mark.parametrize("before", [False, True])
def test_another_flash_after_the_first_load_stops_without_a_question(bench, monkeypatch, before):
    """`before`: there was a question before the first load, too."""
    if before:
        record(ram.SERIAL)
    bench.answers("yes\n")
    real = flash_cmd._run

    def then_a_flash_fails(**kw):
        done = real(**kw)
        if bench.loads == 1:
            record(ram.SERIAL, entry="m55_hp")
        return done
    monkeypatch.setattr(flash_cmd, "_run", then_a_flash_fails)
    rc, body = bench.run("ab")
    assert rc == 1 and CODE in codes(body) and bench.loads == 1 and bench.asked == [0] * before
    assert list(body["data"]["flash"]) == ["a"]


def test_a_saved_console_asks_nothing(bench, tmp_path):
    record(ram.SERIAL)
    bench.answers("no\n")
    saved = tmp_path / "console.txt"
    saved.write_text(CONSOLE.replace("{n}", "10"), encoding="utf-8")
    for args in (["run"], ["ab", "--against-capture", str(saved)]):
        rc, body = invoke(*args, "--device", "--capture", str(saved), "--project", bench.a)
        assert rc == 0, body["issues"]
    assert bench.asked == [] and bench.jlink.order == []


@pytest.mark.parametrize("args", [["run", "--device", "--capture", "x"], ["run"], ["list"]])
def test_the_flag_needs_a_live_run(bench, args):
    rc, body = invoke(*args, FLAG, "--project", bench.a)
    assert rc == 2 and codes(body) == ["model.unexpected-argument"] and FLAG in body["issues"][0]["message"]
