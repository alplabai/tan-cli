# SPDX-License-Identifier: Apache-2.0
"""`tan bootstrap --toolchain llvm`: install the pinned Zephyr SDK LLVM
toolchain into the existing GNU store as `<store>/llvm` (alp-sdk#3200 step 2,
tan-cli#1634). Opt-in only; `tan build` never downloads it.

Order: the GNU store must already be verified (the minimal SDK's
`cmake/zephyr/llvm/` is what makes `<store>/llvm` usable); then, holding the
store's LLVM lock, download + sha256 against the pin, extract into
`<store>/llvm.tmp-<pid>`, probe `clang`, `ld.lld` and `lib/clang-runtimes`
there and compare its size with alp-sdk's measurement, swap it in for any old
`llvm/`, and write the separate LLVM stamp LAST. A stamp therefore only ever
describes a tree that passed the probe. An unstamped `llvm/` (a kill between
the swap and the stamp) is moved aside and replaced by the next run only in a
tan-owned store; under an adopted `ALP_TOOLCHAIN_ROOT` tan refuses and tells
the user to remove it by hand, as for the GNU store. Decisions live in
`tan.core.toolchain_llvm`.
"""
from __future__ import annotations

import contextlib
import os
import platform
import secrets
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from tan.core import toolchain_llvm as llvm
from tan.core import toolchain_provision as tp
from tan.core.atomic_write import atomic_write_text
from tan.core.bootstrap_outside import megabytes
from tan.core.file_lock import exclusive_lock
from tan.core.probe import probe_status

if TYPE_CHECKING:  # bootstrap_cmd imports THIS module lazily; no runtime import back
    from tan.commands.bootstrap_cmd import Log, Runner

#: Issue-code suffix (`bootstrap.<suffix>`), a `WORKSPACE_BLOCKING` member: the
#: caller asked for LLVM explicitly, so not getting it fails the run.
FAILED = "llvm-install"

#: Non-blocking: the deepest LLVM path passes Windows MAX_PATH.
LONG_PATH = "llvm-long-path"

_WHAT = "the LLVM toolchain"
_RETRY = "tan bootstrap --toolchain llvm"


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


def content_bytes(tree: Path) -> int:
    """Sum of `lstat` sizes of every file and symlink under `tree` (directories
    excluded), the figure alp-sdk measured. Symlinks are never followed.
    Raises `OSError` when any part of the tree cannot be read: a walk that
    silently skipped a directory would under-count and mislead."""

    def unreadable(err: OSError) -> None:
        raise err

    total = 0
    for root, _dirs, files in os.walk(tree, onerror=unreadable):
        for name in files:
            total += os.lstat(os.path.join(root, name)).st_size
    return total


def read_llvm_stamp(store_dir: Path) -> llvm.LlvmStamp | None:
    try:
        text = (store_dir / llvm.LLVM_STAMP_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return llvm.parse_llvm_stamp(text)


def _reclaim_wreckage(store_dir: Path) -> None:
    """Delete `llvm.tmp-*` leftovers. Called only while holding the store's
    LLVM lock, so none of them can belong to a live run. Never raises."""
    try:
        for candidate in store_dir.glob(llvm.wreckage_glob_pattern()):
            if candidate.is_dir() and not candidate.is_symlink():
                shutil.rmtree(candidate, ignore_errors=True)
    except OSError:
        pass


def remove_store_unless_llvm_busy(store_dir: Path) -> bool:
    """For the GNU phase replacing a stale store: `False`, removing nothing,
    while another run holds the store's LLVM lock; else `rmtree` the store and
    return `True` (`OSError` from the removal propagates). On POSIX the lock is
    held through the removal. Windows cannot delete the open lock file, so
    there it is released first, which leaves a window of one `rmtree` call for
    an LLVM run to start; that run then fails on the vanished store instead of
    stamping anything. A store without the lock file (rc2, or no LLVM run yet)
    gains one here only for the moment before it is deleted."""
    with exclusive_lock(store_dir / llvm.LLVM_LOCK_FILENAME) as held:
        if not held:
            return False
        if os.name != "nt":
            shutil.rmtree(store_dir)
            return True
    shutil.rmtree(store_dir)
    return True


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
    return llvm.store_llvm_state(store_dir, manifest, host, is_windows=is_windows).installed


def _preflight(log: Log, store_dir: Path, manifest, art, *, adopted: bool, is_windows: bool) -> bool:
    """Every refusal that must happen before the download. `True` to proceed."""
    from tan.commands.bootstrap_cmd import _free_disk_bytes  # noqa: PLC0415
    from tan.commands.bootstrap_toolchain_fetch import _find_seven_zip  # noqa: PLC0415

    tree = store_dir / llvm.LLVM_DIR
    if tree.exists() and adopted:
        log.warn(
            FAILED,
            f"{tree} exists but is not a verified tan LLVM install (no matching stamp, or "
            f"clang, ld.lld or lib/clang-runtimes is missing) -- ALP_TOOLCHAIN_ROOT points "
            f"at an adopted directory tan does not delete or repair on your behalf, so "
            f"nothing was downloaded. Remove it yourself, then re-run `{_RETRY}`.",
        )
        return False
    if tree.exists():
        log.line(f"{tree} is not a verified LLVM install; it is replaced once the new one checks out")
    if art.filename.endswith(".7z") and _find_seven_zip() is None:
        log.warn(
            FAILED,
            f"No 7-Zip (7z, 7za, 7zr, 7zz or 7zzs) on PATH to extract {art.filename} -- "
            f"install it (`winget install -e --id 7zip.7zip`), then re-run `{_RETRY}`.",
        )
        return False
    need = llvm.llvm_disk_need(manifest, art)
    free = _free_disk_bytes(store_dir)
    refusal = llvm.llvm_disk_refusal(free, need, art.host) if free is not None else None
    if refusal is not None:
        log.warn(FAILED, f"cannot install {_WHAT}: {refusal}")
        return False
    extract_dir = store_dir / f"{llvm.LLVM_TMP_PREFIX}{os.getpid()}"
    long_path = llvm.long_path_warning(str(extract_dir), is_windows=is_windows)
    if long_path is not None:
        log.warn(LONG_PATH, long_path)
    for line in llvm.consent_lines(manifest, art, need):
        log.line(line)
    return True


def _swap_in(log: Log, extract_dir: Path, store_dir: Path) -> Path | None:
    """Move any old `llvm/` aside, then the new one in. Returns the aside dir
    (maybe absent) for deletion after the stamp, or `None` after a warning.
    The old stamp goes first, so no stamp ever names an unprobed tree."""
    from tan.commands.bootstrap_toolchain_fetch import _rename_with_retry  # noqa: PLC0415

    target = store_dir / llvm.LLVM_DIR
    old = store_dir / f"{llvm.LLVM_OLD_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"
    try:
        (store_dir / llvm.LLVM_STAMP_FILENAME).unlink(missing_ok=True)
        if target.exists() or target.is_symlink():
            _rename_with_retry(target, old)
        _rename_with_retry(extract_dir / llvm.LLVM_DIR, target)
    except OSError as err:
        log.warn(FAILED, f"cannot move {extract_dir / llvm.LLVM_DIR} into {target}: {err}")
        return None
    return old


def _verify_extracted(log: Log, manifest, art, extract_dir: Path, *, is_windows: bool):
    """Probe + size check on the extracted tree. The stamp, or `None` after a warning."""
    clang, lld, runtimes = probe_llvm(extract_dir, is_windows=is_windows)
    if not (clang and lld and runtimes):
        log.warn(
            FAILED,
            f"{art.filename} extracted and matched the pin, but the probe failed in "
            f"{extract_dir} (clang ran: {bool(clang)}, ld.lld ran: {bool(lld)}, "
            f"lib/clang-runtimes present: {runtimes}) -- NOT moving it into place or "
            f"stamping it. The next `{_RETRY}` reclaims it.",
        )
        return None
    try:
        extracted = content_bytes(extract_dir / llvm.LLVM_DIR)
    except OSError as err:
        log.warn(FAILED, f"cannot read the extracted tree in {extract_dir} to check its size: {err} -- NOT stamping it.")
        return None
    size = llvm.tree_size_refusal(extracted, llvm.measured_extracted_bytes(manifest, art.host))
    if size is not None:
        log.warn(FAILED, f"{art.filename} matched the pin, but {size} -- NOT stamping it. Re-run `{_RETRY}`.")
        return None
    return llvm.new_llvm_stamp(manifest, art, clang, lld, runtimes)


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
        _report_fetch_failure(log, store_dir, manifest, art, outcome, what=_WHAT, retry=_RETRY)
        return
    stamp = _verify_extracted(log, manifest, art, extract_dir, is_windows=is_windows)
    old = _swap_in(log, extract_dir, store_dir) if stamp is not None else None
    if old is None:
        return
    try:
        atomic_write_text(store_dir / llvm.LLVM_STAMP_FILENAME, llvm.render_llvm_stamp(stamp))
    except OSError as err:
        log.warn(FAILED, f"LLVM installed in {store_dir} but its stamp could not be written: {err}")
        return
    shutil.rmtree(old, ignore_errors=True)
    shutil.rmtree(extract_dir, ignore_errors=True)
    log.line(
        f"LLVM toolchain installed, probed and stamped: {store_dir / llvm.LLVM_DIR} "
        f"({stamp.clang_version}; {stamp.lld_version})"
    )


def _plan(log: Log, runner: Runner, manifest, art, store_dir: Path, *, gnu_ok: bool, gnu_planned: bool) -> None:
    """--dry-run: list the download only when a real run would reach it."""
    if not (gnu_ok or gnu_planned):
        log.line(
            f"--toolchain llvm would refuse: {store_dir} holds no verified Zephyr SDK "
            f"{manifest.version} + arm-zephyr-eabi install, and this run does not install one"
        )
        return
    when = "" if gnu_ok else " after the GNU install above"
    runner.planned.append(
        ["#", "tan", "downloads", manifest.base_url.rstrip("/") + "/" + art.filename,
         f"(sha256 checked against alp-sdk's pin {art.sha256})", f"into {store_dir / llvm.LLVM_DIR}{when}"]
    )


def llvm_phase(
    log: Log, runner: Runner, sdk_root: str, *, is_windows: bool, gnu_planned: bool = True
) -> None:
    """Install the pinned LLVM toolchain. Runs after the GNU phase;
    `gnu_planned` says whether that phase ran (it is skipped under
    `--no-toolchain`/`--no-west`). Every failure is `log.warn(FAILED |
    toolchain-*)`, which blocks `complete.`."""
    from tan.commands.bootstrap_cmd import _toolchain_root_and_leaf  # noqa: PLC0415

    resolved = _resolve(log, sdk_root)
    if resolved is None:
        return
    manifest, host, art = resolved
    root, leaf, adopted = _toolchain_root_and_leaf(manifest)
    store_dir = root / leaf
    gnu_ok = _gnu_store_verified(store_dir, manifest, host, is_windows=is_windows)
    installed = gnu_ok and _llvm_installed(store_dir, manifest, host, is_windows=is_windows)
    if not installed and (gnu_ok or (runner.dry_run and gnu_planned)):
        runner.outside.add(
            str(store_dir / llvm.LLVM_DIR),
            f"gets the Zephyr SDK LLVM toolchain (download: {megabytes(art.size_bytes)})",
        )
    if runner.dry_run and installed:
        log.line(f"LLVM toolchain already installed and stamped: {store_dir / llvm.LLVM_DIR}")
        return
    if runner.dry_run:
        _plan(log, runner, manifest, art, store_dir, gnu_ok=gnu_ok, gnu_planned=gnu_planned)
        return
    if not gnu_ok:
        log.warn(
            FAILED,
            f"cannot install {_WHAT}: it goes into the Zephyr SDK store {store_dir}, which "
            f"holds no verified Zephyr SDK {manifest.version} + arm-zephyr-eabi install. "
            f"Run `tan bootstrap` without --no-toolchain/--no-west first.",
        )
        return
    with contextlib.ExitStack() as stack:
        try:
            held = stack.enter_context(exclusive_lock(store_dir / llvm.LLVM_LOCK_FILENAME))
        except OSError as err:
            log.warn(FAILED, f"cannot lock {store_dir / llvm.LLVM_LOCK_FILENAME}: {err}")
            return
        if not held:
            log.warn(
                FAILED,
                f"another tan bootstrap is installing {_WHAT} into {store_dir} right now; "
                f"let it finish, then re-run `{_RETRY}`.",
            )
            return
        _locked(log, manifest, host, art, store_dir, adopted=adopted, is_windows=is_windows)


def _locked(log: Log, manifest, host: str, art, store_dir: Path, *, adopted: bool, is_windows: bool) -> None:
    _reclaim_wreckage(store_dir)
    if _llvm_installed(store_dir, manifest, host, is_windows=is_windows):
        log.line(f"LLVM toolchain already installed and stamped: {store_dir / llvm.LLVM_DIR}")
        return
    if _preflight(log, store_dir, manifest, art, adopted=adopted, is_windows=is_windows):
        _install(log, manifest, art, store_dir, is_windows=is_windows)
