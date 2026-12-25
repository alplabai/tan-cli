# SPDX-License-Identifier: Apache-2.0
"""`tan monitor --capture --send / --reopen-at --on` wiring (tan-cli#1451).
pyserial is a scripted fake that records every open (url, baud)."""
from __future__ import annotations

import json
import sys
import types

import pytest
import typer
from typer.testing import CliRunner

from tan.commands import monitor_cmd
from tan.core import serial_actions
from tan.core.serial_ports import CHECK_PORT
from tan.commands.monitor_cmd import monitor

app = typer.Typer(add_completion=False)
app.command("monitor")(monitor)
runner = CliRunner()


def _fake_serial(monkeypatch, scripts, *, open_fails_after=None, in_place=True, write_raises=False):
    """`scripts`: one chunk list per successive open."""
    mod = types.ModuleType("serial")
    opened = []

    class Port:
        def __init__(self, chunks, baud):
            self.chunks, self.baud = list(chunks), baud
            self.writes, self.closed = [], False

        def write(self, d):
            if write_raises:
                raise OSError("stalled")
            self.writes.append(d)

        @property
        def baudrate(self):
            return self.baud

        @baudrate.setter
        def baudrate(self, value):
            if not in_place:
                raise ValueError("not supported")
            self.baud = value

        def read(self, size=1):
            return self.chunks.pop(0) if self.chunks else b""

        def close(self):
            self.closed = True

    def serial_for_url(url, baud, timeout=None, write_timeout=None):
        if open_fails_after is not None and len(opened) >= open_fails_after:
            raise IOError("refused")
        port = Port(scripts[len(opened)] if len(opened) < len(scripts) else [], baud)
        opened.append((url, baud, port))
        return port

    mod.serial_for_url, mod.SerialException = serial_for_url, IOError
    monkeypatch.setitem(sys.modules, "serial", mod)
    monkeypatch.setattr(monitor_cmd, "_available_ports", lambda: [])
    monkeypatch.setattr(
        monitor_cmd, "_url_handler_prefixes", lambda: frozenset({"rfc2217://", "socket://"})
    )
    return opened


def run(args):
    return runner.invoke(
        app, ["--port", "rfc2217://gw:4000", "--format", "json", "--capture", *args]
    )


def data(result):
    return json.loads(result.stdout)


def test_send_goes_to_the_port_and_is_reported(monkeypatch):
    opened = _fake_serial(monkeypatch, [[b"ready\n"]])
    r = run(["--duration", "0.3", "--send", "v", "--send", "m\\n", "--send-gap", "0"])
    assert r.exit_code == 0, r.stdout
    assert opened[0][2].writes == [b"v", b"m\n"]
    actions = data(r)["data"]["capture"]["actions"]
    assert actions["events"][0]["action"] == "send" and actions["sendsPending"] == 0


def test_send_on_pattern_sends_after_the_prompt(monkeypatch):
    opened = _fake_serial(monkeypatch, [[b"boot\n", b"Press a key\n"]])
    r = run(["--duration", "0.3", "--send", "s", "--send-on", "Press a key"])
    assert r.exit_code == 0, r.stdout
    assert opened[0][2].writes == [b"s"]


def test_reopen_at_changes_baud_in_place_and_keeps_capturing(monkeypatch):
    opened = _fake_serial(monkeypatch, [[b"entering STOP\n", b"alive at 23040\n"]])
    r = run(["--baud", "115200", "--until", "alive at", "--reopen-at", "23040", "--on", "STOP"])
    assert r.exit_code == 0, r.stdout
    assert [(u, b) for u, b, _ in opened] == [("rfc2217://gw:4000", 115200)]  # one open only
    assert opened[0][2].baudrate == 23040 and opened[0][2].closed
    cap = data(r)["data"]["capture"]
    assert cap["matchedLine"] == "alive at 23040"
    assert cap["actions"]["events"][0]["baud"] == 23040
    assert cap["actions"]["events"][0]["method"] == "in-place"
    assert cap["actions"]["reopenPending"] is False


def test_reopen_at_falls_back_to_close_and_open(monkeypatch):
    opened = _fake_serial(
        monkeypatch, [[b"entering STOP\n"], [b"alive at 23040\n"]], in_place=False
    )
    r = run(["--baud", "115200", "--until", "alive at", "--reopen-at", "23040", "--on", "STOP"])
    assert r.exit_code == 0, r.stdout
    assert [(u, b) for u, b, _ in opened] == [
        ("rfc2217://gw:4000", 115200),
        ("rfc2217://gw:4000", 23040),
    ]
    assert opened[0][2].closed and opened[1][2].closed
    assert data(r)["data"]["capture"]["actions"]["events"][0]["method"] == "reopen"


def test_a_failed_reopen_is_coded(monkeypatch):
    _fake_serial(monkeypatch, [[b"STOP\n"]], open_fails_after=1, in_place=False)
    monkeypatch.setattr(serial_actions, "REOPEN_RETRY_S", 0)
    r = run(["--duration", "0.3", "--reopen-at", "23040", "--on", "STOP"])
    assert r.exit_code == 1
    issue = data(r)["issues"][0]
    assert issue["code"] == "monitor.capture-reopen-failed"
    assert issue["message"].count(CHECK_PORT) == 1  # `open_port` has said it


def test_a_failed_send_says_what_to_do(monkeypatch):
    _fake_serial(monkeypatch, [[b"x\n"]], write_raises=True)
    message = data(run(["--duration", "0.3", "--send", "v"]))["issues"][0]["message"]
    assert message.endswith(f"(port 'rfc2217://gw:4000'). {CHECK_PORT}")


@pytest.mark.parametrize(
    "args",
    [
        ["--duration", "1", "--send-after", "1"],
        ["--duration", "1", "--send", "a", "--send-after", "1", "--send-on", "x"],
        ["--duration", "1", "--reopen-at", "9600"],
        ["--duration", "1", "--on", "x"],
        ["--duration", "1", "--reopen-at", "0", "--on", "x"],
        ["--duration", "1", "--send", "a\\q"],
        ["--duration", "1", "--send", "a", "--send-on", "("],
    ],
)
def test_bad_combinations_are_validation_failures(monkeypatch, args):
    _fake_serial(monkeypatch, [[]])
    r = run(args)
    assert r.exit_code == 2
    assert data(r)["issues"][0]["code"] == "monitor.capture-bad-option"


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize(
    ("option", "bad", "position"),
    [
        (["--capture", "--duration", "1", "--send"], "hunter2\\q", 7),
        (["--capture", "--duration", "1", "--send"], "hunter2\udcff", 7),
        (["--capture", "--duration", "1", "--send", "a", "--send-on"], "(?P<hunter2!>x)", 4),
        (["--break-uboot", "--break-key"], "hunter2\\q", 7),
    ],
)
def test_a_rejected_value_is_named_by_option_and_position_only(
    monkeypatch, option, bad, position, fmt
):
    """The value can be a password, and logs keep the output (tan-cli#1693)."""
    opened = _fake_serial(monkeypatch, [[]])
    r = runner.invoke(app, ["--port", "rfc2217://gw:4000", "--format", fmt, *option, bad])
    assert r.exit_code == 2 and opened == []
    assert option[-1] in r.output and f"position {position}" in r.output
    assert "hunter2" not in r.output and "udcff" not in r.output


def test_a_failed_send_does_not_repeat_the_data(monkeypatch):
    _fake_serial(monkeypatch, [[b"x\n"]], write_raises=True)
    r = run(["--duration", "0.3", "--send", "hunter2"])
    assert r.exit_code == 1 and "hunter2" not in r.output


def test_actions_require_capture(monkeypatch):
    _fake_serial(monkeypatch, [[]])
    r = runner.invoke(
        app, ["--port", "rfc2217://gw:4000", "--format", "json", "--send", "v"]
    )
    assert r.exit_code == 2
    assert data(r)["issues"][0]["code"] == "monitor.capture-bad-option"


def test_a_failed_send_keeps_the_actions_in_the_error_envelope(monkeypatch):
    _fake_serial(monkeypatch, [[b"x\n"]], write_raises=True)
    r = run(["--duration", "0.3", "--send", "v"])
    assert r.exit_code == 1
    body = data(r)
    assert body["issues"][0]["code"] == "monitor.capture-send-failed"
    event = body["data"]["capture"]["actions"]["events"][0]
    assert event["action"] == "send" and event["failed"] is True


@pytest.mark.parametrize(
    "url", ["rfc2217://100.64.0.1:", "rfc2217://host", "socket://host:abc", "rfc2217://:4001",
            "telnet://host:23"],
)
def test_a_malformed_port_url_is_refused_up_front(monkeypatch, url):
    opened = _fake_serial(monkeypatch, [[b"x\n"]])
    r = runner.invoke(app, ["--port", url, "--format", "json", "--capture", "--duration", "1"])
    assert r.exit_code == 2
    issue = data(r)["issues"][0]
    assert issue["code"] == "monitor.bad-port" and url in issue["message"]
    assert opened == []
