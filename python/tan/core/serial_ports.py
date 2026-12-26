# SPDX-License-Identifier: Apache-2.0
"""Which serial port `tan monitor` uses when `--port` is not given (tan-cli#1693).

Pure logic over the USB facts pyserial reports; `docs/monitor.md` has the
decision table. Nothing here reads a port's wording to decide, and nothing
here picks one UART of a multi-UART chip: no tan or alp-sdk fact says which
interface is the application console.
"""

from __future__ import annotations

from typing import NamedTuple

#: SEGGER's USB vendor ID. A J-Link's own serial port reaches the board only if
#: its UART pins are wired, so it is listed but never chosen.
SEGGER_VID = 0x1366

#: The next step when a port could not be opened, or was lost (tan-cli#1759).
CHECK_PORT = ("Check the cable or the network address, close other programs that use the port, then "
              "run the command again.")


class SerialPort(NamedTuple):
    """The `ListPortInfo` facts tan uses. `vid` is `None` for a port that is
    not USB (COM1, /dev/ttyS0, Bluetooth). The USB serial number is left out on
    purpose: it must not reach text output."""

    device: str
    description: str = ""
    vid: int | None = None
    pid: int | None = None
    location: str | None = None

    @property
    def usb_id(self) -> str | None:
        return None if self.vid is None else f"{self.vid:04X}:{self.pid or 0:04X}"

    def as_dict(self) -> dict[str, str]:
        """The wire shape; the USB keys are absent when pyserial has no value."""
        entry = {"device": self.device, "description": self.description}
        if self.usb_id:
            entry["usbVidPid"] = self.usb_id
        if self.location:
            entry["usbLocation"] = self.location
        return entry

    def label(self) -> str:
        facts = [self.description] if self.description not in ("", "n/a") else []
        if self.usb_id:
            facts.append(f"USB {self.usb_id}")
        if self.location:
            facts.append(f"location {self.location}")
        return f"{self.device} ({', '.join(facts)})" if facts else self.device


class Choice(NamedTuple):
    """`port` is the one to use. When it is `None`, `message` is the refusal;
    otherwise `message` is the line that says which port was taken."""

    port: SerialPort | None
    message: str


def _refusal(cause: str, ports: list[SerialPort], next_step: str) -> Choice:
    listing = "".join(f"\n  {p.label()}" for p in ports)
    return Choice(None, f"no --port given, and {cause}:{listing}\n{next_step}")


def choose_port(ports: list[SerialPort]) -> Choice:
    """The only USB serial port that is not a debug probe's own, or a refusal."""
    usb = [p for p in ports if p.vid is not None]
    probes = [p for p in usb if p.vid == SEGGER_VID]
    candidates = [p for p in usb if p.vid != SEGGER_VID]

    if len(candidates) == 1:
        besides = ""
        if probes:
            besides = f" besides the SEGGER debug probe's own ({', '.join(p.device for p in probes)})"
        return Choice(
            candidates[0],
            f"using {candidates[0].label()}, the only USB serial port found{besides}",
        )
    if candidates:
        return _refusal(
            f"tan found {len(candidates)} USB serial ports and cannot tell which one is "
            "the board's console",
            candidates + probes,
            # No port of the list as an example: it could be another board's.
            "Run the same command again with `--port` and the name of your board's port.",
        )
    if probes:
        return _refusal(
            "every USB serial port found belongs to a SEGGER debug probe, which may not be "
            "wired to the board's console",
            probes,
            "Connect the board's USB console cable, or, if the board's UART is wired to the "
            "probe, run the same command again with `--port` and the name of the probe's port.",
        )
    if ports:
        return _refusal(
            "no USB serial port was found, only ports without USB data",
            ports,
            "Connect the board's USB console cable, or, if one of these is the console, run the "
            "same command again with `--port` and its name.",
        )
    return Choice(
        None,
        "no --port given, and no serial ports detected on this host.\n"
        "Connect the board's USB console cable, switch the board on, and check that the USB "
        "serial driver is installed.",
    )


def access_step(device: str, group: str | None) -> str:
    """The next step when `device` exists but this user cannot open it. `group` is the Linux
    group whose membership gives access, or `None` when joining one would not."""
    if group:
        return f"Run `sudo usermod -aG {group} $USER`, then log out and in again."
    return f"Get read and write permission for {device}, then run the command again."


def no_access_message(port: SerialPort, group: str | None) -> str:
    """For a port that tan chose. `group` as in `access_step`."""
    return (f"no --port given, and you have no permission to open {port.label()}.\n"
            f"{access_step(port.device, group)}")


def list_only_message(port: SerialPort) -> str:
    """`--format json` alone is the port query alp-sdk-vscode runs, so it must
    answer with the list and never open a console."""
    return (
        "no --port given, and `--format json` without `--capture` only "
        f"lists the serial ports:\n  {port.label()}\n"
        f"To open the console, run `tan monitor --port {port.device}`."
    )


def no_write_message(port: SerialPort) -> str:
    """The only USB port can be a power supply or a service UART, so `--send`
    and `--break-uboot` need a port the user named. The user's command line is
    not repeated: a `--send` value can be a password."""
    return (
        "no --port given, and tan sends no data to a port it chose itself, because it may "
        f"not be the board's console:\n  {port.label()}\n"
        f"If it is the console, run the same command again with `--port {port.device}`."
    )
