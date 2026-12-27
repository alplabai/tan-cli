# SPDX-License-Identifier: Apache-2.0
"""A helper that a rebuild of `west` leaves, or with `program` a wrapper around J-Link (tan-cli#1731).
It opens its own session only after tan has seen it: `flash_tan.py` notes in the file `looked` which
programs tan counts.
Usage: late_helper.py <folder> [program ...]"""
import os
import subprocess
import sys
import time
from pathlib import Path

folder = Path(sys.argv[1])
end = time.monotonic() + 60
while not (folder / "looked").exists() or str(os.getpid()) not in (folder / "looked").read_text().split():
    if time.monotonic() > end:
        sys.exit(3)
    time.sleep(0.01)
os.setsid()
(folder / "own-session").touch()
if sys.argv[2:]:
    sys.exit(subprocess.call(sys.argv[2:]))
time.sleep(60)
