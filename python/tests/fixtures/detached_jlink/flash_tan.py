# SPDX-License-Identifier: Apache-2.0
"""`tan flash` with `fake_board_jlink.py`, as a program that a test can interrupt from outside
(tan-cli#1731). Usage: flash_tan.py <folder> <write|raw> [json] [tty [shell]]
With the file `direct` in the folder, its JLinkExe counts as J-Link itself and not as a wrapper."""
import os
import signal
import subprocess
import sys
from pathlib import Path

folder, what, *how = sys.argv[1:]
if "tty" in how:  # stdin becomes the terminal of this session, as in a shell
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    if "shell" in how:  # a program between the terminal and tan, which dies with the terminal
        sys.exit(subprocess.call([sys.executable, *sys.argv[:3]]))
if os.name == "nt":  # "ignore Ctrl-C" is inherited from whatever runs the tests
    import ctypes

    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    Popen = subprocess.Popen

    class FakeJLink(Popen):
        """Runs the fake instead of `JLink.exe`: Windows cannot start a script as a program."""

        def __init__(self, args, *more, executable=None, **kw):
            if executable and Path(executable).name == "JLink.exe":
                args = [sys.executable, str(Path(__file__).with_name("fake_board_jlink.py")),
                        folder, *args[1:]]
                executable = None
            super().__init__(args, *more, executable=executable, **kw)

    subprocess.Popen = FakeJLink
signal.signal(signal.SIGINT, signal.default_int_handler)

from tan import cli  # noqa: E402 -- the terminal and the signals come first
from tan.commands import (  # noqa: E402
    flash_cmd, flash_detached, flash_placement, flash_raw, jlink_detached,
)
from tan.core import jlink_session  # noqa: E402

root = Path(folder)
flash_cmd.enumerate_jlinks = lambda: []
flash_raw._mram_window = flash_placement.mram_window = lambda _ctx: (0x80000000, 0x80580000)
flash_raw._reservation_refusal = lambda _place, exe, _usb: (None, exe)
flash_detached.CLOSING_S = 0.1
jlink_session.BLIND_WAIT_S = 0.1  # there is no real probe that restarts
if (root / "direct").exists():
    jlink_detached.is_jlink_itself = lambda _exe: True
jlink = str(root / ("JLink.exe" if os.name == "nt" else "JLinkExe"))
args = ["--raw", f"{root / 'raw.bin'}@0x80010000"] if what == "raw" else ["--atoc-unqueryable"]
os.chdir(root)
sys.argv = [
    "tan", "flash", ".", "--sdk-root", str(root / "sdk"), "--confirm", "--jlink", jlink, *args,
    *(["--format", "json"] if "json" in how else [])]
cli.main()
