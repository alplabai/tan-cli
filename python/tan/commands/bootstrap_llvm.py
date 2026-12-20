# SPDX-License-Identifier: Apache-2.0
"""`tan bootstrap --toolchain llvm`: install the pinned Zephyr SDK LLVM
toolchain into the existing GNU store as `<store>/llvm` (alp-sdk#3200 step 2,
tan-cli#1634). Opt-in only; `tan build` never downloads it.

Order: the GNU store must already be verified (the minimal SDK's
`cmake/zephyr/llvm/` is what makes `<store>/llvm` usable), then download +
sha256 against the pin, extract into `<store>/llvm.tmp-<pid>`, probe `clang` and
`ld.lld` there, move `llvm/` into place, and write the separate LLVM stamp
LAST. Decisions live in `tan.core.toolchain_llvm`.
"""
from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from tan.core import toolchain_llvm as llvm
from tan.core import toolchain_provision as tp
from tan.core.atomic_write import atomic_write_text
from tan.core.probe import probe_status

if TYPE_CHECKING:  # bootstrap_cmd imports THIS module lazily; no runtime import back
    from tan.commands.bootstrap_cmd import Log, Runner

#: Issue-code suffix (`bootstrap.<suffix>`), a `WORKSPACE_BLOCKING` member: the
#: caller asked for LLVM explicitly, so not getting it fails the run.
FAILED = "llvm-install"

_WHAT = "the LLVM toolchain"


def _first_line(path: Path) -> str:
    """First line of `<path> --version`, or "" when it did not run cleanly."""
    if not path.is_file():
        return ""
    ran, out = probe_status([str(path), "--version"])
    if not ran or not out:
        return ""
    return next((line.strip() for line in out.splitlines() if line.strip()), "")


def probe_llvm(base: Path, *, is_windows: bool) -> tuple[str, str, bool]:
    """`(clang banner, ld.lld banner, clang-runtimes present)` for the tree at
    `base/llvm`. Empty strings mean the binary did not run."""
    clang = _first_line(base.joinpath(*llvm.clang_relpath(is_windows=is_windows)))
    lld = _first_line(base.joinpath(*llvm.lld_relpath(is_windows=is_windows)))
    runtimes = base.joinpath(llvm.LLVM_DIR, *llvm.CLANG_RUNTIMES_RELPATH).is_dir()
    return clang, lld, runtimes


def read_llvm_stamp(store_dir: Path) -> llvm.LlvmStamp | None:
    try:
        text = (store_dir / llvm.LLVM_STAMP_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return llvm.parse_llvm_stamp(text)


def _reclaim_wreckage(store_dir: Path) -> None:
    """Delete an interrupted attempt's `llvm.tmp-*` siblings. Never raises."""
    try:
        for candidate in store_dir.glob(llvm.wreckage_glob_pattern()):
            if candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
    except OSError:
        pass


def _resolve(log: Log, sdk_root: str):
    """`(manifest, host_key, artifact)` or `None` after a recorded refusal."""
    from tan.commands.bootstrap_cmd import load_toolchain_manifest  # noqa: PLC0415

    manifest, err = load_toolchain_manifest(sdk_root)
    if manifest is None:
        log.warn(FAILED, f"cannot install {_WHAT}: {err}")
        return None
    host = tp.toolchain_host_key(sys.platform, platform.machine())
    if isinstance(host, tp.UnsupportedHost):
        log.warn(FAILED, f"cannot install {_WHAT}: {host.reason}")
        return None
    art = llvm.llvm_artifact(manifest, host)
    if art is None:
        count = len(llvm.llvm_rows(manifest, host))
        log.warn(
            FAILED,
            f"cannot install {_WHAT}: alp-sdk's metadata/toolchains.json lists {count} "
            f"{llvm.LLVM_COMPONENT} rows for {host}, not exactly one -- this alp-sdk "
            f"checkout does not pin an LLVM toolchain for this host.",
        )
        return None
    return manifest, host, art


def _gnu_store_verified(store_dir: Path, manifest, host: str, *, is_windows: bool) -> bool:
    from tan.commands.bootstrap_cmd import _read_toolchain_stamp  # noqa: PLC0415

    stamp = _read_toolchain_stamp(store_dir)
    return tp.stamp_matches_pin(stamp, manifest, host) and tp.store_compiler_present(
        store_dir, is_windows=is_windows
    )


def _llvm_installed(store_dir: Path, manifest, host: str, *, is_windows: bool) -> bool:
    verdict = llvm.llvm_stamp_verdict(read_llvm_stamp(store_dir), manifest, host)
    clang = store_dir.joinpath(*llvm.clang_relpath(is_windows=is_windows))
    return verdict is llvm.LlvmVerdict.MATCH and clang.is_file()


def _preflight(log: Log, store_dir: Path, manifest, art, *, adopted: bool, is_windows: bool) -> bool:
    """Every refusal that must happen before the download. `True` to proceed."""
    from tan.commands.bootstrap_cmd import _free_disk_bytes  # noqa: PLC0415
    from tan.commands.bootstrap_toolchain_fetch import _find_seven_zip  # noqa: PLC0415

    if adopted and (store_dir / llvm.LLVM_DIR).exists():
        log.warn(
            FAILED,
            f"{store_dir / llvm.LLVM_DIR} exists but is not a verified tan LLVM install -- "
            f"ALP_TOOLCHAIN_ROOT points at an adopted directory tan does not delete or "
            f"repair on your behalf, so nothing was downloaded. Remove it yourself, then "
            f"re-run `tan bootstrap --toolchain llvm`.",
        )
        return False
    if art.filename.endswith(".7z") and _find_seven_zip() is None:
        log.warn(
            FAILED,
            f"No 7-Zip (7z, 7za, 7zr, 7zz or 7zzs) on PATH to extract {art.filename} -- "
            f"install it (`winget install -e --id 7zip.7zip`), then re-run "
            f"`tan bootstrap --toolchain llvm`.",
        )
        return False
    need = llvm.llvm_disk_need(manifest, art)
    free = _free_disk_bytes(store_dir)
    refusal = llvm.llvm_disk_refusal(free, need, art.host) if free is not None else None
    if refusal is not None:
        log.warn(FAILED, f"cannot install {_WHAT}: {refusal}")
        return False
    for line in llvm.consent_lines(manifest, art, need):
        log.line(line)
    return True


def _place(log: Log, extract_dir: Path, store_dir: Path) -> bool:
    """Replace `<store>/llvm` with `extract_dir/llvm`. The old LLVM stamp goes
    first, so no crash point leaves a stamp over a tree it did not check."""
    from tan.commands.bootstrap_toolchain_fetch import _rename_with_retry  # noqa: PLC0415

    target = store_dir / llvm.LLVM_DIR
    try:
        (store_dir / llvm.LLVM_STAMP_FILENAME).unlink(missing_ok=True)
        if target.exists():
            shutil.rmtree(target)
        _rename_with_retry(extract_dir / llvm.LLVM_DIR, target)
    except OSError as err:
        log.warn(FAILED, f"cannot move {extract_dir / llvm.LLVM_DIR} into {target}: {err}")
        return False
    shutil.rmtree(extract_dir, ignore_errors=True)
    return True


def _install(log: Log, manifest, art, store_dir: Path, *, is_windows: bool) -> None:
    from tan.commands import bootstrap_toolchain_fetch as fetch  # noqa: PLC0415
    from tan.commands.bootstrap_cmd import _fetch_with_retries, _report_fetch_failure  # noqa: PLC0415

    extract_dir = store_dir / f"{llvm.LLVM_TMP_PREFIX}{os.getpid()}"
    log.line(f"Downloading {art.filename} and checking its sha256 against alp-sdk's pin")

    def attempt():
        shutil.rmtree(extract_dir, ignore_errors=True)  # a previous retry's partial extract
        return fetch.install_pinned_llvm(manifest.base_url, art, extract_dir)

    outcome = _fetch_with_retries(attempt)
    if outcome.kind != "ok":
        _report_fetch_failure(log, store_dir, manifest, art, outcome, what=_WHAT)
        return
    clang, lld, runtimes = probe_llvm(extract_dir, is_windows=is_windows)
    if not (clang and lld and runtimes):
        log.warn(
            FAILED,
            f"{art.filename} extracted and matched the pin, but the probe failed in "
            f"{extract_dir} (clang ran: {bool(clang)}, ld.lld ran: {bool(lld)}, "
            f"lib/clang-runtimes present: {runtimes}) -- NOT moving it into place or "
            f"stamping it. The next `tan bootstrap` reclaims it.",
        )
        return
    if not _place(log, extract_dir, store_dir):
        return
    stamp = llvm.new_llvm_stamp(manifest, art, clang, lld, runtimes)
    try:
        atomic_write_text(store_dir / llvm.LLVM_STAMP_FILENAME, llvm.render_llvm_stamp(stamp))
    except OSError as err:
        log.warn(FAILED, f"LLVM installed in {store_dir} but its stamp could not be written: {err}")
        return
    log.line(f"LLVM toolchain installed, probed and stamped: {store_dir / llvm.LLVM_DIR} ({clang}; {lld})")


def llvm_phase(log: Log, runner: Runner, sdk_root: str, *, is_windows: bool) -> None:
    """Install the pinned LLVM toolchain. Runs after the GNU phase; every
    failure is `log.warn(FAILED | toolchain-pin-*)`, which blocks `complete.`."""
    from tan.commands.bootstrap_cmd import _toolchain_root_and_leaf  # noqa: PLC0415

    resolved = _resolve(log, sdk_root)
    if resolved is None:
        return
    manifest, host, art = resolved
    root, leaf, adopted = _toolchain_root_and_leaf(manifest)
    store_dir = root / leaf
    if runner.dry_run:
        runner.planned.append(
            ["#", "tan", "downloads", manifest.base_url.rstrip("/") + "/" + art.filename,
             f"(sha256 checked against alp-sdk's pin {art.sha256})", f"into {store_dir / llvm.LLVM_DIR}"]
        )
        return
    if not _gnu_store_verified(store_dir, manifest, host, is_windows=is_windows):
        log.warn(
            FAILED,
            f"cannot install {_WHAT}: it goes into the Zephyr SDK store {store_dir}, which "
            f"holds no verified Zephyr SDK {manifest.version} + arm-zephyr-eabi install. "
            f"Run `tan bootstrap` without --no-toolchain/--no-west first.",
        )
        return
    _reclaim_wreckage(store_dir)
    if _llvm_installed(store_dir, manifest, host, is_windows=is_windows):
        log.line(f"LLVM toolchain already installed and stamped: {store_dir / llvm.LLVM_DIR}")
        return
    if _preflight(log, store_dir, manifest, art, adopted=adopted, is_windows=is_windows):
        _install(log, manifest, art, store_dir, is_windows=is_windows)
