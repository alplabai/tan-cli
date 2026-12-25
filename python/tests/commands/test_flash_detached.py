# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: the write of `tan flash` goes on when tan is interrupted, and the next tan waits
for it. The real command in its own process, with `fake_board_jlink.py` as J-Link."""
from __future__ import annotations

import json
import os
import pickle
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests.commands.detached_jlink import (
    HERE, PROGRAMS, PYTHON, WAIT_S, Write, posix, until, windows,
)
from tests.commands.fake_board import SECTOR, Board
from tests.commands.test_jlink_detached import _console, _own_console, _terminal

APP, ATOC = b"\xa5" * (SECTOR + 0x1234), b"\x5a" * 0xA50
APP_AT, ATOC_AT, SPAN = 0x80010000, 0x8057F5B0, (0x80000000, 0x580000)
MANIFEST = """schema_version: 1
hw_info: {sku: S, silicon: "alif:ensemble:e8"}
slices:
- {core_id: m55_hp, os: zephyr, output_artefact: app.bin, status: ok,
   flash_method: alif_mram_jlink,
   flash_args: {jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000",
                atoc: pkg.bin, atoc_address: "0x8057F5B0"}}
helper_mcus: []
boot_order: []
"""


#: The last line but one of a wrapper that counts its J-Link starts, as `docs/setools.md` asks for.
COUNT = "echo TAN_JLINK_STARTS=1 >&2\n"


class Flash(Write):
    """One `tan flash`; `again` runs another one."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        (folder / "build").mkdir()
        (folder / "sdk" / "scripts").mkdir(parents=True)
        (folder / "sdk" / "scripts" / "alp_project.py").touch()
        (folder / "build" / "system-manifest.yaml").write_text(MANIFEST, encoding="utf-8")
        (folder / "build" / "app.bin").write_bytes(APP)
        (folder / "build" / "pkg.bin").write_bytes(ATOC)
        (folder / "raw.bin").write_bytes(b"\xa5" * 2 * SECTOR)
        fake = PROGRAMS / "fake_board_jlink.py"
        if os.name == "nt":
            (folder / "JLink.exe").write_bytes(b"MZ")  # `flash_tan.py` starts the fake
        else:
            (folder / "JLinkExe").write_text(
                f'#!/bin/sh\n"{PYTHON}" "{fake}" "{folder}" "$@"\ncode=$?\n{COUNT}exit $code\n',
                encoding="utf-8")
            (folder / "JLinkExe").chmod(0o755)
        self.what = "write"
        self.state = folder / "state"
        self.env = {
            # The packages of the venv too: PYTHON is the interpreter without it.
            **os.environ, "PYTHONPATH": os.pathsep.join([str(HERE.parents[2]), *sys.path[1:]]),
            "LOCALAPPDATA": str(self.state),
            "XDG_STATE_HOME": str(self.state), "PYTHONUTF8": "1"}
        self.env.pop("TAN_JLINK_WRAPPER", None)

    def _env(self, name: str) -> dict[str, str]:
        return {**self.env, "TAN_TEST_RUN": name}

    def _argv(self, *how: str) -> list[str]:
        return [PYTHON, str(PROGRAMS / "flash_tan.py"), str(self.folder), self.what, *how]

    def start(self, *how: str, **popen):
        with open(self.folder / "tan.err", "wb") as err:
            self.tan = subprocess.Popen(self._argv(*how), **{
                "env": self._env("first"), "stdin": subprocess.DEVNULL, "stdout": err, "stderr": err,
                **popen})
        return self

    @property
    def sessions(self) -> list[Path]:
        return list(self.state.glob("tan/jlink-sessions/*"))

    @property
    def session(self) -> Path:
        (found,) = self.sessions
        return found

    def half(self):
        def there():
            assert self.tan.poll() is None, self.said()
            return (self.folder / "half").exists() and list(
                self.state.glob("tan/jlink-sessions/*/process.json"))

        until(there, "half of the write")
        return self

    def reads(self) -> None:
        """J-Link is in the check before the write."""
        until(lambda: "read" in self.kinds(), f"the halt check; {self.said()}")

    def kinds(self) -> list[str]:
        return [line.rpartition(" ")[0] for line in self.lines("sessions")]

    def again(self, name: str = "next") -> tuple[int, dict]:
        done = subprocess.run(self._argv("json"), env=self._env(name), stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=WAIT_S)
        return done.returncode, json.loads(done.stdout)

    def records(self) -> list[dict]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(
            self.state.glob("tan/flash-backups/2*/manifest.json"))]

    def refuses(self, waits: bool | None = None) -> None:
        """J-Link is in the middle of the write, so another tan starts no J-Link, also not to list the
        probes. While the first
        tan still waits, its lock says so."""
        lists = self.lines("lists")
        assert lists, "the first tan did not list the probes, so this would prove nothing"
        before = self.kinds()
        waits = self.tan.poll() is None if waits is None else waits
        said = "flash.probe-busy" if waits else "flash.jlink-still-running"
        code, envelope = self.again()
        assert code == 1 and _codes(envelope) == [said], envelope
        assert self.kinds() == before and self.lines("lists") == lists

    def ended(self) -> None:
        """The heart of each test: J-Link wrote all of it, was started once, and got no signal."""
        until((self.folder / "done").exists, "the end of J-Link")
        assert self.lines("signals") == []
        writes = [line for line in self.lines("sessions") if line.startswith("write")]
        assert writes == ["write 1"]  # and the wrapper must not repeat it
        self.complete()

    def complete(self) -> None:
        now = Board()
        now.sectors = pickle.loads((self.folder / "mram").read_bytes())
        wanted = bytearray(Board().read(*SPAN))
        images = [(APP_AT, b"\xa5" * 2 * SECTOR)] if self.what == "raw" else [
            (APP_AT, APP), (ATOC_AT, ATOC)]
        for address, data in images:
            wanted[address - SPAN[0] : address - SPAN[0] + len(data)] = data
        assert now.read(*SPAN) == bytes(wanted)

    def next_is_good(self) -> dict:
        """J-Link has ended: the next flash runs, and nothing is left open."""
        until(lambda: self.lines("done"), "the end of J-Link")
        for _ in range(100):  # J-Link's last line and its end come a moment after that
            code, envelope = self.again()
            if not {"flash.jlink-still-running", "flash.probe-busy"} & {*_codes(envelope)}:
                break
        assert code == 0, envelope
        self.complete()
        assert not any(r["jlinkMayRun"] or "session" in r for r in self.records())
        assert self.sessions == []
        return envelope


def _codes(envelope: dict) -> list[str]:
    """Without the warning that tan cannot see the USB devices."""
    return [i["code"] for i in envelope["issues"] if i["code"] != "flash.probe-unverified"]


@pytest.fixture
def write(tmp_path):
    run = Flash(tmp_path)
    (tmp_path / "usb").touch()
    yield run
    run.go()  # a J-Link that still waits comes to its end by itself
    if run.tan is not None and run.tan.poll() is None:
        run.tan.kill()
        run.tan.wait(WAIT_S)


def _ends(write, code: int) -> None:
    write.tan.wait(WAIT_S)
    assert write.tan.returncode == code, write.said()


@pytest.mark.parametrize("what", ["write", "raw"])
def test_a_write_without_a_disturbance(write, what):
    write.what = what
    if what == "raw" and os.name == "nt":
        pytest.skip("--raw needs POSIX")
    write.start("json").half()
    write.refuses()
    write.go()
    _ends(write, 0)
    write.ended()
    envelope = json.loads(write.said().splitlines()[-1])
    assert envelope["data"]["entries"][0]["jlink"]["session"]["end"] == "ended"
    assert [r["state"] for r in write.records()] == ["done"] and write.sessions == []


@pytest.mark.parametrize("what", ["write", "raw"])
def test_no_list_of_the_probes_during_a_write(write, what):
    """Where tan cannot see the USB devices, it knows its probe only from J-Link's list, so there it
    must stop before it knows which one it would use."""
    if what == "raw" and os.name == "nt":
        pytest.skip("--raw needs POSIX")
    write.what = what
    (write.folder / "usb").unlink()
    (write.folder / "unlisted").touch()
    write.start("json").half()
    write.refuses()  # the first tan waits
    write.tan.kill()
    write.tan.wait(WAIT_S)
    write.refuses()  # it has gone
    write.go()
    write.ended()
    write.next_is_good()


def test_text_mode_shows_the_output_while_j_link_writes(write):
    write.start().half()
    write.hears("Programming flash [ 50%]")
    write.go()
    _ends(write, 0)
    assert write.said().count("Programming flash [ 50%]") == 1
    assert "Script processing completed." in write.said()


@posix
def test_ctrl_c_in_a_terminal(write):
    with _terminal(write) as terminal:
        terminal.write(b"\x03")
        write.hears("J-Link goes on")
        write.refuses()
        write.go()
        _ends(write, 0)
    write.ended()
    assert "compare" in write.kinds()  # tan still checked the board
    assert [r["state"] for r in write.records()] == ["done"]


@posix
@pytest.mark.parametrize("what", ["write", "raw"])
def test_a_second_ctrl_c_ends_only_tan(write, what):
    write.what = what
    with _terminal(write) as terminal:
        terminal.write(b"\x03")
        write.hears("J-Link goes on")
        terminal.write(b"\x03")
        _ends(write, 130)
        assert str(write.session / "stdout.log") in write.said() and "as PID" in write.said()
        write.refuses()
        write.go()
        write.ended()
    write.next_is_good()


@posix
def test_ctrl_c_before_the_write_says_that_nothing_was_written(write):
    (write.folder / "hold").touch()
    with _terminal(write, half=write.reads) as terminal:
        terminal.write(b"\x03")
        _ends(write, 130)
    assert "tan was stopped before the write, so it wrote nothing to the board." in write.said()
    assert write.kinds() == ["id", "read"]


@posix
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_before_the_write_says_that_nothing_was_written(write, name):
    (write.folder / "hold").touch()
    write.start().reads()
    os.kill(write.tan.pid, getattr(signal, name))
    _ends(write, -getattr(signal, name))
    assert "tan was stopped before the write, so it wrote nothing to the board." in write.said()


@posix
def test_a_closed_terminal(write):
    with _terminal(write, "shell", stderr_too=True):
        pass  # leaving closes it: the "shell" dies, and its group with tan gets SIGHUP
    write.tan.wait(WAIT_S)  # the "shell"; tan itself still waits
    write.refuses(waits=True)
    write.go()
    write.ended()
    write.next_is_good()


@posix
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
@pytest.mark.parametrize("how", [(), ("json",)])
def test_a_signal_that_ends_tan_waits_for_the_write(write, name, how):
    write.start(*how, start_new_session=True).half()
    os.killpg(write.tan.pid, getattr(signal, name))
    write.hears("tan was told to end")
    assert write.tan.poll() is None
    write.refuses()
    write.go()
    _ends(write, 1 if how else 128 + getattr(signal, name))
    write.ended()
    assert write.kinds()[-1] == "write"  # no session after it
    if how:
        envelope = json.loads(write.said().splitlines()[-1])
        assert envelope["data"]["interrupted"] == name and "cli.interrupted" in _codes(envelope)
    (record,) = write.records()
    assert record["state"] == "open" and record["writeGood"] and not record["jlinkMayRun"]
    write.next_is_good()


@posix
@pytest.mark.parametrize("what", ["write", "raw"])
def test_a_killed_tan(write, what):
    write.what = what
    write.start(start_new_session=True).half()
    os.killpg(write.tan.pid, signal.SIGKILL)
    write.tan.wait(WAIT_S)
    write.refuses()
    write.go()
    write.ended()
    jlink = write.next_is_good()["data"]["entries"][0]["jlink"]
    (earlier,) = jlink["earlierWrites"]
    assert "Script processing completed." in Path(earlier["transcriptPath"]).read_text(
        encoding="utf-8")


@windows
def test_ctrl_c_in_a_console(write):
    _own_console(write)
    _console(write, "ctrl-c")
    write.hears("J-Link goes on")
    write.go()
    _ends(write, 0)
    write.ended()


@windows
@pytest.mark.parametrize("how", ["ctrl-c", "close", "taskkill"])
def test_a_tan_that_ends_first_on_windows(write, how):
    _own_console(write)
    if how == "taskkill":
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/F", "/PID", str(write.tan.pid)], check=True,
                       capture_output=True, timeout=WAIT_S)
    else:
        _console(write, how)
    if how == "ctrl-c":
        write.hears("J-Link goes on")
        _console(write, how)
        if "another Ctrl-C does nothing" in write.said():  # a job around the tests
            write.go()
            _ends(write, 0)
            write.ended()
            return
    write.tan.wait(WAIT_S)
    write.refuses()
    write.go()
    write.ended()
    write.next_is_good()
