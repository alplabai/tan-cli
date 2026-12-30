# SPDX-License-Identifier: Apache-2.0
"""`tan monitor --break-uboot`: the in-process session (tan-cli#1315).

Split out of `monitor_cmd.py` to keep that file small: option validation, the
port open, the break-in call, and the hand-over to an in-process
`serial.tools.miniterm.Miniterm` on the SAME open port. Reopening the port
after the break-in could toggle DTR/RTS on a USB-UART adapter and reset the
board, losing the prompt just caught, so the held port is never closed
between the loop and the console. Every path out of this module closes it.

`monitor_cmd` imports this module lazily (it needs `MonitorError`, defined
there), so the plain `tan monitor` path never loads it.
"""

from __future__ import annotations

import errno
import os
import re
import stat
import sys
import threading

from tan.commands.monitor_cmd import (
    DATA_SCHEMA_VERSION, MonitorError, _pyserial_missing, port_step,
)
from tan.core import console_filter as console_filter_mod
from tan.core import serial_actions, serial_capture, uboot_breakin
from tan.envelope import Issue
from tan.exit_codes import ExitCode

#: A stalled rfc2217:// or socket:// endpoint must not block a key write past
#: the break-in deadline; one write waits at most this long.
WRITE_TIMEOUT_S = 1.0

BreakOpts = tuple[bytes, bytes, float]


def _bad_option(message: str) -> MonitorError:
    return MonitorError(
        "monitor.break-bad-option",
        message,
        ExitCode.VALIDATION_FAILURE,
        {"schemaVersion": DATA_SCHEMA_VERSION},
    )


def break_opts(
    break_uboot: bool, key: str | None, prompt: str | None, timeout_s: float | None
) -> BreakOpts | None:
    """Validate `--break-uboot` and its companions.

    `--break-key`/`--prompt`/`--break-timeout` mean nothing without
    `--break-uboot`, so giving one alone is refused rather than ignored.
    """
    if not break_uboot:
        if key is not None or prompt is not None or timeout_s is not None:
            raise _bad_option("--break-key/--prompt/--break-timeout require --break-uboot")
        return None
    timeout_s = uboot_breakin.DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s
    try:
        if not timeout_s > 0:
            raise ValueError("--break-timeout must be greater than 0")
        return (
            uboot_breakin.parse_escaped(
                uboot_breakin.DEFAULT_KEY.decode() if key is None else key, "--break-key"
            ),
            uboot_breakin.parse_escaped(
                uboot_breakin.DEFAULT_PROMPT.decode() if prompt is None else prompt, "--prompt"
            ),
            timeout_s,
        )
    except ValueError as err:
        raise _bad_option(str(err)) from err


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _stdin_is_console() -> bool:
    """`_stdin_is_tty`, but False for Windows' `NUL`, which `isatty()` accepts
    as a terminal: only a real console has a console mode."""
    if not _stdin_is_tty() or sys.platform != "win32":
        return _stdin_is_tty()
    import ctypes  # noqa: PLC0415 (Windows only)
    import msvcrt  # noqa: PLC0415 (Windows only)

    try:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    except (OSError, ValueError):
        return False
    mode = ctypes.c_ulong()
    return bool(ctypes.WinDLL("kernel32").GetConsoleMode(handle, ctypes.byref(mode)))


class _GuardedWrites:
    """A view of `ser` whose `write` gives up after `WRITE_TIMEOUT_S`, for
    ports whose pyserial backend rejects `write_timeout` (rfc2217://). The
    stuck write is abandoned on a daemon thread and unblocks when the caller
    closes the port."""

    def __init__(self, ser) -> None:
        self._ser = ser

    @property
    def in_waiting(self) -> int:
        return self._ser.in_waiting

    def read(self, size: int = 1) -> bytes:
        return self._ser.read(size)

    def write(self, data: bytes) -> None:
        failure: list[BaseException] = []

        def go() -> None:
            try:
                self._ser.write(data)
            except BaseException as err:  # noqa: BLE001 (re-raised in the caller)
                failure.append(err)

        worker = threading.Thread(target=go, daemon=True)
        worker.start()
        worker.join(WRITE_TIMEOUT_S)
        if worker.is_alive():
            raise OSError(f"write stalled for more than {WRITE_TIMEOUT_S}s")
        if failure:
            raise failure[0]


def open_port(port: str, baud: int, capture: bool = False):
    """Open `port` in-process (local tty, by-id path or any pyserial URL) the
    way miniterm does: no explicit DTR/RTS, pyserial's open-time defaults.

    pyserial's `rfc2217://` rejects `write_timeout` (NotImplementedError), so
    that case reopens without it and marks the port so the break-in loop
    guards its writes itself (`_GuardedWrites`). Any other open failure is
    reported as `monitor.break-open-failed`, never as an internal failure."""
    try:
        import serial  # noqa: PLC0415 (optional at runtime)
    except ImportError as err:
        raise _pyserial_missing() from err
    interval = uboot_breakin.DEFAULT_INTERVAL_S
    try:
        try:
            return serial.serial_for_url(port, baud, timeout=interval, write_timeout=WRITE_TIMEOUT_S)
        except NotImplementedError:
            ser = serial.serial_for_url(port, baud, timeout=interval)
            ser._tan_guard_writes = True
            return ser
    except Exception as err:  # noqa: BLE001 -- anything an open can raise maps to one issue
        data = {"schemaVersion": DATA_SCHEMA_VERSION, "port": port, "baud": baud}
        if capture:
            raise MonitorError(
                "monitor.capture-open-failed",
                f"could not open '{port}' for --capture: {err}. {port_step(port)}",
                ExitCode.RUNTIME_FAILURE,
                data,
            ) from err
        raise MonitorError(
            "monitor.break-open-failed",
            f"could not open '{port}' for --break-uboot: {err}. {port_step(port)}",
            ExitCode.RUNTIME_FAILURE,
            data,
        ) from err


def break_in(ser, port: str, baud: int, opts: BreakOpts) -> tuple[dict, bytes]:
    """Run the loop on the open `ser`; the port stays OPEN either way (the
    caller owns closing it). Returns the envelope's `breakIn` block and the
    raw tail of what was received (4 KiB at most)."""
    key, prompt, timeout_s = opts
    try:
        target = _GuardedWrites(ser) if getattr(ser, "_tan_guard_writes", False) else ser
        result = uboot_breakin.break_into_uboot(target, key=key, prompt=prompt, timeout_s=timeout_s)
    except OSError as err:  # includes pyserial's write/read timeouts
        raise MonitorError(
            "monitor.break-io-failed",
            f"serial I/O failed on '{port}' during --break-uboot: {err}. {port_step(port)}",
            ExitCode.RUNTIME_FAILURE,
            {"schemaVersion": DATA_SCHEMA_VERSION, "port": port, "baud": baud},
        ) from err
    block = {
        "caught": result.caught,
        "elapsedSeconds": round(result.elapsed_s, 3),
        "timeoutSeconds": timeout_s,
        "bytesSeen": result.bytes_seen,
        "bytesSeenTail": result.tail,
        "keysSent": result.keys_sent,
        "firstByteSeconds": None if result.first_byte_s is None else round(result.first_byte_s, 3),
    }
    return block, result.window


def attach_miniterm(ser, json_mode: bool, console_filter: str = "colors") -> int:
    """Run the interactive console on the ALREADY-OPEN `ser` (no reopen).

    Same session settings as `serial.tools.miniterm.main` except for the
    options tan does not expose: exit Ctrl+], menu Ctrl+T, UTF-8, CRLF. The
    output filter is `console_filter` (`--filter`, default tan's `colors`:
    SGR colours render, every other escape is neutralised; see
    `tan.core.console_filter`). Assumes tan is not running as `python -m tan`
    from an untrusted project directory (that puts the cwd on `sys.path`
    ahead of pyserial); the released `tan` is frozen, and the spawned plain
    console runs from an empty cwd. Under `--format json` the
    `Console` is built with `sys.stdout` pointed at stderr, the same rule
    `monitor_cmd._child_stdout` states for the spawned path.

    Closes `ser` on every path, including a `Console` that cannot be built
    (it reads termios attributes off stdin).
    """
    term = None
    started = False
    real_stdout = sys.stdout
    try:
        try:
            from serial.tools import miniterm  # noqa: PLC0415 (optional at runtime)
        except ImportError as err:
            raise _pyserial_missing() from err
        try:
            import termios  # noqa: PLC0415 (POSIX only)

            console_errors: tuple[type[BaseException], ...] = (OSError, ValueError, termios.error)
        except ImportError:
            console_errors = (OSError, ValueError)
        try:
            miniterm.TRANSFORMATIONS["colors"] = console_filter_mod.ColorsFilter
            if json_mode:
                sys.stdout = sys.__stderr__ if sys.__stderr__ is not None else sys.stderr
            try:
                term = miniterm.Miniterm(ser, echo=False, eol="crlf", filters=[console_filter])
            finally:
                sys.stdout = real_stdout
            term.exit_character = chr(0x1D)
            term.menu_character = chr(0x14)
            term.raw = False
            term.set_rx_encoding("UTF-8")
            term.set_tx_encoding("UTF-8")
            term.start()
            started = True
            try:
                term.join(True)
            except KeyboardInterrupt:
                pass
            term.join()
        except console_errors as err:
            raise MonitorError(
                "monitor.launch-failed",
                f"failed to run the console on the open port: {err}",
                ExitCode.RUNTIME_FAILURE,
                {"schemaVersion": DATA_SCHEMA_VERSION},
            ) from err
    finally:
        if term is not None:
            if started:
                term.stop()  # reader/writer threads must not outlive a failed run
            term.close()
        ser.close()
    return 0


def _then() -> str:
    """The next step after a missing prompt. When any flash from this PC may be incomplete, the warning
    comes first: `tan monitor` knows the serial port and not the probe, so it cannot tell which board
    that was."""
    from tan.commands.flash_old_records import may_be_open  # noqa: PLC0415 -- it imports the flash modules

    if said := may_be_open(None, None):
        return (f".{said} Only if that was another board, power-cycle this one and retry, or raise "
                "--break-timeout.")
    return "; power-cycle the board and retry, or raise --break-timeout."


def run(
    port: str,
    baud: int,
    json_mode: bool,
    opts: BreakOpts,
    non_interactive: bool,
    console_filter: str = "colors",
) -> tuple[dict, list[Issue], ExitCode]:
    """`--break-uboot` end to end. `--non-interactive` stops after the
    break-in (exit 0 if caught); otherwise the console takes over the
    still-open port."""
    base = {"schemaVersion": DATA_SCHEMA_VERSION, "port": port, "baud": baud}
    if not non_interactive and not _stdin_is_tty():
        raise MonitorError(
            "monitor.no-tty",
            "the interactive console needs a terminal on stdin; pass --non-interactive "
            "to stop after the break-in.",
            ExitCode.RUNTIME_FAILURE,
            base,
        )
    ser = open_port(port, baud)
    handed_over = False
    data = base
    try:
        block, _raw = break_in(ser, port, baud, opts)
        data = {**base, "breakIn": block}
        if not block["caught"]:
            return (
                data,
                [Issue(
                    "monitor.break-timeout",
                    "error",
                    f"no prompt `{opts[1].decode('utf-8', 'replace')}` within {opts[2]}s on {port}"
                    + _then(),
                )],
                ExitCode.RUNTIME_FAILURE,
            )
        shown = opts[1].decode("utf-8", errors="replace")
        print(f"monitor: caught prompt `{shown}` after {block['elapsedSeconds']}s", file=sys.stderr)
        if non_interactive:
            return data, [], ExitCode.SUCCESS
        handed_over = True
    except MonitorError as err:
        err.data = {**err.data, **data}
        raise
    finally:
        if not handed_over:
            ser.close()
    # attach_miniterm owns (and always closes) `ser` from here.
    print(f"monitor: {port} @ {baud} (Ctrl+] to quit)", file=sys.stderr)
    try:
        attach_miniterm(ser, json_mode, console_filter)
    except MonitorError as err:
        err.data = {**err.data, **data}
        raise
    return data, [], ExitCode.SUCCESS


#: (compiled --until or None, duration seconds, --log path or None)
CaptureOpts = tuple["re.Pattern[str] | None", float, "str | None"]


def capture_opts(
    capture: bool,
    duration: float | None,
    until: str | None,
    log: str | None,
    filter_given: bool = False,
) -> CaptureOpts | None:
    """Validate `--capture`/`--duration`/`--until`/`--log` (tan-cli#1324).
    The companions are refused without `--capture` rather than ignored, and
    `--filter` is refused WITH it (it shapes the interactive console; the log
    always holds raw bytes). `--non-interactive` is accepted: capture never
    prompts."""
    try:
        if not capture:
            if duration is not None or until is not None or log is not None:
                raise ValueError("--duration/--until/--log require --capture")
            return None
        if filter_given:
            raise ValueError("--filter applies to the interactive console, not --capture")
        pattern = serial_capture.compile_until(until) if until is not None else None
        if duration is None:
            if pattern is None:
                raise ValueError("--capture needs --duration and/or --until")
            duration = serial_capture.DEFAULT_UNTIL_DURATION_S
        if not duration > 0:
            raise ValueError("--duration must be greater than 0")
    except ValueError as err:
        raise MonitorError(
            "monitor.capture-bad-option",
            str(err),
            ExitCode.VALIDATION_FAILURE,
            {"schemaVersion": DATA_SCHEMA_VERSION},
        ) from err
    return pattern, duration, log


def _open_log(log: str, data: dict):
    """Create the `--log` file: 0600, never through a symlink, truncating.
    (The mode only applies when the file is created; an existing file keeps
    its own.)"""
    # O_NOFOLLOW only guards the LAST path component (and is a no-op on
    # Windows). O_TRUNC is deferred until the type check so a FIFO/device is
    # never truncated or blocked on.
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = None
    try:
        # O_NOFOLLOW is a no-op on Windows, so check the last component
        # explicitly everywhere (and again after the open, to catch a swap).
        try:
            if os.path.islink(log):
                raise OSError("refusing to write through a symlink")
        except ValueError as err:  # embedded NUL
            raise OSError(str(err)) from err
        try:
            fd = os.open(log, flags, 0o600)
        except OSError as err:
            if err.errno == errno.ENXIO:  # FIFO with no reader, or a device node
                raise OSError("not a regular file") from err
            raise
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError("not a regular file")
        try:
            now = os.lstat(log)
        except OSError:
            now = None
        if now is None or stat.S_ISLNK(now.st_mode) or not os.path.samestat(opened, now):
            raise OSError("the log path changed while it was being opened")
        os.ftruncate(fd, 0)
        f = os.fdopen(fd, "wb")
        fd = None
        return f
    except OSError as err:
        if fd is not None:
            os.close(fd)
        raise _log_failed(log, err, data) from err


def check_log_path(log: str, data: dict) -> str:
    """Validate `--log` WITHOUT opening or creating it, so a bad path is
    refused before the (possibly slow) serial connect. Returns the absolute
    path. The open itself re-checks (`_open_log`), closing the race."""
    path = os.path.abspath(log)
    try:
        if os.path.lexists(path):
            if os.path.islink(path):
                raise OSError("refusing to write through a symlink")
            if not stat.S_ISREG(os.stat(path).st_mode):
                raise OSError("not a regular file")
            if not os.access(path, os.W_OK):
                raise OSError("permission denied")
        else:
            parent = os.path.dirname(path) or "."
            if not os.path.isdir(parent):
                raise OSError("parent directory does not exist")
            if not os.access(parent, os.W_OK | os.X_OK):
                raise OSError("parent directory is not writable")
    except (OSError, ValueError) as err:
        raise _log_failed(path, err, data) from err
    return path


def _log_failed(log: str, err: BaseException, data: dict) -> MonitorError:
    return MonitorError(
        "monitor.capture-log-failed",
        f"cannot write --log '{log}': {err}",
        ExitCode.WRITE_FAILURE,
        data,
    )


def run_capture(
    port: str,
    baud: int,
    cap: CaptureOpts,
    opts: BreakOpts | None,
    act: "serial_actions.ActionSpec | None" = None,
) -> tuple[dict, list[Issue], ExitCode]:
    """Headless capture on one in-process port: optional break-in first, then
    read for the duration / until the regex matches. No TTY is needed. The
    log (`--log`) is opened only after the port is open and any break-in has
    succeeded, and always receives RAW bytes (no console filter), starting
    with the tail of the break-in output when there was one. `act`
    (tan-cli#1451) adds `--send` input and the `--reopen-at` baud switch; a
    reopen replaces the held port, so the port closed at the end is the
    actions' current one."""
    pattern, duration, log = cap
    data: dict = {"schemaVersion": DATA_SCHEMA_VERSION, "port": port, "baud": baud}
    log_path = check_log_path(log, data) if log is not None else None
    ser = open_port(port, baud, capture=True)
    sink = None
    actions = None
    try:
        initial = b""
        if opts is not None:
            data["breakIn"], initial = break_in(ser, port, baud, opts)
            if not data["breakIn"]["caught"]:
                return (
                    data,
                    [Issue("monitor.break-timeout", "error",
                           f"no prompt `{opts[1].decode('utf-8', 'replace')}` within {opts[2]}s on {port}.")],
                    ExitCode.RUNTIME_FAILURE,
                )
        if log_path is not None:
            sink = _open_log(log_path, data)
        if act is not None:
            from tan.commands import monitor_actions  # noqa: PLC0415 (only with actions)

            actions = monitor_actions.build(act, ser, port)
        try:
            res = serial_capture.capture(
                ser, duration_s=duration, until=pattern, sink=sink, initial=initial,
                actions=actions,
            )
        except serial_actions.ActionError as err:
            data["capture"] = {"actions": monitor_actions.report(actions)}
            raise monitor_actions.action_error(err, port, data) from err
        except serial_capture.SinkError as err:
            raise _log_failed(log_path, err, data) from err
        except OSError as err:
            raise MonitorError(
                "monitor.capture-io-failed",
                f"serial I/O failed on '{port}' during --capture: {err}. {port_step(port)}",
                ExitCode.RUNTIME_FAILURE,
                data,
            ) from err
    finally:
        (actions.port if actions is not None else ser).close()
        if sink is not None:
            try:
                sink.close()
            except OSError as err:
                # Raising from `finally` would mask an in-flight error; the data
                # was flushed per chunk, so a close failure is reported only
                # when nothing else is.
                if sys.exc_info()[0] is None:
                    raise _log_failed(log_path, err, data) from err
    data["capture"] = {
        "untilGiven": pattern is not None,
        "matched": res.matched,
        "matchedLine": res.matched_line,
        "elapsedSeconds": round(res.elapsed_s, 3),
        "durationSeconds": duration,
        "bytesSeen": res.bytes_seen,
        "bytesSeenTail": res.tail,
        "logFile": log_path,
    }
    if actions is not None:
        data["capture"]["actions"] = monitor_actions.report(actions)
    if pattern is not None and not res.matched:
        return (
            data,
            [Issue("monitor.capture-timeout", "error",
                   f"no line matched --until within {duration}s on {port}.")],
            ExitCode.RUNTIME_FAILURE,
        )
    return data, [], ExitCode.SUCCESS
