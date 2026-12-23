# SPDX-License-Identifier: Apache-2.0
"""A tan that only does one detached write with `fake_jlink.py` (tan-cli#1731), so that a test can
interrupt it from outside. Usage: detached_tan.py <folder> <fake mode> <note after s> [tty [shell]|wait]"""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from tan.commands import jlink_detached as jd

folder, mode, note_after, *how = sys.argv[1:]
if "tty" in how:  # stdin becomes the terminal of this session, as in a shell
    import fcntl
    import termios

    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    if "shell" in how:  # a program between the terminal and tan, which dies with the terminal
        sys.exit(subprocess.call([sys.executable, *sys.argv[:4]]))
if os.name == "nt":  # "ignore Ctrl-C" is inherited from whatever runs the tests
    import ctypes

    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
signal.signal(signal.SIGINT, signal.default_int_handler)
end = time.monotonic() + 60
while "wait" in how and not os.path.exists(os.path.join(folder, "begin")):
    if time.monotonic() > end:
        sys.exit(3)
    time.sleep(0.01)

jd.NOTE_AFTER_S = float(note_after)
ticket = jd.open_session(os.path.join(folder, "sessions"), "r\n")
ticket.argv[:] = [sys.executable, str(Path(__file__).with_name("fake_jlink.py")), folder, mode]
result = jd.run_write(ticket, sys.executable)
with open(os.path.join(folder, "result.part"), "w", encoding="utf-8") as fh:
    json.dump({"end": result.end, "interrupted": result.interrupted, "error": result.error,
               "survives": result.survives_parent, "returncode": result.returncode,
               "stdout": result.stdout, "stderr": result.stderr}, fh)
os.replace(os.path.join(folder, "result.part"), os.path.join(folder, "result"))
sys.exit(0 if result.interrupted is None else 128 + result.interrupted)
