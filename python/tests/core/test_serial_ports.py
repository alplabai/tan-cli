# SPDX-License-Identifier: Apache-2.0
"""The port decision of `tan monitor` without `--port` (tan-cli#1693)."""
from __future__ import annotations

from tan.core.serial_ports import SerialPort, choose_port, no_access_message

FTDI = SerialPort("COM7", "USB Serial Port (COM7)", 0x0403, 0x6015, "1-4")
QUAD_A = SerialPort("/dev/ttyUSB0", "Quad UART", 0x0403, 0x6011, "3-4:1.0")
QUAD_B = SerialPort("/dev/ttyUSB1", "Quad UART", 0x0403, 0x6011, "3-4:1.1")
JLINK = SerialPort("COM5", "JLink CDC UART Port (COM5)", 0x1366, 0x0105, "1-2:x.0")
COM1 = SerialPort("COM1", "Communications Port (COM1)")
TTYS0 = SerialPort("/dev/ttyS0", "n/a")


def test_one_usb_port_is_used_and_named():
    choice = choose_port([FTDI])
    assert choice.port == FTDI
    assert choice.message == (
        "using COM7 (USB Serial Port (COM7), USB 0403:6015, location 1-4), "
        "the only USB serial port found"
    )


def test_built_in_ports_do_not_make_one_usb_port_ambiguous():
    assert choose_port([COM1, FTDI, TTYS0]).port == FTDI


def test_no_port_says_what_is_wrong_and_what_to_do():
    port, message = choose_port([])
    assert port is None
    cause, step = message.split("\n")
    assert "no serial ports detected" in cause
    for word in ("cable", "switch the board on", "driver"):
        assert word in step


def test_two_uarts_of_one_chip_are_listed_and_not_chosen_by_number():
    port, message = choose_port([QUAD_A, QUAD_B])
    assert port is None
    assert "found 2 USB serial ports" in message
    assert "\n  /dev/ttyUSB0 (Quad UART, USB 0403:6011, location 3-4:1.0)" in message
    assert "\n  /dev/ttyUSB1 (Quad UART, USB 0403:6011, location 3-4:1.1)" in message
    assert "`tan monitor --port /dev/ttyUSB0`" in message


def test_only_built_in_ports_are_named_but_not_used():
    port, message = choose_port([COM1, TTYS0])
    assert port is None
    assert "\n  COM1 (Communications Port (COM1))\n  /dev/ttyS0\n" in message
    assert "`tan monitor --port COM1`" in message


def test_macos_cu_and_tty_names_are_one_device():
    cu = SerialPort("/dev/cu.usbmodem1", "Board", 0x2E8A, 0x000C, "20-1")
    tty = cu._replace(device="/dev/tty.usbmodem1")
    assert choose_port([tty, cu]).port == cu
    assert choose_port([tty]).port == tty


def test_a_debug_probe_port_alone_is_not_chosen():
    port, message = choose_port([JLINK, COM1])
    assert port is None
    assert "SEGGER debug probe" in message
    assert "COM5" in message and "COM1" not in message


def test_a_debug_probe_port_beside_the_board_is_mentioned_not_chosen():
    choice = choose_port([JLINK, FTDI])
    assert choice.port == FTDI
    assert choice.message.endswith("found besides the SEGGER debug probe's own (COM5)")


def test_several_ports_list_the_debug_probe_too():
    port, message = choose_port([JLINK, QUAD_A, QUAD_B])
    assert port is None
    assert "found 2 USB serial ports" in message and "\n  COM5 (" in message


def test_the_wire_entry_omits_usb_keys_without_usb_data():
    assert TTYS0.as_dict() == {"device": "/dev/ttyS0", "description": "n/a"}
    assert QUAD_A.as_dict() == {
        "device": "/dev/ttyUSB0",
        "description": "Quad UART",
        "usbVidPid": "0403:6011",
        "usbLocation": "3-4:1.0",
    }


def test_no_access_names_the_group_only_when_joining_it_helps():
    assert "usermod -aG dialout $USER" in no_access_message(QUAD_A, "dialout")
    without = no_access_message(QUAD_A, None)
    assert "usermod" not in without and "permission for /dev/ttyUSB0" in without
