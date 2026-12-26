# SPDX-License-Identifier: Apache-2.0
"""`tan monitor` without `--port`, end to end over fake pyserial data (tan-cli#1693).

No test here opens a port: the console child and `open_port` are both fakes.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from tan.commands import monitor_cmd, monitor_session
from tan.commands.monitor_cmd import MonitorError, monitor
from tan.exit_codes import ExitCode

app = typer.Typer(add_completion=False)
app.command("monitor")(monitor)
runner = CliRunner()

CAPTURE = ["--format", "json", "--capture", "--duration", "0.1"]
PACKAGE_ROOT = str(Path(__file__).resolve().parents[2])
REAL_CAN_OPEN = monitor_cmd._can_open  # the `host` fixture replaces it


def info(device, description="n/a", vid=None, pid=None, location=None):
    """What `comports()` yields, with a USB serial number that must not leak."""
    return types.SimpleNamespace(
        device=device, description=description, vid=vid, pid=pid, location=location,
        serial_number="SECRET123",
    )


BOARD = info("/dev/ttyUSB0", "USB UART", 0x0403, 0x6015, "3-4")
SECOND = info("/dev/ttyUSB1", "USB UART", 0x0403, 0x6015, "3-5")
JLINK = info("/dev/ttyACM0", "J-Link", 0x1366, 0x0105, "3-1:1.0")
BUILT_IN = info("/dev/ttyS0")
ENTRY = {
    "device": "/dev/ttyUSB0", "description": "USB UART",
    "usbVidPid": "0403:6015", "usbLocation": "3-4",
}


class FakePort:
    def read(self, size=1):
        return b""

    def close(self):
        pass


@pytest.fixture
def host(monkeypatch):
    """`host(ports...)` plants pyserial; returns the list of opened devices."""
    opened: list[str] = []

    def plant(*ports):
        for name in ("serial", "serial.tools", "serial.tools.list_ports"):
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
        sys.modules["serial.tools"].list_ports = sys.modules["serial.tools.list_ports"]
        sys.modules["serial.tools.list_ports"].comports = lambda: list(ports)
        monkeypatch.setattr(
            monitor_cmd.subprocess, "run",
            lambda argv, **k: opened.append(argv[-2]) or types.SimpleNamespace(returncode=0),
        )
        monkeypatch.setattr(
            monitor_session, "open_port",
            lambda port, baud, capture=False: opened.append(port) or FakePort(),
        )
        monkeypatch.setattr(monitor_cmd, "_can_open", lambda device: True)
        monkeypatch.setattr(monitor_session, "_stdin_is_console", lambda: True)
        return opened

    monkeypatch.delenv(monitor_cmd._TEST_PORTS_ENV, raising=False)
    return plant


def refusal(result):
    assert result.exit_code == 1, result.output
    doc = json.loads(result.stdout)
    assert [i["code"] for i in doc["issues"]] == ["monitor.no-port"]
    return doc


def test_text_mode_uses_the_only_usb_port_and_says_so(host):
    opened = host(BUILT_IN, BOARD)
    result = runner.invoke(app, [])
    assert result.exit_code == 0, result.output
    assert opened == ["/dev/ttyUSB0"]
    assert result.stdout == ""
    assert (
        "monitor: using /dev/ttyUSB0 (USB UART, USB 0403:6015, location 3-4), "
        "the only USB serial port found\n" in result.stderr
    )


def test_json_capture_uses_the_only_usb_port_and_reports_it(host):
    opened = host(BOARD, JLINK)
    result = runner.invoke(app, CAPTURE)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert opened == ["/dev/ttyUSB0"]
    assert data["port"] == "/dev/ttyUSB0"
    assert data["autoSelectedPort"] == ENTRY


def test_a_failure_on_the_chosen_port_still_names_it(host, monkeypatch):
    host(BOARD)

    def broken(port, baud, capture=False):
        raise MonitorError("monitor.capture-open-failed", "busy", ExitCode.RUNTIME_FAILURE, {})

    monkeypatch.setattr(monitor_session, "open_port", broken)
    result = runner.invoke(app, CAPTURE)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["data"]["autoSelectedPort"] == ENTRY


@pytest.mark.parametrize("ports", [(), (BOARD, SECOND), (BUILT_IN,), (JLINK,)])
def test_every_other_case_refuses_and_opens_nothing(host, ports):
    opened = host(*ports)
    doc = refusal(runner.invoke(app, CAPTURE))
    assert opened == []
    assert [p["device"] for p in doc["data"]["availablePorts"]] == [p.device for p in ports]
    assert "autoSelectedPort" not in doc["data"]

    text = runner.invoke(app, [])
    assert text.exit_code == 1 and opened == []
    assert "SECRET123" not in text.output + json.dumps(doc)
    for port in ports:
        assert f"\n  {port.device}" in text.stderr


@pytest.mark.parametrize(
    "args",
    [
        [*CAPTURE, "--send", "v"],
        [*CAPTURE, "--send", "v", "--send-after", "1", "--send-gap", "1"],
        [*CAPTURE, "--send", "v", "--send-on", "Press"],
        [*CAPTURE, "--break-uboot"],
        ["--break-uboot", "--non-interactive", "--format", "json"],
    ],
)
def test_scripted_data_needs_a_port_the_user_named(host, args):
    opened = host(BOARD)
    doc = refusal(runner.invoke(app, args))
    assert opened == []
    assert doc["data"]["availablePorts"] == [ENTRY]
    cause, port, step = doc["issues"][0]["message"].split("\n")
    assert "tan sends no data to a port it chose itself" in cause
    assert "/dev/ttyUSB0" in port
    assert step == (
        "If it is the console, run the same command again with `--port /dev/ttyUSB0`."
    )


def test_scripted_data_is_refused_in_text_mode_too(host):
    opened = host(BOARD)
    result = runner.invoke(app, ["--break-uboot"])
    assert result.exit_code == 1 and opened == []
    assert "monitor: using" not in result.stderr
    assert "again with `--port /dev/ttyUSB0`" in result.stderr


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("ports", [(BOARD,), (BOARD, SECOND), ()])
def test_no_refusal_repeats_what_the_user_wanted_to_send(host, monkeypatch, ports, fmt):
    """A `--send` value can be a console password, and logs keep the output."""
    host(*ports)
    args = ["--capture", "--duration", "0.1", "--format", fmt,
            "--send", "hunter2&b", "--send-on", "login:|=>"]
    monkeypatch.setattr(sys, "argv", ["tan", "monitor", *args])
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "no --port given" in result.output
    assert "hunter2" not in result.output and "login" not in result.output


def test_the_console_without_a_terminal_opens_no_port_tan_chose(host, monkeypatch):
    opened = host(BOARD)
    monkeypatch.setattr(monitor_session, "_stdin_is_console", lambda: False)
    with pytest.raises(MonitorError) as refused:
        monitor_cmd._run_monitor(None, 115200, False)
    assert refused.value.code == "monitor.no-tty"
    result = runner.invoke(app, [])
    assert result.exit_code == 1 and opened == []
    assert "monitor: using" not in result.stderr
    assert "/dev/ttyUSB0 (USB UART, USB 0403:6015, location 3-4)" in result.stderr
    assert "needs a terminal" in result.stderr
    assert "`tan monitor --capture --duration 30`" in result.stderr


def test_a_null_stdin_is_no_terminal_in_a_real_process(tmp_path):
    """Windows calls `NUL` a terminal (`isatty()` is true), so a CI job with no
    stdin would hang in the console. The child sees one fake USB port."""
    tools = tmp_path / "serial" / "tools"
    tools.mkdir(parents=True)
    (tmp_path / "serial" / "__init__.py").touch()
    (tools / "__init__.py").touch()
    (tools / "list_ports.py").write_text(
        "from types import SimpleNamespace as P\n"
        "def comports():\n"
        "    return [P(device='tan-test-port', description='USB UART', vid=1027, pid=24597,"
        " location=None)]\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), PACKAGE_ROOT])}
    env.pop(monitor_cmd._TEST_PORTS_ENV, None)
    child = subprocess.run(
        [sys.executable, "-m", "tan", "monitor"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env, timeout=60,
    )
    assert child.returncode == 1, child.stderr
    assert "tan-test-port" in child.stderr and "needs a terminal" in child.stderr
    assert "monitor: using" not in child.stderr


def test_a_real_terminal_is_recognised_in_a_real_process():
    code = (
        "import sys; from tan.commands.monitor_session import _stdin_is_console as c; "
        "sys.exit(7 if c() else 8)"
    )
    argv = [sys.executable, "-c", code]
    env = {**os.environ, "PYTHONPATH": PACKAGE_ROOT}
    if sys.platform == "win32":
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # its default is SW_HIDE
        child = subprocess.run(
            argv, env=env, timeout=60, startupinfo=hidden,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
    else:
        master, slave = os.openpty()
        try:
            child = subprocess.run(argv, env=env, timeout=60, stdin=slave)
        finally:
            os.close(master)
            os.close(slave)
    assert child.returncode == 7


def test_without_a_terminal_capture_and_an_explicit_port_still_work(host, monkeypatch):
    opened = host(BOARD)
    monkeypatch.setattr(monitor_session, "_stdin_is_console", lambda: False)
    assert runner.invoke(app, CAPTURE).exit_code == 0
    assert runner.invoke(app, ["--port", "/dev/ttyUSB0"]).exit_code == 0
    assert opened == ["/dev/ttyUSB0", "/dev/ttyUSB0"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such permission check")
def test_a_port_that_vanished_is_not_called_forbidden(host, monkeypatch):
    opened = host()
    monkeypatch.setattr(monitor_cmd, "_can_open", REAL_CAN_OPEN)
    answers = [[info("/dev/tan-test-gone", "USB UART", 0x0403, 0x6015)]]
    monkeypatch.setattr(
        sys.modules["serial.tools.list_ports"], "comports",
        lambda: answers.pop() if answers else [],
    )
    doc = refusal(runner.invoke(app, CAPTURE))
    assert opened == []
    assert "port '/dev/tan-test-gone' not found" in doc["issues"][0]["message"]


def test_scripted_data_with_several_ports_lists_them(host):
    opened = host(BOARD, SECOND)
    doc = refusal(runner.invoke(app, [*CAPTURE, "--send", "v"]))
    assert opened == [] and "found 2 USB serial ports" in doc["issues"][0]["message"]


@pytest.mark.parametrize(
    "args", [["--until", "never"], ["--reopen-at", "9600", "--on", "STOP"]]
)
def test_capture_options_that_only_read_use_the_only_port(host, args):
    opened = host(BOARD)
    doc = json.loads(runner.invoke(app, [*CAPTURE, *args]).stdout)
    assert opened == ["/dev/ttyUSB0"]
    assert doc["data"]["autoSelectedPort"] == ENTRY


def test_scripted_data_goes_to_a_port_the_user_named(host, monkeypatch):
    opened = host(BOARD)
    sent = []
    monkeypatch.setattr(FakePort, "write", lambda self, data: sent.append(data), raising=False)
    result = runner.invoke(app, ["--port", "/dev/ttyUSB0", *CAPTURE, "--send", "v"])
    assert result.exit_code == 0, result.output
    assert opened == ["/dev/ttyUSB0"] and sent == [b"v"]


def test_json_alone_still_only_lists_the_ports(host):
    """alp-sdk-vscode fills its port picker from this call, so one port must
    not turn it into a console that never returns."""
    opened = host(BOARD)
    doc = refusal(runner.invoke(app, ["--format", "json"]))
    assert opened == []
    assert doc["data"]["availablePorts"] == [ENTRY]
    assert "`tan monitor --port /dev/ttyUSB0`" in doc["issues"][0]["message"]


def test_a_port_without_access_is_refused_before_opening(host, monkeypatch):
    opened = host(BOARD)
    monkeypatch.setattr(monitor_cmd, "_can_open", lambda device: False)
    monkeypatch.setattr(monitor_cmd, "_access_group", lambda device: "dialout")
    doc = refusal(runner.invoke(app, CAPTURE))
    assert opened == []
    assert "no permission to open /dev/ttyUSB0" in doc["issues"][0]["message"]
    assert "usermod -aG dialout" in doc["issues"][0]["message"]


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs POSIX permissions and a normal user",
)
def test_can_open_reads_the_real_permission(tmp_path):
    node = tmp_path / "tty"
    node.touch()
    assert monitor_cmd._can_open(str(node))
    node.chmod(0)
    assert not monitor_cmd._can_open(str(node))
    assert monitor_cmd._access_group(str(node)) is None


def test_an_explicit_port_is_used_as_given(host):
    """Neither the choice nor its access check applies; no new field or line."""
    opened = host(BOARD, SECOND, JLINK)
    result = runner.invoke(app, ["--port", "/dev/ttyACM0"])
    assert result.exit_code == 0 and opened == ["/dev/ttyACM0"]
    assert result.stderr == "monitor: /dev/ttyACM0 @ 115200 (Ctrl+] to quit)\n"
    result = runner.invoke(app, ["--port", "/dev/ttyACM0", "--format", "json"])
    assert json.loads(result.stdout)["data"] == {
        "schemaVersion": "1", "port": "/dev/ttyACM0", "baud": 115200,
    }


@pytest.mark.parametrize("args,code", [
    ([], "monitor.failed"),
    (["--capture", "--duration", "0.1"], "monitor.capture-open-failed"),
    (["--break-uboot", "--non-interactive"], "monitor.break-open-failed")])
@pytest.mark.parametrize("group,step", [
    ("dialout", "Run `sudo usermod -aG dialout $USER`, then log out and in again."),
    (None, "Get read and write permission for /dev/ttyUSB0, then run the command again.")])
def test_an_explicit_port_without_access_names_the_group(host, monkeypatch, args, code, group, step):
    """A look at the cable or at other programs does not help there."""
    real = monitor_session.open_port
    host(BOARD)

    def refused(*_a, **_k):
        raise PermissionError(13, "Permission denied")

    sys.modules["serial"].serial_for_url = refused
    monkeypatch.setattr(monitor_session, "open_port", real)
    monkeypatch.setattr(
        monitor_cmd.subprocess, "run", lambda *_a, **_k: types.SimpleNamespace(returncode=1))
    monkeypatch.setattr(monitor_cmd, "_can_open", lambda device: False)
    monkeypatch.setattr(monitor_cmd, "_access_group", lambda device: group)
    result = runner.invoke(app, ["--port", "/dev/ttyUSB0", "--format", "json", *args])
    (issue,) = json.loads(result.stdout)["issues"]
    assert issue["code"] == code and issue["message"].endswith(f". {step}")
    assert monitor_cmd.CHECK_PORT not in issue["message"]


def test_an_explicit_missing_port_lists_the_others(host):
    host(BOARD)
    doc = refusal(runner.invoke(app, ["--port", "/dev/nope", "--format", "json"]))
    assert doc["issues"][0]["message"] == (
        "port '/dev/nope' not found -- available serial ports: /dev/ttyUSB0  USB UART. Run the "
        "command again with `--port` and the name of your board's port."
    )
