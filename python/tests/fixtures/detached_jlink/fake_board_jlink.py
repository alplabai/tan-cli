# SPDX-License-Identifier: Apache-2.0
"""A stand-in for J-Link with the simulated board of `fake_board` (tan-cli#1731). The MRAM is the
file `mram`, so it stays between two starts. A session that writes waits in the middle, after its
first image, until the test makes the file `go`, and then the seconds that this file has. It logs
its sessions, the lists of the probes (`lists`), the signals with the kind of the session, and its ends. `order` has the start and the end
of each session with the name of the tan that started it. After a session that was stopped, the probe
is away for a moment (`stops`, `flash_tan.py`); `gap` has each session that starts before it is back,
and `beside` each list of the probes during a write. With the file `bad`, one write ends with a failed
compare, and with `hold-compare` the session that reads the board after the write waits. `hold-halted`
is the same for the second read with the core halted, which follows when the first one was bad: the file
`first-read` has `other` (wrong data) or `lockup` for it. `opened` has the serial number that each
session opened; a second probe is in the list with the file `other` (`flash_tan.py`).
Usage: fake_board_jlink.py <folder> <J-Link options> <script>"""
import os
import pickle
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "commands"))
from fake_board import RUNNING, Board, parse  # noqa: E402
from flow_d_transcripts import is_board_read, is_halt_check, is_halted_read  # noqa: E402

folder, script = Path(sys.argv[1]), Path(sys.argv[-1]).read_text(encoding="utf-8")
MRAM = folder / "mram"
RUN = os.environ.get("TAN_TEST_RUN", "tan")
BACK_S = 4.2 / 2  # `flash_tan.AWAY_S` and `FASTER`


def log(name, text):
    with open(folder / name, "a", encoding="utf-8") as fh:
        fh.write(f"{text}\n")


def save():
    (folder / "mram.part").write_bytes(pickle.dumps(board.sectors))
    os.replace(folder / "mram.part", MRAM)


def ends(how):
    log("order", f"{RUN} {kind} end")
    if how != "good":
        log("stops", time.time())


def looks_at_the_probe(what):
    stops = [float(s) for s in (folder / "stops").read_text().split()] if (
        folder / "stops").exists() else []
    if any(0 <= time.time() - s < BACK_S for s in stops):
        log("gap", f"{RUN} {what}")


def stopped(number, _frame):
    log("signals", f"{kind} {number}")
    ends("stopped")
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


if "ShowEmuList" in script:
    looks_at_the_probe("list")
    log("lists", RUN)
    writes = (folder / "writes").read_text().split() if (folder / "writes").exists() else []
    if writes[-1:] == ["start"]:
        log("beside", RUN)
    back, other = folder / "back", folder / "other"
    here = [] if back.exists() and time.time() < float(back.read_text()) else ["999000001"]
    here += [other.read_text().split()[1].lstrip("0")] if other.exists() else []
    for n, serial in enumerate(here):
        print(f"J-Link[{n}]: Connection: USB, Serial number: {serial}, ProductName: J-Link")
    print("Script processing completed.")
    sys.exit(0)
SERIAL = next((line.split()[1].lstrip("0") for line in script.splitlines()
               if line.startswith("SelectEmuBySN ")), "999000001")
kind = ("write" if "loadbin" in script else "read" if is_halt_check(script)
        else "halted" if is_halted_read(script) else "compare" if is_board_read(script)
        else "reset" if "\nr0\n" in script else "boot" if "mem32" in script
        else "id" if Path(sys.argv[-1]).name.startswith(("tan-flash-", "session")) else "identify")
for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), stopped)
board = Board()
if MRAM.exists():
    board.sectors = pickle.loads(MRAM.read_bytes())
if kind == "write":
    log("writes", "start")
looks_at_the_probe(kind)
log("order", f"{RUN} {kind} start")
log("opened", f"{RUN} {SERIAL}")
log("sessions", f"{kind} {os.environ.get('JLINK_RUN_MAX_ATTEMPTS')}")
while kind != "id" and (folder / "hold").exists() and not (folder / "go").exists():
    time.sleep(0.01)
while (folder / f"hold-{kind}").exists():
    time.sleep(0.01)
text, status = board.run(script, stop_at=half_way if kind == "write" else None)
save()
if kind == "compare" and (folder / "first-read").exists():
    if (folder / "first-read").read_text() == "lockup":
        text = text.replace(RUNNING, "02190001")
    else:
        first = Path(next(path for name, path, *_ in parse(script) if name == "savebin"))
        first.write_bytes(bytes(8) + first.read_bytes()[8:])
if kind == "write" and (folder / "bad").exists():
    (folder / "bad").unlink()
    good, _, _rest = text.rpartition("Verify successful.")
    text = f"{good}ERROR: Verify failed.\n\nScript processing completed.\n"
    status = 1
if kind in ("identify", "reset"):  # `tan probe identify` and `tan reset`
    time.sleep(float(os.environ.get("TAN_TEST_SESSION_S", "0")))
if kind in ("identify", "reset", "id"):
    text = text.replace("J-Link>SWDReadDP 0\n", "J-Link>SWDReadDP 0\nRead DP register 0 = 0x4C013477\n").replace(
        "V10.16\n", f"V10.16\nS/N: {SERIAL}\n", 1)
else:  # each `connect` shows the chip ID (tan-cli#1712)
    text = text.replace("J-Link>connect\n", "J-Link>connect\nFound SW-DP with ID 0x4C013477\n")
if kind == "write":
    log("writes", "end")
    log("done", "")
try:
    sys.stdout.write(text)
    sys.stdout.flush()
except OSError:  # its tan has gone, and with it the pipe: that ends a real J-Link
    ends("stopped")
    os._exit(1)
ends("good")
sys.exit(status)
