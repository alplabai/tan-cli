# SPDX-License-Identifier: Apache-2.0
"""A stand-in for J-Link (tan-cli#1731): prints like it and "writes" `flash.bin` in 1 KiB steps.
Half way it waits for the file `go`, so that a test decides what happens in the middle of a write.
It logs its starts and signals. Usage: fake_jlink.py <folder> [mode]
Without the mode `uncounted` it also prints what a wrapper that counts its starts adds.
Modes: write, uncounted, quiet, leave, leave-other-stdout, dies, crashes, background"""
import os
import signal
import subprocess
import sys
import time

folder, how = sys.argv[1], (sys.argv[2:] or ["write"])[0]
STEPS = 64


def log(name, text):
    with open(os.path.join(folder, name), "a", encoding="utf-8") as fh:
        fh.write(f"{text}\n")


if how.startswith("leave"):  # a wrapper that ends before J-Link does
    other = {"stdout": subprocess.DEVNULL} if how == "leave-other-stdout" else {}
    subprocess.Popen([sys.executable, __file__, folder], **other)
    sys.exit(0)
if how in ("dies", "crashes"):  # like a lost ssh: J-Link goes on where tan cannot see it
    env = {k: v for k, v in os.environ.items() if k != "TAN_JLINK_RUN_ID"}
    subprocess.Popen([sys.executable, __file__, folder], env=env, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    while not os.path.exists(os.path.join(folder, "half")):
        time.sleep(0.01)
    if how == "crashes" and os.name == "nt":
        os._exit(0xC0000005 - (1 << 32))
    if how == "crashes":
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        os.kill(os.getpid(), signal.SIGSEGV)
    sys.exit(255)


def stopped(number, _frame):
    log("signals", number)
    os._exit(1)


for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), stopped)

log("starts", f"{os.getpid()} {os.environ.get('JLINK_RUN_MAX_ATTEMPTS')}")
print("SEGGER J-Link Commander V9.99 (Compiled Jan  1 2026 00:00:00)", flush=True)
if how != "quiet":
    print("Connecting to target via SWD\nFound SW-DP with ID 0x4C013477", flush=True)
print("no input" if os.name == "nt" or not sys.stdin.read(1) else "input", flush=True)
with open(os.path.join(folder, "flash.bin"), "ab", buffering=0) as flash:
    for step in range(STEPS):
        if step == STEPS // 2:
            log("half", "")
            end = time.monotonic() + 60
            while not os.path.exists(os.path.join(folder, "go")):
                if time.monotonic() > end:
                    sys.exit(3)
                time.sleep(0.01)
        flash.write(bytes([step]) * 1024)
        print(f"Programming flash [{step * 100 // STEPS:3d}%]", file=sys.stdout, flush=True)
        print("progress", file=sys.stderr, flush=True)
        time.sleep(0.005)
if how == "background":  # a helper program that outlives J-Link and has its output open
    subprocess.Popen([sys.executable, "-c", "import os, sys, time\nend = time.monotonic() + 60\n"
                      "while not os.path.exists(sys.argv[1]) and time.monotonic() < end:\n"
                      "    time.sleep(0.01)", os.path.join(folder, "release")])
if how != "uncounted":
    print("TAN_JLINK_STARTS=1", file=sys.stderr, flush=True)
print("O.K.\nScript processing completed.", flush=True)
log("done", "")
