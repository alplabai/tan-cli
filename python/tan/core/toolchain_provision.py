# SPDX-License-Identifier: Apache-2.0
"""Pure decision logic for ADR 0021 Lane 1 P1: `tan bootstrap` acquiring the
`arm-zephyr-eabi` cross toolchain by downloading and hashing the pinned SDK
minimal bundle and toolchain archive itself (tan-cli#1556,
`tan.commands.bootstrap_toolchain_fetch`), into the artifact-keyed store `~/.alp/toolchains/<artifact>-<version>/` (or
`$ALP_TOOLCHAIN_ROOT`, ADR 0021's own escape hatch).

**No IO here.** Every function below is a pure transform over already-read
bytes (a manifest's text, a stamp's text, a `shutil.disk_usage` reading, a
platform pair) -- the SAME split `tan.core.bootstrap` already draws for the
venv/west phases. `tan.commands.bootstrap_cmd.toolchain_phase` is the IO
layer: it reads `<sdkRoot>/metadata/toolchains.json`, probes the filesystem
and runs the download, then hands the results through the functions
here to decide what happened and what to do next.

**Why a manifest DIGEST, not just a version compare.** ADR 0021's own words:
"a stamped 1.0.1 store against a moved pin is a Fail with a fix, not 'a
toolchain exists'". A version bump already changes [`store_dir_name`]'s own
directory, so two DIFFERENT versions can never collide on disk -- the digest
exists for the narrower case a version number alone cannot catch: an
artifact's `sha256`/`baseUrl` rotating under an UNCHANGED version string (a
corrected pin, a re-signed release). [`ToolchainManifest.digest`] hashes
only the facts tan installs from -- the version, `baseUrl`, and this host's
`minimal-sdk` + `arm-zephyr-eabi-toolchain` rows -- so a `_comment` edit or a
row for a component this stamp does not cover (`llvm-toolchain`, stamped
separately by `tan.core.toolchain_llvm`) leaves every
install valid (tan-cli#1634). Until #1634 it hashed the whole file; a stamp
from then is still honoured while its version and this host's per-artifact
sha256 match (`tan.core.toolchain_legacy_pins`).

**Directory-exists is never the success predicate anywhere in this module.**
[`stamp_verdict`] is the ONLY verdict function ([`stamp_matches_pin`] and
[`stamp_mismatch_reason`] are views of it), and it takes a *parsed* stamp, a
*parsed* manifest and the running host's key -- never a boolean "does the
path exist".
"""
from __future__ import annotations

import enum
import hashlib
import json
from dataclasses import dataclass

from tan.core.toolchain_legacy_pins import LEGACY_WHOLE_FILE_PINS, LegacyPin

#: The one cross-toolchain ADR 0021 Lane 1 acquires. The SDK's own
#: `toolchains.json` / `--gnu-toolchains` vocabulary spells it exactly this way.
TOOLCHAIN_COMPONENT = "arm-zephyr-eabi"

#: The stamp file's name, inside the store directory it describes. Written
#: LAST (`tan.commands.bootstrap_cmd.toolchain_phase`), only once the compiler
#: probe below has actually run and the installed `sdk_version` file has been
#: read back and compared -- never on the download merely finishing.
STAMP_FILENAME = ".alp-toolchain-stamp.json"

#: The `toolchains.json` components `tan bootstrap` installs -- the only rows
#: [`ToolchainManifest.digest`] hashes. `llvm-toolchain` never joins it: the
#: opt-in LLVM install has its own stamp (`tan.core.toolchain_llvm`), so this
#: digest -- and every stamp an older tan wrote -- does not move.
INSTALLED_COMPONENTS = ("minimal-sdk", f"{TOOLCHAIN_COMPONENT}-toolchain")

#: Sibling-directory naming for an in-progress/interrupted acquisition.
#: Nothing else under a toolchain root ever produces this suffix, so a
#: directory matching [`wreckage_glob_pattern`] found at the START of a new
#: `tan bootstrap` run is unambiguously wreckage tan itself left behind on a
#: prior interrupted attempt -- reclaimable the same way `ensure_venv`
#: reclaims a corpse venv `_probe_venv_pip` proved absent, never merely
#: unstamped. Never applied to `$ALP_TOOLCHAIN_ROOT` (see [`ToolchainRoot`]):
#: an adopted root may contain directories tan never created, and this
#: pattern existing is not evidence tan created THIS ONE on THIS root.
TMP_SUFFIX_PREFIX = ".tmp-"

#: Safety margin above the manifest's own MEASURED extracted footprint
#: (`measuredFootprint.extractedBytes.wholeSdk`) -- covers filesystem block
#: overhead and the transient extra copy tan's own download needs
#: mid-extraction (the downloaded archive and the extracted tree briefly
#: coexist inside a `tempfile.TemporaryDirectory` before the archive is
#: discarded). Not a guess: 15% of ~1.89 GiB is comfortably inside "a rounding
#: error", while still catching a host that is only a few hundred MiB short.
DISK_MARGIN_RATIO = 0.15

#: `<store>/sdk_version` -- the file the minimal bundle carries at the SDK's
#: own top level (verified against a real extracted 1.0.1 tree: exact byte
#: content `"1.0.1\n"`), read back and string-compared against the pin AFTER
#: install, never assumed from the version tan asked for. A bundle that
#: carried a different version than the pin names is caught here rather than
#: trusted.
SDK_VERSION_FILE_RELPATH = "sdk_version"


def gcc_binary_relpath(*, is_windows: bool) -> tuple[str, ...]:
    """`<store>` -> the `arm-zephyr-eabi-gcc` binary's path components.
    Verified against a real extracted `zephyr-sdk-1.0.1` tree:
    `gnu/arm-zephyr-eabi/bin/arm-zephyr-eabi-gcc` (SDK 1.0.0+ places GNU
    toolchains under `gnu/`, per `west`'s own `scripts/west_commands/sdk.py`
    comment beside its `gnu_toolchains` walk)."""
    name = "arm-zephyr-eabi-gcc.exe" if is_windows else "arm-zephyr-eabi-gcc"
    return ("gnu", TOOLCHAIN_COMPONENT, "bin", name)


def store_compiler_present(store_dir, *, is_windows: bool) -> bool:
    """Whether the stamped store still holds its `arm-zephyr-eabi-gcc` file.
    A stamp is written only after a compiler probe, but nothing stops the
    compiler subtree being deleted afterwards (disk cleanup, a partial `rm`);
    a stamp alone must not keep saying "verified" over that."""
    try:
        return store_dir.joinpath(*gcc_binary_relpath(is_windows=is_windows)).is_file()
    except OSError:
        return False


#: What no stamp establishes: the bytes on disk are never re-hashed after install.
#: What each stamp generation DID check is [`stamp_provenance`]'s job. See
#: docs/toolchain-archive-verification.md.
ARCHIVE_SHA256_NOTE = "files on disk are not re-hashed after install"


# ---------------------------------------------------------------------------
# Host identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UnsupportedHost:
    """This host cannot get the pinned toolchain -- named honestly rather than
    guessed at or silently downgraded to a build that will not run.
    `host_key` is the best key this function could compute (even an invented
    one, for the detail message); `reason` is customer-facing prose."""

    host_key: str
    reason: str


def toolchain_host_key(sys_platform: str, machine: str) -> str | UnsupportedHost:
    """Map `(sys.platform, platform.machine())` onto the
    `metadata/toolchains.json` / `west sdk install` host vocabulary
    (`linux-x86_64`, `linux-aarch64`, `windows-x86_64`, `macos-aarch64`,
    `macos-x86_64`).

    `windows-arm64` is refused BY NAME with the WSL2 redirect ADR 0021 itself
    specifies ("no official Zephyr SDK host build ... must be routed to
    WSL2-aarch64"), rather than silently resolving to `windows-x86_64`
    (nothing on that host can execute those binaries) or falling through to
    the generic "no artifact for this host" message a manifest-driven check
    would otherwise give it, which does not name the WSL2 remedy.
    """
    m = machine.strip().lower()
    if sys_platform.startswith("linux"):
        if m in ("x86_64", "amd64"):
            return "linux-x86_64"
        if m in ("aarch64", "arm64"):
            return "linux-aarch64"
        return UnsupportedHost(f"linux-{m or 'unknown'}", f"no Zephyr SDK host build for linux-{m}")
    if sys_platform == "darwin":
        if m in ("arm64", "aarch64"):
            return "macos-aarch64"
        if m in ("x86_64", "amd64"):
            return "macos-x86_64"
        return UnsupportedHost(f"macos-{m or 'unknown'}", f"no Zephyr SDK host build for macos-{m}")
    if sys_platform in ("win32", "cygwin"):
        if m in ("amd64", "x86_64"):
            return "windows-x86_64"
        if m in ("arm64", "aarch64"):
            return UnsupportedHost(
                "windows-arm64",
                "the pinned Zephyr SDK publishes no windows-arm64 host build (ADR 0021) -- "
                # tan-cli#990 review MINOR: NOT "linux-x86_64 or linux-aarch64" --
                # measured against both the vendored fixture and a live alp-sdk
                # checkout, the pinned manifest publishes linux-x86_64 only (no
                # linux-aarch64 row at all), so a WSL2-aarch64 reader following
                # the old wording landed on this SAME host's own unsupported-host
                # skip, one level down. Name the ONE host this pin can actually
                # serve; widen this sentence again only once the manifest does.
                "run `tan bootstrap` from a WSL2 distro (linux-x86_64) instead; see "
                "docs/cross-platform-setup.md.",
            )
        return UnsupportedHost(f"windows-{m or 'unknown'}", f"no Zephyr SDK host build for windows-{m}")
    return UnsupportedHost(sys_platform or "unknown", f"unrecognised host platform {sys_platform!r}")


# ---------------------------------------------------------------------------
# The manifest -- `<sdkRoot>/metadata/toolchains.json`, read fresh every run
# ---------------------------------------------------------------------------


class ToolchainManifestError(Exception):
    """`<sdkRoot>/metadata/toolchains.json` does not have the shape this
    reader needs. Caught at the one call site (`toolchain_phase`) and reported
    as a non-fatal, `WORKSPACE_BLOCKING`-eligible warning naming the file --
    mirrors `BootstrapManifestError`'s own role for `bootstrap.json`."""


@dataclass(frozen=True)
class ToolchainArtifact:
    host: str
    component: str
    filename: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ToolchainManifest:
    version: str
    base_url: str
    artifacts: tuple[ToolchainArtifact, ...]
    #: `measuredFootprint.extractedBytes.wholeSdk`, when present. `None` on an
    #: older manifest shape that predates it -- [`required_bytes`] treats that
    #: as "cannot preflight", not as "zero bytes needed".
    extracted_bytes_whole_sdk: int | None
    #: The exact text read from disk -- what [`whole_file_digest`] hashes.
    raw_text: str

    def digest(self, host_key: str) -> str:
        """The identity of what `tan bootstrap` installs on `host_key`: sha256
        of a canonical JSON of the version, `baseUrl` and that host's
        [`INSTALLED_COMPONENTS`] rows (filename, sizeBytes, sha256). Nothing
        else in the file -- comments, footprint notes, other hosts' rows, rows
        for components tan does not install -- moves it (tan-cli#1634)."""
        rows = sorted(
            (a.component, a.filename, a.size_bytes, a.sha256)
            for a in self.artifacts
            if a.host == host_key and a.component in INSTALLED_COMPONENTS
        )
        facts = {
            "version": self.version,
            "baseUrl": self.base_url,
            "host": host_key,
            "artifacts": [
                {"component": c, "filename": f, "sizeBytes": s, "sha256": h} for c, f, s, h in rows
            ],
        }
        canonical = json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def whole_file_digest(self) -> str:
        """sha256 of the whole file -- the pre-tan-cli#1634 stamp digest. Still
        written to `manifestDigest` so an older tan sharing the store keeps
        reading a new stamp as valid while the file is unchanged."""
        return hashlib.sha256(self.raw_text.encode("utf-8")).hexdigest()

    def artifacts_for_host(self, host_key: str) -> tuple[ToolchainArtifact, ...]:
        return tuple(a for a in self.artifacts if a.host == host_key)


def parse_toolchain_manifest(text: str) -> ToolchainManifest:
    """`<sdkRoot>/metadata/toolchains.json`'s text -> a [`ToolchainManifest`],
    or [`ToolchainManifestError`] naming exactly which required field is
    missing or malformed -- never a bare `KeyError`/`TypeError` escaping to
    the caller, matching `parse_bootstrap_manifest`'s own contract.
    """
    try:
        doc = json.loads(text)
    except ValueError as err:
        raise ToolchainManifestError(f"not valid JSON: {err}") from err
    if not isinstance(doc, dict):
        raise ToolchainManifestError("top level is not a JSON object")
    zephyr_sdk = doc.get("zephyrSdk")
    if not isinstance(zephyr_sdk, dict):
        raise ToolchainManifestError("missing object `zephyrSdk`")
    version = zephyr_sdk.get("version")
    base_url = zephyr_sdk.get("baseUrl")
    if not isinstance(version, str) or not version:
        raise ToolchainManifestError("missing non-empty string `zephyrSdk.version`")
    if not isinstance(base_url, str) or not base_url:
        raise ToolchainManifestError("missing non-empty string `zephyrSdk.baseUrl`")
    raw_artifacts = zephyr_sdk.get("artifacts")
    if not isinstance(raw_artifacts, list):
        raise ToolchainManifestError("missing array `zephyrSdk.artifacts`")
    artifacts = tuple(_parse_artifact(i, item) for i, item in enumerate(raw_artifacts))
    extracted = _extracted_whole_sdk(doc)
    return ToolchainManifest(version, base_url, artifacts, extracted, text)


def _parse_artifact(index: int, item: object) -> ToolchainArtifact:
    if not isinstance(item, dict):
        raise ToolchainManifestError(f"artifacts[{index}] is not an object")
    try:
        return ToolchainArtifact(
            host=str(item["host"]),
            component=str(item["component"]),
            filename=str(item["filename"]),
            size_bytes=int(item["sizeBytes"]),
            sha256=str(item["sha256"]),
        )
    except (KeyError, TypeError, ValueError) as err:
        raise ToolchainManifestError(f"artifacts[{index}] malformed: {err}") from err


def _extracted_whole_sdk(doc: dict) -> int | None:
    footprint = doc.get("measuredFootprint")
    if not isinstance(footprint, dict):
        return None
    extracted = footprint.get("extractedBytes")
    if not isinstance(extracted, dict):
        return None
    whole = extracted.get("wholeSdk")
    return whole if isinstance(whole, int) and not isinstance(whole, bool) else None


def artifacts_missing_for_host(manifest: ToolchainManifest, host_key: str) -> bool:
    """True when the pinned manifest publishes NO artifact row for
    `host_key` -- the general, manifest-driven form of the ADR's named Intel
    Mac case (`macos-x86_64` simply has no row at the pinned version): a
    coded, honest skip that needs no per-platform special-casing, and that
    stays correct if alp-sdk adds/drops a host row later.
    """
    return len(manifest.artifacts_for_host(host_key)) == 0


# ---------------------------------------------------------------------------
# The artifact-keyed store
# ---------------------------------------------------------------------------


def store_dir_name(version: str) -> str:
    """`~/.alp/toolchains/<artifact>-<version>/`'s leaf name -- ADR 0021's own
    worked example (`zephyr-sdk-0.17.0-arm-zephyr-eabi`). Keyed by ARTIFACT
    (Zephyr SDK version + component), never by an alp-sdk checkout or SKU, so
    two projects pinning the same Zephyr SDK version share one on-disk copy
    ("Key the toolchain store by SDK version" -- rejected in the ADR's own
    Alternatives for duplicating ~1-17 GB per release)."""
    return f"zephyr-sdk-{version}-{TOOLCHAIN_COMPONENT}"


def wreckage_glob_pattern(leaf_name: str) -> str:
    """The glob a caller runs INSIDE the toolchain root to find a prior
    interrupted attempt at `leaf_name` worth reclaiming before starting a new
    one. See [`TMP_SUFFIX_PREFIX`]."""
    return f"{leaf_name}{TMP_SUFFIX_PREFIX}*"


@dataclass(frozen=True)
class ToolchainRoot:
    #: Where `~/.alp/toolchains` (or the override) actually is.
    path_str: str
    #: True when `$ALP_TOOLCHAIN_ROOT` was set -- an ADOPTED root tan did not
    #: necessarily create. Mirrors the venv-recreate rule's own exception:
    #: wreckage reclamation ([`TMP_SUFFIX_PREFIX`]) still applies (that naming
    #: pattern is tan's own and nothing else produces it), but a bare,
    #: UNSTAMPED store directory under an adopted root is never assumed to be
    #: tan's to delete and start over -- only a genuinely wreckage-suffixed
    #: sibling is.
    adopted: bool


def resolve_toolchain_root(env_override: str | None, home_alp_dir_str: str) -> ToolchainRoot:
    """`$ALP_TOOLCHAIN_ROOT` when set and non-blank (ADR 0021's escape hatch
    "for bench machines and CI"), else `<home_alp_dir>/toolchains`."""
    if env_override and env_override.strip():
        return ToolchainRoot(env_override.strip(), True)
    return ToolchainRoot(f"{home_alp_dir_str.rstrip('/').rstrip(chr(92))}/toolchains", False)


# ---------------------------------------------------------------------------
# The stamp -- written LAST, only after a real compiler probe succeeds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolchainStamp:
    version: str
    manifest_digest: str
    #: The triple `arm-zephyr-eabi-gcc -dumpmachine` (or the fixed
    #: `TOOLCHAIN_COMPONENT` string, when the probe output was not parsed)
    #: reported -- carried through to the doctor detail line so a customer
    #: reading `tan doctor`'s output sees which compiler was actually proven
    #: to run, not just a version number.
    target_triple: str
    #: True only when this tan hashed the toolchain archive against the alp-sdk pin
    #: (tan-cli#1496). Absent in older stamps -> False.
    pin_checked: bool = False
    #: True only when this tan ALSO hashed the SDK minimal bundle against the pin
    #: (tan-cli#1556). Before that, `west sdk install` checked the bundle against
    #: the release `sha256.sum` and tan never saw its bytes, so a `pinChecked`
    #: stamp without this must not be described as fully pin-checked.
    bundle_pin_checked: bool = False
    #: The host whose rows were installed and [`ToolchainManifest.digest`]
    #: (`pin_digest`) was taken for. Both `None` on a stamp written before
    #: tan-cli#1634, whose `manifest_digest` is the only pin record.
    host: str | None = None
    pin_digest: str | None = None


def new_stamp(
    manifest: ToolchainManifest, host_key: str, target_triple: str, *,
    pin_checked: bool = True, bundle_pin_checked: bool = True,
) -> ToolchainStamp:
    """The stamp `tan bootstrap` writes after installing `manifest`'s rows for
    `host_key`: the narrow pin digest, plus the whole-file digest an older
    tan sharing this store still reads."""
    return ToolchainStamp(
        manifest.version, manifest.whole_file_digest(), target_triple,
        pin_checked, bundle_pin_checked, host_key, manifest.digest(host_key),
    )


def upgraded_stamp(stamp: ToolchainStamp, manifest: ToolchainManifest, host_key: str) -> ToolchainStamp:
    """A matching pre-tan-cli#1634 `stamp` rewritten as schema 2 for
    `host_key`, keeping what the original install checked (triple, pin flags).
    Only for a stamp [`stamp_verdict`] has just called a MATCH."""
    return new_stamp(
        manifest, host_key, stamp.target_triple,
        pin_checked=stamp.pin_checked, bundle_pin_checked=stamp.bundle_pin_checked,
    )


def render_stamp(stamp: ToolchainStamp) -> str:
    """The stamp file's exact bytes. `schemaVersion` 2 adds `host` and
    `pinDigest` (tan-cli#1634); every schema-1 key keeps its meaning, so an
    older tan reads a schema-2 stamp as before."""
    doc: dict[str, object] = {
        "schemaVersion": 1,
        "version": stamp.version,
        "manifestDigest": stamp.manifest_digest,
        "targetTriple": stamp.target_triple,
        "pinChecked": stamp.pin_checked,
        "bundlePinChecked": stamp.bundle_pin_checked,
    }
    if stamp.host is not None and stamp.pin_digest is not None:
        doc.update(schemaVersion=2, host=stamp.host, pinDigest=stamp.pin_digest)
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def parse_stamp(text: str) -> ToolchainStamp | None:
    """`None` on ANY parse problem (missing file, invalid JSON, wrong shape)
    -- an unreadable stamp is treated exactly like "no stamp", never a crash
    and never a stale-but-trusted value."""
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    version = doc.get("version")
    digest = doc.get("manifestDigest")
    triple = doc.get("targetTriple")
    if not (isinstance(version, str) and isinstance(digest, str) and isinstance(triple, str)):
        return None
    host = doc.get("host")
    pin_digest = doc.get("pinDigest")
    if not (isinstance(host, str) and isinstance(pin_digest, str)):
        host = pin_digest = None
    return ToolchainStamp(
        version,
        digest,
        triple,
        doc.get("pinChecked") is True,
        doc.get("bundlePinChecked") is True,
        host,
        pin_digest,
    )


def stamp_provenance(stamp: ToolchainStamp | None) -> str:
    """What the install behind `stamp` was checked against, worded per stamp
    generation so an older install is never described as more verified than it
    was (tan-cli#1556 review)."""
    if stamp is not None and stamp.bundle_pin_checked:
        return "both the SDK minimal bundle and the toolchain archive were hashed against the alp-sdk pin at install"
    if stamp is not None and stamp.pin_checked:
        return (
            "the toolchain archive was hashed against the alp-sdk pin at install; the "
            "SDK minimal bundle was checked by `west sdk install` against the release "
            "sha256.sum, which tan compared with the pin before and after west ran "
            "(tan never saw the bundle's bytes)"
        )
    return "installed before tan compared archives with the alp-sdk pin, so its archives were never checked against it"


class StampVerdict(enum.Enum):
    MATCH = "match"
    NO_STAMP = "no-stamp"
    #: The stamp names a different Zephyr SDK version than the pin.
    VERSION_CHANGED = "version-changed"
    #: Same version, but the pinned rows tan installs on this host differ from
    #: what the stamp recorded.
    PIN_CHANGED = "pin-changed"
    #: Same version, a pre-#1634 stamp, and a changed file tan has no record
    #: of, so it cannot show the installed archives are the pinned ones.
    LEGACY_UNVERIFIABLE = "legacy-unverifiable"
    #: The pin does not list exactly one row per [`INSTALLED_COMPONENTS`]
    #: entry for this host, so there is nothing a stamp could match.
    PIN_INCOMPLETE = "pin-incomplete"
    #: A schema-2 stamp written for a different host than this one.
    HOST_CHANGED = "host-changed"


def running_host_key(sys_platform: str, machine: str) -> str:
    """[`toolchain_host_key`]'s key, also for an unsupported host (whose key
    the pin publishes no rows for, so its verdict is `PIN_INCOMPLETE`)."""
    key = toolchain_host_key(sys_platform, machine)
    return key.host_key if isinstance(key, UnsupportedHost) else key


def _host_rows_complete(manifest: ToolchainManifest, host_key: str) -> bool:
    rows = manifest.artifacts_for_host(host_key)
    return all(sum(a.component == c for a in rows) == 1 for c in INSTALLED_COMPONENTS)


def stamp_verdict(
    stamp: ToolchainStamp | None, manifest: ToolchainManifest, host_key: str
) -> StampVerdict:
    """The ONE verdict function. `host_key` is the RUNNING host's key
    ([`running_host_key`]). A schema-2 stamp matches when it names that host
    and its `pin_digest` equals [`ToolchainManifest.digest`] for it. A
    pre-tan-cli#1634 stamp matches when its whole-file digest is the current
    file's, or names a known file (`LEGACY_WHOLE_FILE_PINS`) whose version and
    this host's per-artifact sha256 rows the current pin still carries. Either
    way the pin must list exactly one row per installed component for the
    host. Never asked "does the directory exist"; callers that only have a
    path must read+parse the stamp file first.

    This is ADR 0021's "a stamped 1.0.1 store against a moved pin is a Fail
    with a fix, not 'a toolchain exists'" made literal: `doctor`'s `toolchain`
    check, `bootstrap`'s skip-if-already-installed step and `build`'s store
    lookup all call this, so they cannot drift on what "still valid" means.
    """
    if stamp is None:
        return StampVerdict.NO_STAMP
    if stamp.version != manifest.version:
        return StampVerdict.VERSION_CHANGED
    if not _host_rows_complete(manifest, host_key):
        return StampVerdict.PIN_INCOMPLETE
    if stamp.host is not None and stamp.pin_digest is not None:
        if stamp.host != host_key:
            return StampVerdict.HOST_CHANGED
        matched = stamp.pin_digest == manifest.digest(host_key)
        return StampVerdict.MATCH if matched else StampVerdict.PIN_CHANGED
    if stamp.manifest_digest == manifest.whole_file_digest():
        return StampVerdict.MATCH
    legacy = LEGACY_WHOLE_FILE_PINS.get(stamp.manifest_digest)
    if legacy is None:
        return StampVerdict.LEGACY_UNVERIFIABLE
    return StampVerdict.MATCH if _legacy_rows_hold(legacy, manifest, host_key) else StampVerdict.PIN_CHANGED


def _legacy_rows_hold(legacy: LegacyPin, manifest: ToolchainManifest, host_key: str) -> bool:
    # `stamp_verdict` already proved one row per component, so `current` is
    # never missing one; a host absent from the table compares None != sha.
    current = {a.component: a.sha256 for a in manifest.artifacts_for_host(host_key)}
    return all(legacy.sha256_by_row.get((host_key, c)) == current[c] for c in INSTALLED_COMPONENTS)


def stamp_matches_pin(
    stamp: ToolchainStamp | None, manifest: ToolchainManifest, host_key: str
) -> bool:
    """[`stamp_verdict`] is [`StampVerdict.MATCH`]."""
    return stamp_verdict(stamp, manifest, host_key) is StampVerdict.MATCH


def stamp_mismatch_reason(stamp: ToolchainStamp, manifest: ToolchainManifest, host_key: str) -> str:
    """Why `stamp` does not match `manifest`'s pin, for `tan doctor`, worded
    per [`StampVerdict`] -- "different version" apart from "same version, pin
    text changed", since only the first means the pinned toolchain moved."""
    verdict = stamp_verdict(stamp, manifest, host_key)
    same = (
        f"carries a verification stamp for Zephyr SDK {manifest.version}, the version "
        f"this checkout still pins, but"
    )
    if verdict is StampVerdict.VERSION_CHANGED:
        return (
            f"carries a verification stamp for Zephyr SDK {stamp.version}, but this "
            f"checkout now pins {manifest.version}"
        )
    if verdict is StampVerdict.LEGACY_UNVERIFIABLE:
        return (
            f"{same} metadata/toolchains.json changed since install and the stamp "
            f"predates per-artifact pin records, so tan cannot show the installed "
            f"archives are the ones pinned now"
        )
    if verdict is StampVerdict.PIN_INCOMPLETE:
        return (
            f"carries a verification stamp, but metadata/toolchains.json does not list "
            f"exactly one {' and one '.join(INSTALLED_COMPONENTS)} row for {host_key}"
        )
    if verdict is StampVerdict.HOST_CHANGED:
        return f"carries a verification stamp written on {stamp.host}, not this host ({host_key})"
    return (
        f"{same} the pinned archives in metadata/toolchains.json "
        f"(filename, size, sha256 or baseUrl) changed since install"
    )


# ---------------------------------------------------------------------------
# Disk preflight
# ---------------------------------------------------------------------------


def required_bytes(manifest: ToolchainManifest) -> int | None:
    """Bytes tan should refuse to proceed without -- the manifest's own
    measured extracted footprint plus [`DISK_MARGIN_RATIO`]. `None` when the
    manifest predates `measuredFootprint` (an older alp-sdk pin): there is
    nothing to preflight against, so the caller skips the check rather than
    inventing a number -- an unmeasured guess would be exactly the ~17 GB
    `pr-twister.yml` estimate ADR 0021 itself found wrong in both directions.
    """
    if manifest.extracted_bytes_whole_sdk is None:
        return None
    return int(manifest.extracted_bytes_whole_sdk * (1 + DISK_MARGIN_RATIO))


def _gib(num_bytes: int) -> str:
    return f"{num_bytes / (1 << 30):.2f} GiB"


def disk_preflight_refusal(free_bytes: int, needed_bytes: int) -> str | None:
    """`None` when there is enough room; otherwise a message naming BOTH
    numbers -- "Refuse with a number" (ADR 0021's own phrase), never a bare
    "not enough disk space"."""
    if free_bytes >= needed_bytes:
        return None
    return (
        f"only {_gib(free_bytes)} free, but the Zephyr SDK + {TOOLCHAIN_COMPONENT} "
        f"toolchain need about {_gib(needed_bytes)} on disk (the pinned manifest's "
        f"own measured footprint plus a {int(DISK_MARGIN_RATIO * 100)}% margin) -- "
        "free up space and re-run `tan bootstrap`, or pass `--no-toolchain` to skip "
        "cross-toolchain acquisition for now (native_sim and workspace setup are "
        "unaffected)."
    )


#: Below this, a toolchain acquisition failure gets a disk-exhaustion note even
#: though the PREFLIGHT passed -- the preflight checks free space once,
#: before anything downloads; the download+extract itself is what actually
#: consumes it, and a host that barely cleared the preflight bar can still
#: run out mid-extraction (the archive and the extracted tree briefly
#: coexist, exactly the margin [`DISK_MARGIN_RATIO`] exists for, but a margin
#: is a cushion, not a guarantee on an already-tight host).
LOW_DISK_AFTER_FAILURE_FLOOR_BYTES = 512 * (1 << 20)


def low_disk_note(free_bytes: int) -> str | None:
    """`None` when `free_bytes` is comfortably above
    [`LOW_DISK_AFTER_FAILURE_FLOOR_BYTES`]; otherwise a note worth appending
    to a toolchain acquisition failure message -- disk exhaustion DURING
    extraction reads identically to a dozen other causes, and is worth
    naming as a candidate: the free-space reading here is taken AFTER the
    download's own `tempfile.TemporaryDirectory` cleanup already ran, so it
    can still miss a failure that was genuinely disk-caused DURING
    extraction and only looks fine again once the failed attempt's own
    partial state was deleted.
    """
    if free_bytes >= LOW_DISK_AFTER_FAILURE_FLOOR_BYTES:
        return None
    return (
        f"only {_gib(free_bytes)} free on this volume right now -- if the failure "
        "above does not obviously name a cause, low disk space during extraction "
        "is a likely one even though the preflight passed (the preflight checks "
        "space ONCE, before anything is written; a host that barely cleared it can "
        "still run out mid-extraction)."
    )


# ---------------------------------------------------------------------------
# Authenticating the SDK download (tan-cli#1143)
# ---------------------------------------------------------------------------


#: The prefix of the private directory the staged netrc lives in, created
#: under the TOOLCHAIN ROOT rather than under `$TMPDIR` -- see
#: [`netrc_scratch_glob_pattern`] for why that placement is what makes the
#: crash-residue sweep safe. Leading dot, so it can never collide with a
#: [`store_dir_name`] result or with a [`TMP_SUFFIX_PREFIX`] sibling.
NETRC_SCRATCH_PREFIX = ".alp-netrc-"


def netrc_scratch_glob_pattern() -> str:
    """The glob that reclaims a PRIOR run's staged credential -- the
    crash-residue half of the cleanup, since a `finally` does not run on
    SIGKILL, an OOM kill or power loss, and a secret accumulating one copy
    per crash with nothing sweeping it is the wrong steady state.

    The reason this pattern is rooted at the toolchain root and not at
    `$TMPDIR` is that the sweep's only proof of provenance is the NAME, and a
    name is only proof inside a namespace tan owns. `$TMPDIR` is shared by
    every process on the box, so a `.alp-netrc-*` found there is not
    necessarily one tan wrote; the toolchain root (or the directory
    `$ALP_TOOLCHAIN_ROOT` deliberately named) is the same ownership argument
    [`wreckage_glob_pattern`] already relies on, so this sweep is exactly as
    well-founded as the one running beside it.

    **Not, as an earlier revision claimed, because sweeping `/tmp` would be
    exploitable** -- corrected on measurement (tan-cli#1148 round 2): `/tmp`
    is `0o1777`, but `shutil.rmtree.avoids_symlink_attacks` is `True` here,
    so no escalation was ever demonstrated and this should not have asserted
    one. What the move measurably DID buy is a swept namespace that is
    NARROWER than `$TMPDIR`, not one that is unconditionally private, and the
    difference is the caller's `umask`. Measured under `umask 022`: root
    `0o755`, scratch `0o700`, netrc `0o600` -- no other user can create a
    `.alp-netrc-*` here. Measured under `umask 002` (this repo's own CI and
    developer default): root `0o775`, so the root is GROUP-WRITABLE and a
    member of that group can. The credential itself is unreadable either way
    (`mkdtemp` forces `0o700` and the netrc `0o600` regardless of umask); the
    part that varies is who can put a directory into the namespace the sweep
    globs.

    Two residuals follow from that and are recorded rather than claimed away:
    a group-writable root under `umask 002`, and an `$ALP_TOOLCHAIN_ROOT`
    that the operator deliberately pointed at a SHARED directory. In both,
    the sweep can be handed a `.alp-netrc-*` tan did not write. What that
    buys an attacker is bounded by what the sweep does -- `rmtree` of a
    directory, with `avoids_symlink_attacks` true -- so it is a nuisance
    (deleting their own planted directory) rather than an escalation; but
    "narrower than `$TMPDIR`, and private at `umask 022`" is the honest
    statement, not "not creatable at all".
    """
    return f"{NETRC_SCRATCH_PREFIX}*"


