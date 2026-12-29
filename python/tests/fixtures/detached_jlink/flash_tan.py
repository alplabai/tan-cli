# SPDX-License-Identifier: Apache-2.0
"""`tan flash`, or another command, with `fake_board_jlink.py`, as a program that a test can interrupt from
outside (tan-cli#1731). Usage: flash_tan.py <folder> <write|ask|raw|probe|reset> [json] [tty [shell]]
`ask` is `write` without `--atoc-unqueryable`, so tan asks (tan-cli#1712). `west`: a `west flash`, which
takes no `--probe-serial` (tan-cli#1693).
With the file `direct` in the folder, its JLinkExe counts as J-Link itself and not as a wrapper. With
`blind`, tan cannot see all programs of this PC, and a J-Link is in its list only with the file `another`.
With `alone`, only the second part: no stand-in of a test that runs at the same time is in that list.
TAN_TEST_LIMIT_S is the time limit of a session that only reads.
With `note-looks`, the file `looked` gets the programs that tan counts, at each look (`late_helper.py`).
With `dies-before-start`, tan is killed right before it starts the J-Link that writes.
With the file `usb`, tan sees a probe on USB. With `unlisted`, it cannot see the USB devices, as on Windows
and macOS. The file `other` has the USB path and the serial number of a second probe, which never leaves.
With `leaves-now`, the first probe leaves at the first look after a stop, however long a new tan needed to
start, for the seconds in that file; `back` has the time of its return.
With the file `no-serial`, tan gets no `--probe-serial`."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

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
    flash_cmd, flash_detached, flash_placement, flash_raw, jlink_detached, jlink_lease, jlink_missing,
    jlink_notes,    jlink_proc_tree, jlink_runner, jlink_running,
)
from tan.core.jlink_probe import JLinkProbe  # noqa: E402

root = Path(folder)
#: The clock of the waits for the probe is this much faster. More would hide a missing wait: a new
#: tan needs about a second until its first J-Link.
FASTER = 2
CLOCK = time.time
STOPS, AWAY_S = root / "stops", (3.0, 4.2)  # as `fake_probe`
OTHER, BACK = root / "other", root / "back"


def on_usb():
    """With the file `usb`: one probe, which is away for a moment after a stopped J-Link."""
    if (root / "unlisted").exists():
        return None
    others = [JLinkProbe(*OTHER.read_text().split())] if OTHER.exists() else []
    if not (root / "usb").exists():
        return others
    return [*others, *([] if _away() else [JLinkProbe("3-4.3", "000999000001")])]


def _away():
    stops = [float(s) for s in STOPS.read_text().split()] if STOPS.exists() else []
    if (root / "leaves-now").exists() and stops:
        if not BACK.exists():
            BACK.write_text(str(CLOCK() + float((root / "leaves-now").read_text())))
        return CLOCK() < float(BACK.read_text())
    return any(AWAY_S[0] <= (CLOCK() - s) * FASTER < AWAY_S[1] for s in stops)


flash_cmd.enumerate_jlinks = on_usb
jlink_runner._sleep = lambda s: time.sleep(s / FASTER)
jlink_lease.WAIT_S = float(os.environ.get("TAN_TEST_WAIT_S", "10"))
CREATED = jlink_missing._created
jlink_missing._created = lambda record: CREATED(record) * FASTER
jlink_notes.time = SimpleNamespace(time=lambda: CLOCK() * FASTER + float(os.environ.get("TAN_TEST_LATER_S", "0")))
flash_raw._mram_window = flash_placement.mram_window = lambda _ctx: (0x80000000, 0x80580000)
flash_raw._reservation_refusal = lambda _place, exe, _usb: (None, exe)
flash_detached.CLOSING_S = 0.1
flash_cmd._FLASH_TIMEOUT_S = float(os.environ.get("TAN_TEST_LIMIT_S", flash_cmd._FLASH_TIMEOUT_S))
jlink_detached.NOTE_AFTER_S = float(os.environ.get("TAN_TEST_NOTE_S", jlink_detached.NOTE_AFTER_S))
jlink_detached.SILENT_S = float(os.environ.get("TAN_TEST_SILENT_S", jlink_detached.SILENT_S))
if (root / "direct").exists():
    jlink_detached.is_jlink_itself = lambda _exe: True
if (root / "dies-before-start").exists():
    use = jlink_detached.Ticket.use

    def dies(ticket, exe):
        use(ticket, exe)
        os.kill(os.getpid(), signal.SIGKILL)

    jlink_detached.Ticket.use = dies
if (root / "blind").exists():
    jlink_proc_tree.SEES_ALL = False
if (root / "blind").exists() or (root / "alone").exists():
    # Only what the test says: another test that runs now can have a J-Link too.
    jlink_running.running = lambda _exe=None: (root / "another").exists()
if (root / "note-looks").exists():
    marked = jlink_detached._Looks.marked

    def noted(looks):
        pids = marked(looks)
        with open(root / "looked", "a", encoding="utf-8") as fh:
            fh.write("".join(f"{pid}\n" for pid in pids or ()))
        return pids

    jlink_detached._Looks.marked = noted
jlink = str(root / ("JLink.exe" if os.name == "nt" else "JLinkExe"))
args = (["--raw", f"{root / 'raw.bin'}@0x80010000"] if what == "raw"
        else [] if what in ("ask", "west") else ["--atoc-unqueryable"])
os.chdir(root)
SERIAL = ["--probe-serial", "000999000001"] if (root / "usb").exists() and what != "west" and not (
    root / "no-serial").exists() else []
JSON = ["--format", "json"] if "json" in how else []
more = os.environ.get("TAN_TEST_ARGS", "").split()
if what in ("probe", "reset"):
    args = ["probe", "identify"] if what == "probe" else ["reset"]
    sys.argv = ["tan", *args, "--jlink", jlink, *SERIAL, *more, *JSON]
else:
    sys.argv = [
        "tan", "flash", ".", "--sdk-root", str(root / "sdk"), "--confirm", "--jlink", jlink, *args,
        *SERIAL, *more,
        *(["--old-data", os.environ["TAN_TEST_OLD_DATA"]] if "TAN_TEST_OLD_DATA" in os.environ else []),
        *JSON]
cli.main()
