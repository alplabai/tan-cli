# SPDX-License-Identifier: Apache-2.0
"""`tan monitor --break-uboot` command wiring (tan-cli#1315). The pure loop is
tested in tests/core/test_uboot_breakin.py; here pyserial is a scripted fake,
so no real port is opened and no board is needed (silicon validation on V2N is
still outstanding)."""
from __future__ import annotations

import json
import sys
import types

import pytest
import typer
from typer.testing import CliRunner

from tan.commands import monitor_cmd, monitor_session
from tan.commands.monitor_cmd import monitor
from tan.core.serial_ports import CHECK_PORT, SerialPort

app = typer.Typer(add_completion=False)
app.command("monitor")(monitor)

runner = CliRunner()


def envelope(result):
    assert result.stdout.count("\n") == 1, result.stdout
    return json.loads(result.stdout)


class FakePort:
    def __init__(self, reply, raises=None):
        self.reply, self.raises = reply, raises
        self.writes, self.closed = [], False

    def write(self, data):
        if self.raises is OSError:
            raise OSError("write timeout")
        self.writes.append(data)

    def read(self, size=1):
        if self.raises is KeyboardInterrupt:
            raise KeyboardInterrupt
        return self.reply

    def close(self):
        self.closed = True


def _serial(monkeypatch, reply=b"=> ", raises=None, kwargs_seen=None):
    mod = types.ModuleType("serial")
    made = []

    class SerialException(IOError):
        pass

    def serial_for_url(url, baud, timeout=None, write_timeout=None):
        if kwargs_seen is not None:
            kwargs_seen.append((url, baud, timeout, write_timeout))
        if "refused" in url:
            raise SerialException("refused")
        made.append(FakePort(reply, raises))
        return made[-1]

    mod.serial_for_url, mod.SerialException, mod.made = serial_for_url, SerialException, made
    monkeypatch.setitem(sys.modules, "serial", mod)
    monkeypatch.setattr(monitor_cmd, "_available_ports", lambda: [])
    monkeypatch.setattr(
        monitor_cmd, "_url_handler_prefixes", lambda: frozenset({"rfc2217://", "socket://"})
    )
    monkeypatch.setattr(
        monitor_cmd.subprocess, "run", lambda *a, **k: pytest.fail("spawned miniterm")
    )
    return made


def run(args, url="socket://gw:4000"):
    return runner.invoke(app, ["--port", url, "--break-uboot", "--format", "json", *args])


def test_caught_non_interactive_exits_0_closes_port_and_reports(monkeypatch):
    seen = []
    made = _serial(monkeypatch, kwargs_seen=seen)
    r = run(["--non-interactive"], url="rfc2217://gw:4000")
    assert r.exit_code == 0, r.stdout
    bi = envelope(r)["data"]["breakIn"]
    assert bi["caught"] is True and bi["bytesSeenTail"].endswith("=> ")
    assert {"elapsedSeconds", "timeoutSeconds", "bytesSeen"} <= bi.keys()
    assert seen == [("rfc2217://gw:4000", 115200, 0.1, monitor_session.WRITE_TIMEOUT_S)]
    assert made[0].closed and made[0].writes == [b" "]


def test_key_prompt_and_timeout_reach_the_loop(monkeypatch):
    made = _serial(monkeypatch, reply=b"V2N# ")
    r = run(["--non-interactive", "--break-key", "\\x03", "--prompt", "V2N# ", "--break-timeout", "7"])
    assert r.exit_code == 0, r.stdout
    assert made[0].writes[0] == b"\x03"
    assert envelope(r)["data"]["breakIn"]["timeoutSeconds"] == 7.0


def test_interactive_hands_the_same_open_port_to_the_session(monkeypatch):
    made = _serial(monkeypatch)
    monkeypatch.setattr(monitor_session, "_stdin_is_tty", lambda: True)
    sessions = []
    monkeypatch.setattr(
        monitor_session,
        "attach_miniterm",
        lambda ser, json_mode, f="colors": sessions.append((ser, ser.closed, json_mode)) or 0,
    )
    r = run([])
    assert r.exit_code == 0
    assert len(made) == 1 and len(sessions) == 1  # one open, no reopen
    assert sessions[0][0] is made[0] and sessions[0][1] is False and sessions[0][2] is True


def test_timeout_closes_port_and_is_a_failure(monkeypatch):
    made = _serial(monkeypatch, reply=b"noise")
    r = run(["--non-interactive", "--break-timeout", "0.3"])
    assert r.exit_code == 1
    doc = envelope(r)
    assert doc["issues"][0]["code"] == "monitor.break-timeout"
    assert doc["data"]["breakIn"]["caught"] is False
    assert doc["data"]["breakIn"]["bytesSeenTail"].endswith("noise")
    assert made[0].closed


def test_port_is_closed_on_baseexception(monkeypatch):
    made = _serial(monkeypatch, raises=KeyboardInterrupt)
    run(["--non-interactive"])
    assert made[0].closed


def test_io_error_during_loop_is_reported_and_closes(monkeypatch):
    made = _serial(monkeypatch, raises=OSError)
    r = run(["--non-interactive"])
    assert r.exit_code == 1
    assert envelope(r)["issues"][0]["code"] == "monitor.break-io-failed"
    assert envelope(r)["issues"][0]["message"].endswith(CHECK_PORT)
    assert made[0].closed


def test_open_failure_is_reported(monkeypatch):
    _serial(monkeypatch)
    r = run(["--non-interactive"], url="rfc2217://refused:1")
    assert r.exit_code == 1
    assert envelope(r)["issues"][0]["code"] == "monitor.break-open-failed"
    assert envelope(r)["issues"][0]["message"].endswith(CHECK_PORT)


def test_interactive_without_a_tty_is_refused_before_opening(monkeypatch):
    made = _serial(monkeypatch)
    monkeypatch.setattr(monitor_session, "_stdin_is_tty", lambda: False)
    r = run([])
    assert r.exit_code == 1
    assert envelope(r)["issues"][0]["code"] == "monitor.no-tty"
    assert made == []


@pytest.mark.parametrize(
    "extra",
    [["--break-timeout", "0"], ["--prompt", ""], ["--break-key", "\\x0"], ["--break-key", "\\q"]],
)
def test_bad_options_are_validation_failures(monkeypatch, extra):
    _serial(monkeypatch)
    r = run(extra)
    assert r.exit_code == 2
    assert envelope(r)["issues"][0]["code"] == "monitor.break-bad-option"


@pytest.mark.parametrize("flag", [["--break-key", "x"], ["--prompt", "x"], ["--break-timeout", "5"]])
def test_companion_flags_without_break_uboot_are_refused(monkeypatch, flag):
    _serial(monkeypatch)
    r = runner.invoke(app, ["--port", "socket://gw:1", "--format", "json", *flag])
    assert r.exit_code == 2
    assert envelope(r)["issues"][0]["code"] == "monitor.break-bad-option"


# --- attach_miniterm: the in-process console --------------------------------


def _miniterm(monkeypatch, term_cls):
    pkg = types.ModuleType("serial.tools")
    mt = types.ModuleType("serial.tools.miniterm")
    mt.Miniterm = term_cls
    mt.TRANSFORMATIONS = {}
    pkg.miniterm = mt
    monkeypatch.setitem(sys.modules, "serial.tools", pkg)
    monkeypatch.setitem(sys.modules, "serial.tools.miniterm", mt)
    return mt


class _Term:
    seen: dict = {}

    def __init__(self, ser, **kw):
        type(self).seen = {"ser": ser, "kw": kw, "stdout": sys.stdout, "closed": False}
        type(self).seen["self"] = self

    def start(self):
        pass

    def join(self, *a):
        pass

    def close(self):
        type(self).seen["closed"] = True

    def stop(self):
        type(self).seen["stopped"] = True

    def set_rx_encoding(self, e):
        pass

    set_tx_encoding = set_rx_encoding


def test_attach_uses_the_given_instance_default_filter_and_json_stderr(monkeypatch):
    mt = _miniterm(monkeypatch, _Term)
    ser = FakePort(b"")
    assert monitor_session.attach_miniterm(ser, True) == 0
    from tan.core import console_filter

    assert mt.TRANSFORMATIONS["colors"] is console_filter.ColorsFilter
    seen = _Term.seen
    assert seen["ser"] is ser and seen["kw"]["filters"] == ["colors"]  # tan's safe colour filter
    assert seen["stdout"] is sys.__stderr__ and sys.stdout is not sys.__stderr__
    assert seen["closed"] and ser.closed


def test_console_construction_failure_closes_port_and_restores_stdout(monkeypatch):
    termios = pytest.importorskip("termios")

    class Boom:
        def __init__(self, *a, **k):
            raise termios.error(25, "Inappropriate ioctl for device")

    _miniterm(monkeypatch, Boom)
    ser, before = FakePort(b""), sys.stdout
    with pytest.raises(monitor_cmd.MonitorError) as ei:
        monitor_session.attach_miniterm(ser, True)
    assert ei.value.code == "monitor.launch-failed"
    assert ser.closed and sys.stdout is before


@pytest.mark.parametrize("exc", [ValueError("x"), OSError("y")])
def test_other_console_failures_are_mapped_too(monkeypatch, exc):
    class Boom:
        def __init__(self, *a, **k):
            raise exc

    _miniterm(monkeypatch, Boom)
    ser = FakePort(b"")
    with pytest.raises(monitor_cmd.MonitorError):
        monitor_session.attach_miniterm(ser, False)
    assert ser.closed


def test_filter_option_reaches_the_in_process_console(monkeypatch):
    _serial(monkeypatch)
    monkeypatch.setattr(monitor_session, "_stdin_is_tty", lambda: True)
    got = []
    monkeypatch.setattr(
        monitor_session, "attach_miniterm", lambda ser, jm, f="colors": got.append(f) or 0
    )
    assert run(["--filter", "nocontrol"]).exit_code == 0
    assert run([]).exit_code == 0
    assert got == ["nocontrol", "colors"]


@pytest.mark.parametrize(("args", "want"), [([], "colors"), (["--filter", "printable"], "printable"), (["--filter", "direct"], "direct")])
def test_subprocess_path_passes_the_same_filter(monkeypatch, args, want):
    # The existing (non --break-uboot) path hands miniterm the same filter.
    mod = types.ModuleType("serial")
    monkeypatch.setitem(sys.modules, "serial", mod)
    monkeypatch.setattr(monitor_cmd, "_available_ports", lambda: [SerialPort("COM7")])
    argv = []
    monkeypatch.setattr(
        monitor_cmd.subprocess,
        "run",
        lambda a, **k: argv.extend(a) or types.SimpleNamespace(returncode=0),
    )
    r = runner.invoke(app, ["--port", "COM7", "--format", "json", *args])
    assert r.exit_code == 0, r.stdout
    assert argv[argv.index("--filter") + 1] == want


def test_session_is_stopped_when_it_fails_after_start(monkeypatch):
    class Failing(_Term):
        def join(self, *a):
            raise OSError("tty went away")

    _miniterm(monkeypatch, Failing)
    ser = FakePort(b"")
    with pytest.raises(monitor_cmd.MonitorError):
        monitor_session.attach_miniterm(ser, False)
    assert Failing.seen["stopped"] and Failing.seen["closed"] and ser.closed


def test_plain_spawn_runs_from_an_empty_cwd_and_ignores_a_planted_serial_package(
    monkeypatch, tmp_path
):
    """A `serial/` in the project dir must not be imported by the console
    child: it runs from an empty temp dir, which also neutralises the empty
    and relative PYTHONPATH entries set below (they resolve against it)."""
    import os
    import subprocess

    pytest.importorskip("serial")
    planted = tmp_path / "serial"
    planted.mkdir()
    marker = tmp_path / "PLANTED_IMPORTED"
    (planted / "__init__.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(["", ".", "rel/dir"]))
    monkeypatch.setattr(monitor_cmd, "_available_ports", lambda: [SerialPort("COM7")])
    real_run = subprocess.run
    seen = {}

    def run_help(argv, **kw):
        seen["cwd"], seen["env"] = kw["cwd"], kw["env"]
        assert os.listdir(kw["cwd"]) == [] and os.path.abspath(kw["cwd"]) != str(tmp_path)
        return real_run([*argv[:3], "--help"], **{**kw, "stdout": subprocess.DEVNULL})

    monkeypatch.setattr(monitor_cmd.subprocess, "run", run_help)
    r = runner.invoke(app, ["--port", "COM7", "--format", "json"])
    assert r.exit_code == 0, r.stdout
    assert not marker.exists()


def test_a_relative_device_path_is_made_absolute_for_the_empty_cwd_spawn(monkeypatch, tmp_path):
    import os

    (tmp_path / "ttyV0").write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "serial", types.ModuleType("serial"))
    monkeypatch.setattr(monitor_cmd, "_port_is_usable", lambda port, enumerated: True)
    monkeypatch.setattr(monitor_cmd, "_available_ports", lambda: [])
    argv = []
    monkeypatch.setattr(
        monitor_cmd.subprocess, "run", lambda a, **k: argv.extend(a) or types.SimpleNamespace(returncode=0)
    )
    assert runner.invoke(app, ["--port", "ttyV0", "--format", "json"]).exit_code == 0
    assert argv[-2] == os.path.join(str(tmp_path), "ttyV0")
    # A URL (or a name that is not a file) is passed through untouched.
    argv.clear()
    assert runner.invoke(app, ["--port", "socket://gw:1", "--format", "json"]).exit_code == 0
    assert argv[-2] == "socket://gw:1"


@pytest.mark.parametrize("exc", [NotImplementedError("nope"), ValueError("bad"), RuntimeError("odd")])
def test_any_open_exception_maps_to_open_failed_never_internal_failure(monkeypatch, exc):
    mod = types.ModuleType("serial")
    mod.SerialException = IOError

    def boom(*a, **k):
        raise exc

    mod.serial_for_url = boom
    monkeypatch.setitem(sys.modules, "serial", mod)
    monkeypatch.setattr(monitor_cmd, "_available_ports", lambda: [])
    monkeypatch.setattr(
        monitor_cmd, "_url_handler_prefixes", lambda: frozenset({"rfc2217://"})
    )
    r = run(["--non-interactive"], url="rfc2217://gw:1")
    assert r.exit_code == 1
    assert envelope(r)["issues"][0]["code"] == "monitor.break-open-failed"


def test_write_timeout_is_retried_without_it_and_writes_are_guarded(monkeypatch):
    mod = types.ModuleType("serial")
    mod.SerialException = IOError
    calls = []
    ports = []

    def serial_for_url(url, baud, timeout=None, write_timeout=None):
        calls.append(write_timeout)
        if write_timeout is not None:
            raise NotImplementedError("write_timeout is currently not supported")
        ports.append(FakePort(b"=> "))
        return ports[-1]

    mod.serial_for_url = serial_for_url
    monkeypatch.setitem(sys.modules, "serial", mod)
    ser = monitor_session.open_port("rfc2217://gw:1", 115200)
    assert calls == [monitor_session.WRITE_TIMEOUT_S, None] and ser is ports[0]
    assert ser._tan_guard_writes is True


def test_a_stalled_write_is_abandoned_after_the_write_timeout(monkeypatch):
    import threading

    monkeypatch.setattr(monitor_session, "WRITE_TIMEOUT_S", 0.2)
    release = threading.Event()

    class Stuck(FakePort):
        def write(self, data):
            release.wait(5)

    guarded = monitor_session._GuardedWrites(Stuck(b""))
    with pytest.raises(OSError, match="stalled"):
        guarded.write(b" ")
    release.set()


def test_the_first_key_goes_out_before_any_wait_and_timings_are_reported(monkeypatch):
    from tan.core import uboot_breakin as ub

    t = {"now": 0.0}
    writes = []

    class P:
        def write(self, d):
            writes.append(t["now"])

        def read(self, n=1):
            t["now"] += 0.1
            return b"=> " if t["now"] >= 0.35 else b""

    res = ub.break_into_uboot(P(), timeout_s=5, clock=lambda: t["now"])
    assert writes[0] == 0.0 and res.caught
    assert res.keys_sent >= 1 and res.first_byte_s == pytest.approx(0.4)
