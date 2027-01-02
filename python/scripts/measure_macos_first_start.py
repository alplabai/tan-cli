#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1506: time the FIRST start of a freshly unpacked `tan` on macOS.

Input is the archive that `build_binary.sh` makes. Every sample unpacks it
again, so each copy is new to the system. Then `tan --version` runs once (the
first start) and a few times more (the later starts).

The states are a grid of two questions:

* quarantine: no `com.apple.quarantine`, or set on every file, as macOS does
  when a program that came through a browser is unpacked;
* natives: all native libraries; half of the ones that `--version` does not
  need removed; all of those removed.

Phase 1 runs the two states with all libraries BEFORE any other start of this
program on the host. Finding the removable libraries needs many starts, and a
system-wide result cache could make later copies fast. Phase 2 runs the full
grid after that. So "all" is there twice, and a difference between the phases
shows such a cache.

A start that fails or hangs is a result (macOS may refuse a quarantined
program), not an error of this script. Only stdlib; also runs on Linux, without
the quarantine states, to try the script itself.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

#: Mach-O 64-bit little-endian, Mach-O fat, ELF.
NATIVE_MAGICS = (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\x7fELF")
#: The form Safari writes: flags;time in hex;program;id.
QUARANTINE = "0081;{:x};Safari;00000000-0000-0000-0000-000000000000"


def natives(root: Path) -> list[Path]:
    """Every native library below `root`, without `tan` itself."""
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file() or path == root / "tan":
            continue
        with path.open("rb") as handle:
            if handle.read(4) in NATIVE_MAGICS:
                found.append(path)
    return found


def unpack(archive: Path, parent: Path) -> Path:
    target = Path(tempfile.mkdtemp(dir=parent))
    with tarfile.open(archive) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(target, filter="data")
        else:
            tar.extractall(target)
    return target / "tan"


def start(tan_dir: Path, timeout: float) -> dict:
    """One `tan --version`: the seconds and how it ended."""
    begin = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(tan_dir / "tan"), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"seconds": time.perf_counter() - begin, "end": "timeout"}
    seconds = time.perf_counter() - begin
    if proc.returncode == 0 and proc.stdout.startswith("tan "):
        return {"seconds": seconds, "end": "ok"}
    return {
        "seconds": seconds,
        "end": f"exit {proc.returncode}",
        "stderr": proc.stderr.strip()[-300:],
    }


def removable(tan_dir: Path, timeout: float) -> list[str]:
    """Libraries that can go, all together, while `--version` still works."""
    gone = []
    for path in natives(tan_dir):
        aside = path.with_name(path.name + ".aside")
        path.rename(aside)
        if start(tan_dir, timeout)["end"] == "ok":
            gone.append(str(path.relative_to(tan_dir)))
        else:
            aside.rename(path)
    return gone


def set_quarantine(tan_dir: Path) -> None:
    value = QUARANTINE.format(int(time.time()))
    paths = [str(tan_dir)] + [
        str(p) for p in tan_dir.rglob("*") if not p.is_symlink()
    ]
    for at in range(0, len(paths), 200):
        subprocess.run(
            ["/usr/bin/xattr", "-w", "com.apple.quarantine", value, *paths[at : at + 200]],
            check=True,
        )


def sample(
    archive: Path, parent: Path, remove: list[str], quarantine: bool, later: int, timeout: float
) -> dict:
    tan_dir = unpack(archive, parent)
    for name in remove:
        (tan_dir / name).unlink()
    if quarantine:
        set_quarantine(tan_dir)
    left = len(natives(tan_dir))
    first = start(tan_dir, timeout)
    # After a refused start, more starts only add more timeouts.
    rest = [start(tan_dir, timeout) for _ in range(later)] if first["end"] == "ok" else []
    return {"natives": left, "first": first, "later": rest}


def spread(starts: list[dict]) -> str:
    good = [s["seconds"] for s in starts if s["end"] == "ok"]
    if not good:
        return "-"
    return f"{min(good):.2f} / {statistics.median(good):.2f} / {max(good):.2f}"


def table(results: list[dict]) -> str:
    lines = [
        "| Phase | Quarantine | Libraries | Native files | First start, s (min / median / max)"
        " | Later starts, s (min / median / max) | First starts in order, s | Failed first starts |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in results:
        firsts = [s["first"] for s in row["samples"]]
        later = [s for one in row["samples"] for s in one["later"]]
        bad = [s["end"] for s in firsts if s["end"] != "ok"]
        lines.append(
            f"| {row['phase']} | {'set' if row['quarantine'] else 'no'} | {row['libraries']} "
            f"| {row['samples'][0]['natives']} | {spread(firsts)} | {spread(later)} "
            f"| {', '.join(format(s['seconds'], '.2f') for s in firsts)} "
            f"| {', '.join(bad) or '0'} |"
        )
    return "\n".join(lines)


def host_facts() -> dict:
    """What decides how macOS checks a program."""
    facts = {"platform": platform.platform(), "machine": platform.machine()}
    if sys.platform == "darwin":
        for name, argv in (
            ("sw_vers", ["sw_vers"]),
            ("gatekeeper", ["spctl", "--status"]),
            ("sip", ["csrutil", "status"]),
        ):
            proc = subprocess.run(argv, capture_output=True, text=True)
            facts[name] = " ".join((proc.stdout + proc.stderr).split())
    return facts


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--archive", required=True, type=Path, help="dist/tan.tar.gz")
    ap.add_argument("--copies", type=int, default=5, help="fresh copies for each state")
    ap.add_argument("--later", type=int, default=3, help="later starts of each copy")
    ap.add_argument("--timeout", type=float, default=60.0, help="seconds for one start")
    ap.add_argument("--json", type=Path, help="write all samples here")
    args = ap.parse_args()
    if args.copies < 1 or args.later < 0:
        ap.error("--copies must be 1 or more, --later 0 or more")

    marks = [False, True] if sys.platform == "darwin" else [False]
    results: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="tan-first-start-") as tmp:
        parent = Path(tmp)

        def phase(number: int, sets: list[tuple[str, list[str]]]) -> None:
            rows = [
                {"phase": number, "quarantine": q, "libraries": name, "remove": gone, "samples": []}
                for name, gone in sets
                for q in marks
            ]
            # One copy of every state per round: a slow minute hits all states.
            for _ in range(args.copies):
                for row in rows:
                    row["samples"].append(
                        sample(
                            args.archive, parent, row["remove"], row["quarantine"],
                            args.later, args.timeout,
                        )
                    )
            results.extend(rows)

        phase(1, [("all", [])])
        gone = removable(unpack(args.archive, parent), args.timeout)
        phase(2, [("all", []), ("half removed", gone[::2]), ("only needed ones", gone)])

    facts = host_facts()
    print("\n".join(f"- {key}: {value}" for key, value in facts.items()))
    print(f"- native files that `--version` does not need: {len(gone)}\n")
    print(table(results))
    if args.json:
        document = {"host": facts, "removable": gone, "results": results}
        args.json.write_text(json.dumps(document, indent=2) + os.linesep, encoding="utf-8")
    if not any(s["first"]["end"] == "ok" for row in results for s in row["samples"]):
        print("error: no first start worked, so nothing was measured", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
