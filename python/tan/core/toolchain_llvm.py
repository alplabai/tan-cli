# SPDX-License-Identifier: Apache-2.0
"""Pure decisions for the opt-in Zephyr SDK LLVM toolchain (alp-sdk#3200 step
2, tan-cli#1634): `tan bootstrap --toolchain llvm` installs the pinned
`llvm-toolchain` row of `metadata/toolchains.json` into the EXISTING GNU store
as `<store>/llvm`, the `${ZEPHYR_SDK_INSTALL_DIR}/llvm` the minimal SDK's
`cmake/zephyr/llvm/` looks for.

**A separate stamp, on purpose.** The GNU stamp
(`toolchain_provision.STAMP_FILENAME`), `INSTALLED_COMPONENTS` and
`ToolchainManifest.digest` are untouched, so a tan 0.9.0-rc2 sharing the store
keeps reading its stamp as valid. LLVM gets [`LLVM_STAMP_FILENAME`], whose
digest covers its own row only.

No writes or downloads here. The only reads are the read-only probes
[`llvm_tree_complete`] and [`store_llvm_state`], the one install verdict
`tan build`, `tan doctor` and `tan bootstrap --toolchain llvm` share.
"""
from __future__ import annotations

import enum
import hashlib
import json
from dataclasses import dataclass

from tan.core.toolchain_provision import (
    DISK_MARGIN_RATIO,
    ToolchainArtifact,
    ToolchainManifest,
)

#: The `component` id of the rows this module installs.
LLVM_COMPONENT = "llvm-toolchain"

#: The installed tree's name inside the store, and the archive's one top-level dir.
LLVM_DIR = "llvm"

#: The per-component stamp, beside the GNU one in the store.
LLVM_STAMP_FILENAME = ".alp-toolchain-stamp.llvm-toolchain.json"

#: Scratch/extract siblings inside the store. Nothing else there carries it,
#: so a match at the start of a run is wreckage of an interrupted one.
LLVM_TMP_PREFIX = f"{LLVM_DIR}.tmp-"

#: `<runtimes>` the probe requires: Zephyr's LLVM toolchain links picolibc and
#: compiler-rt from here; a tree without it compiles but cannot link.
CLANG_RUNTIMES_RELPATH = ("lib", "clang-runtimes")

#: Used when `measuredFootprint.extractedBytes.llvmToolchain.<host>` is absent
#: (an alp-sdk before alp-sdk#3214, which already pins the LLVM rows). 3 GiB is
#: above the largest measured host (windows-x86_64, 2586074070 bytes); refusing
#: instead would make the opt-in unusable on those SDKs, and skipping the
#: preflight would let a ~2 GiB extract fail half-way.
LLVM_FALLBACK_EXTRACTED_BYTES = 3 * (1 << 30)


#: Where a replaced `llvm/` waits until the new one is stamped. Matches
#: [`wreckage_glob_pattern`], so a kill before its deletion is swept next run.
LLVM_OLD_PREFIX = f"{LLVM_TMP_PREFIX}old-"

#: Held (an OS advisory lock, released when the process dies) for the whole
#: LLVM phase. Only the holder sweeps `llvm.tmp-*`, so a sweep can never delete
#: a live run's extract or download dir -- including `llvm.tmp-dl-*`, whose
#: random suffix carries no pid to check.
LLVM_LOCK_FILENAME = ".alp-llvm-install.lock"

#: Longest member path inside the pinned archive, counted from (and including)
#: `llvm/`: 168 characters on linux-x86_64 and windows-x86_64, measured by
#: alp-sdk#3214 (its `measuredFootprint.notes`).
LLVM_LONGEST_MEMBER_CHARS = 168

#: Win32 MAX_PATH (260) less the terminating NUL.
WINDOWS_MAX_PATH_CHARS = 259


def wreckage_glob_pattern() -> str:
    """The glob run inside the store to find an interrupted LLVM attempt."""
    return f"{LLVM_TMP_PREFIX}*"


def clang_relpath(*, is_windows: bool) -> tuple[str, ...]:
    return (LLVM_DIR, "bin", "clang.exe" if is_windows else "clang")


def lld_relpath(*, is_windows: bool) -> tuple[str, ...]:
    return (LLVM_DIR, "bin", "ld.lld.exe" if is_windows else "ld.lld")


def llvm_tree_complete(store_dir, *, is_windows: bool) -> bool:
    """`clang`, `ld.lld` and `lib/clang-runtimes` all present under
    `store_dir/llvm` -- the same three paths the install probe checked."""
    try:
        return (
            store_dir.joinpath(*clang_relpath(is_windows=is_windows)).is_file()
            and store_dir.joinpath(*lld_relpath(is_windows=is_windows)).is_file()
            and store_dir.joinpath(LLVM_DIR, *CLANG_RUNTIMES_RELPATH).is_dir()
        )
    except OSError:
        return False


def long_path_warning(extract_dir: str, *, is_windows: bool) -> str | None:
    """On Windows, a warning when the deepest extracted path would pass
    MAX_PATH. Not a refusal: with `LongPathsEnabled` the install works."""
    if not is_windows:
        return None
    longest = len(extract_dir.rstrip("\\/")) + 1 + LLVM_LONGEST_MEMBER_CHARS
    if longest <= WINDOWS_MAX_PATH_CHARS:
        return None
    return (
        f"the deepest LLVM file would be {longest} characters long under {extract_dir} "
        f"(Windows MAX_PATH is {WINDOWS_MAX_PATH_CHARS}); extraction or later tools may "
        "fail unless long paths are enabled. Enable them (HKLM\\SYSTEM\\CurrentControlSet\\"
        "Control\\FileSystem LongPathsEnabled=1, then sign out and in) or set a shorter "
        "ALP_TOOLCHAIN_ROOT."
    )


#: The extracted tree's file + symlink bytes may fall this far below alp-sdk's
#: measured figure before tan calls it partial.
TREE_SIZE_MIN_RATIO = 0.98


def tree_size_refusal(content_bytes: int, measured: int | None) -> str | None:
    """`None` unless the extracted tree's file + symlink bytes are below
    [`TREE_SIZE_MIN_RATIO`] of alp-sdk's `extractedBytes.llvmToolchain.<host>`;
    `None` too when no figure is pinned.

    A lower bound, not equality. The field is documented as `du -sb` apparent
    size, and only linux-x86_64 was checked to the byte (1735066632 on gw). The
    windows figure came from Git Bash `du -sb` on NTFS and 7-Zip's total, and
    macos-aarch64's from ext4, not APFS, so a few bytes of filesystem or
    symlink-handling difference must not refuse every install with no way out.
    This only has to catch a clearly partial tree; the store lock already rules
    out a concurrent run, and the sha256 pin rules out a different archive."""
    if measured is None or content_bytes >= measured * TREE_SIZE_MIN_RATIO:
        return None
    return (
        f"the extracted tree holds {content_bytes} bytes of files, less than "
        f"{int(TREE_SIZE_MIN_RATIO * 100)}% of the {measured} alp-sdk measured for "
        f"this archive -- a partial extraction"
    )


def llvm_rows(manifest: ToolchainManifest, host_key: str) -> tuple[ToolchainArtifact, ...]:
    return tuple(a for a in manifest.artifacts_for_host(host_key) if a.component == LLVM_COMPONENT)


def llvm_artifact(manifest: ToolchainManifest, host_key: str) -> ToolchainArtifact | None:
    """This host's single `llvm-toolchain` row, or `None` (none, or several)."""
    rows = llvm_rows(manifest, host_key)
    return rows[0] if len(rows) == 1 else None


def row_digest(manifest: ToolchainManifest, art: ToolchainArtifact) -> str:
    """sha256 of a canonical JSON of the SDK version, `baseUrl` and this one
    row. Nothing else in the file moves it."""
    facts = {
        "version": manifest.version, "baseUrl": manifest.base_url, "host": art.host,
        "component": art.component, "filename": art.filename,
        "sizeBytes": art.size_bytes, "sha256": art.sha256,
    }
    canonical = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Disk preflight
# ---------------------------------------------------------------------------


def measured_extracted_bytes(manifest: ToolchainManifest, host_key: str) -> int | None:
    """`measuredFootprint.extractedBytes.llvmToolchain.<host>`, or `None`."""
    try:
        doc = json.loads(manifest.raw_text)
        value = doc["measuredFootprint"]["extractedBytes"]["llvmToolchain"][host_key]
    except (ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


@dataclass(frozen=True)
class LlvmDiskNeed:
    needed_bytes: int
    extracted_bytes: int
    #: False when [`LLVM_FALLBACK_EXTRACTED_BYTES`] stood in for a missing figure.
    measured: bool


def llvm_disk_need(manifest: ToolchainManifest, art: ToolchainArtifact) -> LlvmDiskNeed:
    """Extracted footprint plus [`DISK_MARGIN_RATIO`], plus the archive itself,
    which sits in the store's scratch dir while it is extracted."""
    measured = measured_extracted_bytes(manifest, art.host)
    extracted = measured if measured is not None else LLVM_FALLBACK_EXTRACTED_BYTES
    needed = int(extracted * (1 + DISK_MARGIN_RATIO)) + art.size_bytes
    return LlvmDiskNeed(needed, extracted, measured is not None)


def _gib(num_bytes: int) -> str:
    return f"{num_bytes / (1 << 30):.2f} GiB"


def footprint_source(need: LlvmDiskNeed, host_key: str) -> str:
    if need.measured:
        return f"alp-sdk's measured {_gib(need.extracted_bytes)} extracted footprint"
    return (
        f"tan's conservative {_gib(need.extracted_bytes)} estimate, because "
        f"metadata/toolchains.json has no measuredFootprint.extractedBytes."
        f"llvmToolchain.{host_key}"
    )


def llvm_disk_refusal(free_bytes: int, need: LlvmDiskNeed, host_key: str) -> str | None:
    if free_bytes >= need.needed_bytes:
        return None
    return (
        f"only {_gib(free_bytes)} free, but the LLVM toolchain needs about "
        f"{_gib(need.needed_bytes)} ({footprint_source(need, host_key)}, plus a "
        f"{int(DISK_MARGIN_RATIO * 100)}% margin and the archive) -- free up space "
        "and re-run `tan bootstrap --toolchain llvm`."
    )


def consent_lines(manifest: ToolchainManifest, art: ToolchainArtifact, need: LlvmDiskNeed) -> list[str]:
    """ADR 0021 SS3's consent facts -- artifact, source, size, licence -- shown
    before the download. Licence is not invented: alp-sdk records it as null
    (a multi-project composite), so this says where to read it."""
    return [
        f"LLVM toolchain: {art.filename} (Zephyr SDK {manifest.version}, {art.host})",
        f"  source:   {manifest.base_url.rstrip('/')}/{art.filename} (upstream, not rehosted)",
        f"  download: {art.size_bytes} bytes ({_gib(art.size_bytes)}), sha256 {art.sha256}",
        f"  disk:     about {_gib(need.needed_bytes)} free needed ({footprint_source(need, art.host)})",
        "  licence:  multi-project composite (LLVM, picolibc); see the sdk-ng release",
    ]


# ---------------------------------------------------------------------------
# The stamp
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LlvmStamp:
    version: str
    host: str
    filename: str
    size_bytes: int
    sha256: str
    row_digest: str
    pin_checked: bool
    clang_version: str
    lld_version: str
    runtimes_present: bool

    @property
    def probe_ok(self) -> bool:
        return bool(self.clang_version and self.lld_version and self.runtimes_present)


def new_llvm_stamp(
    manifest: ToolchainManifest, art: ToolchainArtifact, clang: str, lld: str, runtimes: bool
) -> LlvmStamp:
    return LlvmStamp(
        manifest.version, art.host, art.filename, art.size_bytes, art.sha256,
        row_digest(manifest, art), True, clang, lld, runtimes,
    )


def render_llvm_stamp(stamp: LlvmStamp) -> str:
    doc = {
        "schemaVersion": 1,
        "component": LLVM_COMPONENT,
        "version": stamp.version,
        "host": stamp.host,
        "filename": stamp.filename,
        "sizeBytes": stamp.size_bytes,
        "sha256": stamp.sha256,
        "rowDigest": stamp.row_digest,
        "pinChecked": stamp.pin_checked,
        "probe": {
            "clang": stamp.clang_version,
            "lld": stamp.lld_version,
            "clangRuntimes": stamp.runtimes_present,
        },
    }
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def parse_llvm_stamp(text: str) -> LlvmStamp | None:
    """`None` on any parse problem: unreadable is treated as "no stamp"."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict) or doc.get("component") != LLVM_COMPONENT:
        return None
    probe = doc.get("probe")
    probe = probe if isinstance(probe, dict) else {}
    strings = [doc.get(k) for k in ("version", "host", "filename", "sha256", "rowDigest")]
    size = doc.get("sizeBytes")
    if not all(isinstance(s, str) for s in strings) or not isinstance(size, int):
        return None
    clang, lld = probe.get("clang"), probe.get("lld")
    return LlvmStamp(
        *strings[:3], size, strings[3], strings[4], doc.get("pinChecked") is True,
        clang if isinstance(clang, str) else "", lld if isinstance(lld, str) else "",
        probe.get("clangRuntimes") is True,
    )


class LlvmVerdict(enum.Enum):
    MATCH = "match"
    NO_STAMP = "no-stamp"
    #: The pin lists no (or several) `llvm-toolchain` rows for this host.
    NO_ROW = "no-row"
    HOST_CHANGED = "host-changed"
    #: The stamped row (version, URL, filename, size, sha256) is not the pinned one.
    PIN_CHANGED = "pin-changed"
    #: The stamp does not record a passing probe or pin check.
    UNVERIFIED = "unverified"


def llvm_stamp_verdict(stamp: LlvmStamp | None, manifest: ToolchainManifest, host_key: str) -> LlvmVerdict:
    art = llvm_artifact(manifest, host_key)
    if art is None:
        return LlvmVerdict.NO_ROW
    if stamp is None:
        return LlvmVerdict.NO_STAMP
    if stamp.host != host_key:
        return LlvmVerdict.HOST_CHANGED
    if stamp.row_digest != row_digest(manifest, art):
        return LlvmVerdict.PIN_CHANGED
    if not (stamp.pin_checked and stamp.probe_ok):
        return LlvmVerdict.UNVERIFIED
    return LlvmVerdict.MATCH


def llvm_mismatch_reason(verdict: LlvmVerdict, stamp: LlvmStamp | None, manifest: ToolchainManifest, host_key: str) -> str:
    if verdict is LlvmVerdict.HOST_CHANGED and stamp is not None:
        return f"its LLVM stamp was written on {stamp.host}, not this host ({host_key})"
    if verdict is LlvmVerdict.PIN_CHANGED:
        return (
            f"its LLVM stamp names a different llvm-toolchain row than Zephyr SDK "
            f"{manifest.version}'s pin in metadata/toolchains.json"
        )
    if verdict is LlvmVerdict.UNVERIFIED:
        return "its LLVM stamp does not record a passing pin check and clang/ld.lld probe"
    if verdict is LlvmVerdict.NO_ROW:
        return f"metadata/toolchains.json lists no single llvm-toolchain row for {host_key}"
    return "it has no LLVM verification stamp"


@dataclass(frozen=True)
class LlvmStoreState:
    """The one LLVM-install verdict for tan's store, shared by `tan build`,
    `tan doctor` and `tan bootstrap --toolchain llvm`."""

    installed: bool
    #: A stamp or an `llvm/` tree is there at all (`False` = never installed).
    present: bool
    stamp: LlvmStamp | None
    #: Why it is not installed; `None` when `installed`.
    reason: str | None


def store_llvm_state(store_dir, manifest: ToolchainManifest, host_key: str, *, is_windows: bool) -> LlvmStoreState:
    """Read-only: the LLVM stamp in `store_dir` must match the pin AND the
    tree must still hold clang, ld.lld and lib/clang-runtimes."""
    try:
        text = store_dir.joinpath(LLVM_STAMP_FILENAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    stamp = parse_llvm_stamp(text) if text is not None else None
    try:
        tree_exists = store_dir.joinpath(LLVM_DIR).exists()
    except OSError:
        tree_exists = False
    if stamp is None and not tree_exists:
        return LlvmStoreState(False, False, None, "LLVM is not installed (it is opt-in)")
    verdict = llvm_stamp_verdict(stamp, manifest, host_key)
    if verdict is not LlvmVerdict.MATCH:
        return LlvmStoreState(False, True, stamp, llvm_mismatch_reason(verdict, stamp, manifest, host_key))
    if not llvm_tree_complete(store_dir, is_windows=is_windows):
        return LlvmStoreState(False, True, stamp, "its clang, ld.lld or lib/clang-runtimes is gone")
    return LlvmStoreState(True, True, stamp, None)
