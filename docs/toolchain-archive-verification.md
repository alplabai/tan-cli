# What `tan bootstrap` verifies about the cross toolchain, and what the stamp means

`tan bootstrap`'s toolchain phase installs two archives that alp-sdk pins by
sha256 in `metadata/toolchains.json`: the Zephyr SDK *minimal bundle*
(`sdk_version`, `cmake/`, `setup.sh`/`setup.cmd`) and the `arm-zephyr-eabi`
toolchain. Since tan-cli#1556 it downloads both itself:

1. It downloads the minimal bundle, hashes it against the pin while streaming,
   extracts it into a scratch directory, requires exactly one top-level
   directory, and moves that into place.
2. It downloads the toolchain archive, hashes it the same way, and extracts it
   into `gnu/arm-zephyr-eabi`, the layout the SDK's own `setup.sh -t` produces.

A hash mismatch refuses with `bootstrap.toolchain-pin-mismatch` and is never
retried. Only then does tan fetch the release's own `sha256.sum` (tan-cli#1559),
to say which kind of mismatch it is consistent with: upstream republished the
archive (the sum lists the downloaded hash), the bytes changed in transit (the
sum still lists the pin -- a TLS-intercepting proxy, a corrupted mirror), or
neither. That is evidence to confirm on the release page, never a reason to move
the pin: the sum arrives over the same channel as the bytes that failed. It
never decides anything: it lives under the same `baseUrl` as the archives, and
an unreachable sum leaves the refusal standing, undiagnosed. Its parser is
fail-closed: marker-prefixed, path-prefixed, uppercase, duplicate or otherwise
ambiguous entries are reported as ambiguous, not guessed at. A transport failure
refuses with `bootstrap.toolchain-pin-unverified` after three attempts. An asset
upstream does not serve (HTTP 404/410) refuses with
`bootstrap.toolchain-install` and is not retried. After that, the phase re-reads
`sdk_version` and runs `arm-zephyr-eabi-gcc --version` from the new tree before
moving it into the store and stamping it.

What remains unverified: nothing is re-hashed from disk after install.

## What `west sdk install` used to do, and why tan stopped using it

Before tan-cli#1556, tan ran `west sdk install --no-gnu-toolchains
--no-hosttools --install-dir <tmp>`. Read from zephyr
`scripts/west_commands/sdk.py` (v4.4.1) and the SDK's `setup.sh`/`setup.cmd`,
that did four things:

- Listed releases through the rate-limited GitHub API (`fetch_releases`).
- Looked for an already-installed SDK of the same version (`fetch_sdk_info`,
  i.e. CMake's `FindZephyr-sdk`). When it found one, it ignored
  `--install-dir` and used that copy instead (tan-cli#1552, #1556).
- Downloaded the minimal bundle and checked it against the release
  `sha256.sum`, never against alp-sdk's pin. tan never saw its bytes.
- Ran `setup -c` (with those flags, nothing else), which registered the
  temporary install directory in the CMake package registry. That registration
  was dead as soon as tan moved the directory into its store (tan-cli#1553).

tan's own download does the third step against the pin and skips the other
three.

## The stamp

The stamp records what its install was checked against, and `tan doctor` and
`tan bootstrap` describe each generation accordingly
(`toolchain_provision.stamp_provenance`):

| Stamp | Written by | Meaning |
|---|---|---|
| `bundlePinChecked: true` | tan-cli#1556 and later | both archives were hashed against the alp-sdk pin |
| `pinChecked: true` only | tan-cli#1496 to #1556 | the toolchain archive was pin-hashed; the minimal bundle was checked by west against the release sum only |
| neither | before tan-cli#1496 | the archives were never compared with the pin |

The stamp also records which pin it was checked against. That record has two
schemas (`toolchain_provision.stamp_verdict` decides both):

| `schemaVersion` | Written by | Pin record |
|---|---|---|
| 2 | tan-cli#1634 and later | `host` (e.g. `linux-x86_64`) and `pinDigest`, plus `manifestDigest` (see below) |
| 1 | before tan-cli#1634 | `manifestDigest` only: sha256 of the whole `metadata/toolchains.json` |

`pinDigest` is sha256 of a canonical JSON (sorted keys, no whitespace) of
only what `tan bootstrap` installs: `zephyrSdk.version`, `zephyrSdk.baseUrl`,
the host key, and that host's `minimal-sdk` and `arm-zephyr-eabi-toolchain`
rows (`filename`, `sizeBytes`, `sha256`). A schema-2 stamp still writes the
whole-file `manifestDigest`, so an older tan sharing the store reads it as
valid while the file is unchanged.

A schema-2 stamp matches when its `host` is the running host and its
`pinDigest` equals the current pin's for that host. A schema-1 stamp
matches when its `manifestDigest` is the current file's, or names a
`toolchains.json` revision tan knows (`tan/core/toolchain_legacy_pins.py`)
whose version and this host's two sha256 values the current pin still
carries. `tan bootstrap` rewrites a matching schema-1 stamp as schema 2.
Either way the pin must list exactly one `minimal-sdk` and one
`arm-zephyr-eabi-toolchain` row for the host.

A stamp stays valid across:

- edits to `_comment`, `measuredFootprint` or any other field outside the rows above;
- rows for a component the stamp does not cover, such as `llvm-toolchain`
  (`tan bootstrap --toolchain llvm` stamps that one separately, in
  `.alp-toolchain-stamp.llvm-toolchain.json`, over its own row only);
- changes to another host's rows.

A stamp is invalidated by:

- a different `zephyrSdk.version` (`tan doctor`: "stamp for Zephyr SDK X, but this checkout now pins Y");
- a changed `baseUrl`, or a changed `filename`, `sizeBytes` or `sha256` in this host's two rows (`tan doctor`: "the version this checkout still pins, but the pinned archives ... changed since install");
- a schema-1 stamp over a changed file that tan has no record of (`tan doctor` says the stamp predates per-artifact pin records);
- a schema-2 stamp written on another host;
- a pin that lists no row, or more than one, for an installed component on this host.
