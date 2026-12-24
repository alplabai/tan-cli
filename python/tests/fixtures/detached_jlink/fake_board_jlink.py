# SPDX-License-Identifier: Apache-2.0
"""A stand-in for J-Link with the simulated board of `fake_board` (tan-cli#1731). The MRAM is the
file `mram`, so it stays between two starts. A session that writes waits in the middle, after its
first image, until the test makes the file `go`, and then the seconds that this file has. It logs
its sessions, the signals with the kind of the session, and its ends.
Usage: fake_board_jlink.py <folder> <J-Link options> <script>"""
import os
import pickle
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "commands"))
from fake_board import Board  # noqa: E402
from flow_d_transcripts import is_board_read, is_halt_check  # noqa: E402

folder, script = Path(sys.argv[1]), Path(sys.argv[-1]).read_text(encoding="utf-8")
MRAM = folder / "mram"


def log(name, text):
    with open(folder / name, "a", encoding="utf-8") as fh:
        fh.write(f"{text}\n")


def save():
    (folder / "mram.part").write_bytes(pickle.dumps(board.sectors))
    os.replace(folder / "mram.part", MRAM)


def stopped(number, _frame):
    log("signals", f"{kind} {number}")
    os._exit(1)


def half_way(line):
    if line.startswith("verifybin") and not (folder / "half").exists() and any(
            data.count(b"\xa5") for data in board.sectors.values()):
        save()
        log("half", "")
        print("Programming flash [ 50%]", flush=True)
        end = time.monotonic() + 90
        while not (folder / "go").exists():
            if time.monotonic() > end:
                sys.exit(3)
            time.sleep(0.01)
        time.sleep(float((folder / "go").read_text() or 0))
    return False


kind = ("write" if "loadbin" in script else "read" if is_halt_check(script)
        else "compare" if is_board_read(script) else "boot")
for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), stopped)
board = Board()
if MRAM.exists():
    board.sectors = pickle.loads(MRAM.read_bytes())
if kind == "write":
    log("writes", "start")
log("sessions", f"{kind} {os.environ.get('JLINK_RUN_MAX_ATTEMPTS')}")
while (folder / "hold").exists() and not (folder / "go").exists():  # before anything else
    time.sleep(0.01)
text, status = board.run(script, stop_at=half_way if kind == "write" else None)
save()
if kind == "write":
    log("writes", "end")
    log("done", "")
sys.stdout.write(text)
sys.exit(status)
