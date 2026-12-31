<!-- SPDX-License-Identifier: Apache-2.0 -->
# tan release-asset contract

The `release` workflow (`.github/workflows/release.yml`) builds the `tan` binary
for each supported platform on a version-tag push and publishes them as GitHub
release assets. The **alp-sdk-vscode** extension downloads the matching asset on
activation, so the tag scheme and asset names are a **stable contract** — change
them only in lockstep with the extension's `releaseAssetForTarget`.

> **From v0.5.0 the assets are PyInstaller freezes of `python/`** (the Python
> port), not `cargo` builds of `crates/` — tan-cli#271. The asset NAMES keep
> the Rust target triples, because the extension hardcodes them. Four assets
> ship, not eight, and the crates.io publish is gone. **From v0.5.0 each asset
> is also an ARCHIVE (`.zip` / `.tar.gz`) of a PyInstaller `--onedir` freeze,
> not a raw binary** — tan-cli#349, see "Asset names" below for why. Everything
> below is written for that release; where it describes the retired Rust
> pipeline it says so explicitly.
>
> **v0.5.0 was the transition tag; it and v0.5.1 are both cut, and `latest`
> resolves to v0.5.1.** Every tag published BEFORE v0.5.0 — `v0.4.1` and
> `v0.5.0-rc4` included — shipped a RAW binary. rc4 carried the `--onefile`
> freeze as a raw asset, which is what the 13–19 s macOS measurement below was
> taken on; do not read "`--onedir`" or "archive" as something rc4 shipped,
> because it shipped neither. From v0.5.0 onward, every published tag ships
> the archive shape described below. Both installers support **both** shapes
> and decide per release (tan-cli#356) — see
> [Which shape a release publishes](#which-shape-a-release-publishes).

## Tag scheme

```
v<major>.<minor>.<patch>              e.g. v0.1.0     release
v<major>.<minor>.<patch>-<pre>        e.g. v0.4.0-rc1 pre-release
```

- SemVer, `v`-prefixed.
- The tag (minus the `v`) MUST equal `TAN_VERSION` in `python/tan/version.py`.
  That is the string the shipped binary PRINTS and the one alp-sdk-vscode
  compares against its `SUPPORTED_CLI_VERSION`, which is why it — and not any
  other file — is the source of truth. This holds for a pre-release too:
  `v0.4.0-rc1` requires `TAN_VERSION = "0.4.0-rc1"`.
- Two more files are reconciled against it in the same gate, and a release
  engineer has to move all three together:
  - `python/pyproject.toml`'s `version` must be the **PEP 440 rendering** of it
    (`0.5.0-dev` → `0.5.0.dev0`). The two spellings are not string-equal, which
    is exactly why the check is a script and not a `grep`.
  - (retired, tan-cli#1054) `npm-shim/package.json`'s `version` used to be a
    third source reconciled here; the shim is gone with the npm channel, and
    `test_version_check_still_reads_every_source_it_is_supposed_to` now pins
    the reader set so a source cannot be dropped as quietly as this one nearly
    was
    (npm ships SemVer, so nothing is translated here): `postinstall.js` derives
    its download tag as `` v${pkg.version} ``, so a stale shim fetches a tag
    that does not exist.
  - `CHANGELOG.md` must already carry the `## [<version>]` section the release
    body is sliced from — checked here, at PR time, because `release.yml` only
    discovers it missing after four freezes, under a tag that is already
    immutable.
- **`Cargo.toml` is not read, and since tan-cli#269 does not exist.** It
  versioned the Rust crates on their own cadence and no release asset came from
  them. It used to be the gate (`grep -m1 '^version = ' Cargo.toml`), and that
  is precisely how a correct `v0.5.0` tag failed before a single asset was
  built. Recorded so a future reader does not go looking for a fourth version
  file on the theory that one was overlooked.
- The whole reconciliation lives in `python/scripts/version_check.py`, which
  `release.yml`'s `verify-version` job runs as
  `python python/scripts/version_check.py --selftest --tag "$GITHUB_REF_NAME"`.
  `ci.yml` runs the same script with `--self` on every push, so drift is a PR
  failure rather than a re-tag.

### Pre-releases

**The hyphen is the whole signal.** `release.yml` derives both flags from it, so
they cannot disagree with each other or with the tag:

| Tag | `prerelease` | `make_latest` |
| --- | --- | --- |
| `v0.4.0` | `false` | `true` |
| `v0.4.0-rc1` | `true` | `false` |

The crates.io job is deleted for every tag (the assets never came from the
crates any more, and `crates/` itself is gone as of tan-cli#269, so publishing
under that name would ship a different program). The npm shim is retired
entirely as of tan-cli#1054 — PyPI is the sole standalone install channel now.
`publish_pypi` is a **real job** and runs only on a FINAL tag — its
own `if` is `startsWith(github.ref, 'refs/tags/') && !contains(github.ref_name,
'-')`, so a pre-release skips it entirely, the same way it skips `make_latest`.
Even on a final tag the publish itself is **opt-in and off**: the job reads
`PYPI_PUBLISH_ENABLED: ${{ vars.TAN_PYPI_PUBLISH == 'true' }}` and, unless that
repository *variable* is `true`, records `published=false` and says so in the
run summary — a loud no-op rather than a silent skip. Arming it needs the
variable — and, before the first upload can succeed, a pending publisher
configured on pypi.org (project `tan-cli`, owner `alplabai`, repository
`tan-cli`, workflow `release.yml`, environment BLANK). That is a web-UI action
no workflow can perform, which is why the job is gated OFF rather than left
permanently red.

Historical note, kept because it is why the channel moved at all: arming npm
needed a replacement `NPM_TOKEN`, because the configured one is a classic token
on a 2FA account, so `npm publish` answers `EOTP`. Trusted Publishing dissolves
that class rather than re-provisioning it.

This is load-bearing rather than cosmetic. Both [`install.sh`](../install.sh)
and [`install.ps1`](../install.ps1) resolve what `latest` means through GitHub,
and GitHub excludes a release from `latest` **only when it is marked
`prerelease`**. So an unflagged rc becomes `latest` and is handed to every
customer running the documented install command.

The two scripts ask two different endpoints -- `install.sh` follows the
`/releases/latest` redirect, `install.ps1` reads the API's `tag_name`, each
being the mechanism that is actually robust on its host (see the comment in
either script). Both honour the same `prerelease` flag, so they agree: with
v0.4.0 marked prerelease, both resolve `latest` to **v0.3.1** rather than to the
higher version number.

Neither fetches `releases/latest/download/<asset>` any more. They pin the
resolved tag first and build **both** the binary URL and the `checksums.txt`
URL from it (#176), because resolving `latest` twice is not the same as
resolving it once: a release cut between the two fetches would verify one
release's asset against another release's digests, which yields a wrong verdict
rather than an error. The digest for a given filename genuinely moves between
tags -- `tan-x86_64-pc-windows-msvc.exe` is `f159c1dc…` at `v0.4.0-rc1` and
`a80fb5da…` at `v0.4.0` -- so anything that caches or hardcodes a digest is
wrong by construction.

Note that `tan sdk list` flags **alp-sdk** draft/pre-releases (tan-cli#122) —
that is a different release stream from tan's own, and neither protects the
other.

## Asset names

**From v0.5.0 (tan-cli#349), one ARCHIVE per target triple** — up to and
including `v0.5.0-rc4` it is one raw, uncompressed binary:

```
tan-<target-triple>.tar.gz     # Unix,    v0.5.0 and later
tan-<target-triple>.zip        # Windows, v0.5.0 and later
tan-<target-triple>            # Unix,    v0.5.0-rc4 and earlier
tan-<target-triple>.exe        # Windows, v0.5.0-rc4 and earlier
```

Why an archive now: the assets are PyInstaller `--onedir` freezes, not
`--onefile`. `--onefile` re-extracts its whole ~14 MB runtime into a fresh temp
dir on EVERY invocation — measured 13–19 s for `--version` on the published
v0.5.0-rc4 macOS `--onefile` asset (unsigned re-extracted `.dylib`s get
re-verified by the OS on every load), which **exceeds alp-sdk-vscode's own 3 s
version-probe budget** (`vscodeAdapter.ts:1406`) — that asset's `--version`
TIMED OUT under the extension's own probe, not merely "slow". `--onedir`
extracts once, at install time, instead of once per invocation: measured
0.337 s mean vs 0.880 s mean for `--version` on this same host. The archive is
the one-file-per-target shape that lets `checksums.txt` / the provenance
attestation / `install.sh` / `install.ps1` keep dealing with a single thing per
target even though the payload is now a directory (`tan` + `_internal/`), not
a single file — both installers unpack it and install a thin launcher rather
than the executable itself.

Download URL is fully deterministic:

```
https://github.com/alplabai/tan-cli/releases/download/<tag>/<asset>
```

Plus two non-binary assets, carrying the same build-provenance attestation:

| Asset | Contents |
| --- | --- |
| `checksums.txt` | sha256 of every other asset. |
| `envelope-contract.json` | The JSON envelope contract — the frozen issue codes (`contract/issue-codes.json`) plus one entry per command family: a byte golden envelope (`contract/envelopes/`) for most of them, and a `dataKeys` key-set entry for each family whose `data` VALUES are host facts and therefore cannot be a golden — `doctor` (`contract/doctor-data-keys.json`, tan-cli#664) and `sdk list` (`contract/sdk-list-data-keys.json`, tan-cli#887), both folded by `release.yml`'s bundler — so a consumer's contract test diffs against a published artefact instead of a hand-copied fixture that drifts. A golden entry whose command reads the HOST rather than its own inputs also carries an **`env`** block, the case's `env.json` verbatim (tan-cli#253; `model-doctor-no-sdk`, `debug-config-preview-baremetal-mcu` and `monitor-no-port` carry one today -- the set `test_contract_envelopes.py::test_no_case_ships_an_env_json_it_does_not_need` asserts, which is what to re-read rather than this line): a `null` UNSETS the variable, a string SETS it, and `__WORKDIR__` expands to the directory the command is replayed from. Apply it before spawning `tan`, or the replay reports whichever vendor NPU compilers the replaying box happens to have installed and diffs against the `envelope` published beside it. See [`contract/README.md`](../contract/README.md). |

## Which shape a release publishes

Two shapes exist in the wild and both are supported for as long as the raw tags
are installable, so **a consumer must not assume either one**. tan-cli#356 is
what that costs when you do: #349 pointed both installers at the archive names
unconditionally, and since no published tag has them, `sh install.sh` —
the documented command, with no arguments — 404'd on
`tan-x86_64-unknown-linux-gnu.tar.gz` at `v0.4.1`.

`checksums.txt` is the answer. It lists **every** asset in the release, it is
published at every tag, and it is the integrity source a consumer has to fetch
anyway — so it doubles as the asset manifest at zero extra cost. Both
installers now fetch it FIRST, take `tan-<triple>.tar.gz` / `.zip` if it is
listed there and the raw `tan-<triple>` / `.exe` if it is not, and then verify
the download against the digest out of that same file **before** unpacking
anything or writing to the install directory.

Deliberately **not** a version comparison against `v0.5.0`. That is a second
source of truth about the release, kept somewhere the release cannot update,
and it has to model SemVer pre-release ordering correctly (`v0.5.0-rc4` sorts
BELOW `v0.5.0`) in POSIX `sh` and in PowerShell, in agreement, forever. It is
also **not** a magic-number sniff of the downloaded bytes, even though that is
#349's own rule on the alp-sdk-vscode side: the extension holds a file it has
already fetched, whereas an installer has to choose a NAME before there are any
bytes to sniff.

An installer that finds neither name refuses and says so, naming both — with
`checksums.txt` doubling as the manifest, "this platform has no asset in this
release" and "the release shipped an asset and forgot to check-sum it" arrive
through the same door, and only the release page can tell them apart.

## Targets published

**Four** assets, one per build runner:

| VS Code `process.platform` | `process.arch` | Target triple               | Asset name                           | Built on        |
| -------------------------- | -------------- | --------------------------- | ------------------------------------- | --------------- |
| `win32`                    | `x64`          | `x86_64-pc-windows-msvc`    | `tan-x86_64-pc-windows-msvc.zip`     | `windows-latest` |
| `darwin`                   | `x64`          | `x86_64-apple-darwin`       | `tan-x86_64-apple-darwin.tar.gz`     | `macos-15-intel` |
| `darwin`                   | `arm64`        | `aarch64-apple-darwin`      | `tan-aarch64-apple-darwin.tar.gz`    | `macos-15`      |
| `linux`                    | `x64`          | `x86_64-unknown-linux-gnu`  | `tan-x86_64-unknown-linux-gnu.tar.gz` | `ubuntu-latest` + `python:3.12-slim-bullseye` |

Each archive's one top-level entry is `tan/`, containing `tan` (`tan.exe` on
Windows) plus `_internal/` (its runtime) — `install.sh` / `install.ps1` unpack
it to a private `tan-cli-lib/` directory and install a thin launcher script
alongside it rather than the executable itself. A consumer not using either
installer must unpack the archive themselves and (on Unix) `chmod +x` the
`tan` executable inside it — the archive does not require this itself
(`tar`/`zip` both preserve the executable bit that `build_binary.sh` sets),
but it is cheap insurance the installers also apply unconditionally.

### Not published (accepted 404)

| Host | Asset the extension asks for | Status |
| --- | --- | --- |
| `win32`/`arm64` | `tan-aarch64-pc-windows-msvc.exe` | not built |
| `linux`/`arm64` | `tan-aarch64-unknown-linux-musl` | not built |

A PyInstaller freeze **cannot be cross-compiled** — it embeds the interpreter
it ran under, so each asset must be built on its own architecture. That is the
constraint; the *reason* those two are absent is that this release builds on
four runners and adding two more was out of scope. Hosted arm64 runners do
exist (`windows-11-arm`, `ubuntu-24.04-arm`), and this repo is public, so their
minutes are not a barrier either. So this is a revisitable decision, not a
platform limit — do not record it as "there is no runner", and do not record it
as a billing constraint: an earlier revision of this paragraph said the arm64
minutes were "billed and plan-gated on a private repo", which stopped being true
when the repo went public and would have discouraged exactly the revisit this
paragraph exists to invite.

`x86_64-unknown-linux-musl` is also gone, and deliberately. A musl freeze is
dynamically linked against `/lib/ld-musl-x86_64.so.1` (measured in
PyInstaller's own musllinux wheel: `bootloader/Linux-64bit-intel-musl/run`), so
it runs **only on musl distros** — it is not the "static, runs on any libc"
artefact the Rust `-musl` target produced, and shipping it under that name
would break every Ubuntu/Debian/Fedora consumer.

**`install.sh` refuses a musl host (e.g. Alpine) outright, for every `--version`
— including an older tag that genuinely still publishes a `-unknown-linux-musl`
asset**, such as `v0.4.1`. This is a deliberate, host-level refusal, not a
per-tag one: the raw-vs-archive shape selection is genuinely per-tag
(tan-cli#356), but musl support is not resurrected for any tag by this
installer, past or future, regardless of what that tag's own `checksums.txt`
lists. The alternative — working on Alpine for old tags and refusing for new
ones, with the boundary being whichever `--version` a user happened to type —
is a worse promise than one clear refusal every time. A musl consumer installs
from a checkout instead (`git clone` + `pip install ./tan-cli/python`), which
the refusal message says. Do not read this refusal as fixed by #356: it
predates that change and is orthogonal to it, and moving it to run per-tag
(after the `checksums.txt` lookup) is a valid future revisit, not a limitation
inherent to musl or to PyInstaller.

### Reference `releaseAssetForTarget` (vscode side)

**Do not re-embed the extension's table here.** An in-repo snapshot of another
repo's function is exactly what rotted: the block this replaces claimed
`linux:x64` "still resolves to the `-musl` triple" and that
`SUPPORTED_CLI_VERSION` was "still pinned to the last Rust release", and both
had been false for 13 days when `v0.6.0-rc1` was cut (tan-cli#800). It also
told the reader NOT to repoint `linux:x64` yet -- advice that, followed, would
have reintroduced the `-musl` 404 that alp-sdk-vscode#444 removed.

The authority is the extension's own source:
[`alp-sdk-vscode` `src/alpCli/service.ts`](https://github.com/alplabai/alp-sdk-vscode/blob/main/src/alpCli/service.ts).
Read it there rather than here.

Measured 2026-08-31 against that checkout, for orientation only -- if this
paragraph and the file disagree, the file wins:

* `SUPPORTED_CLI_VERSION` is `"0.5.1"` on `origin/main` and `"0.6.0"` on
  `origin/dev` (`v0.6.0-rc1` shipped stable as `v0.6.0` on 2026-08-24). Neither
  pins a Rust release; the extension has fetched the Python `tan` since
  2026-08-01.
* `TARGETS` is keyed `platform/arch` (a slash, not a colon) and `linux/x64`
  maps to `x86_64-unknown-linux-gnu`, carrying the comment
  `// ── gnu, NOT musl. Do not "restore" -musl here (#444) ──`. It is a table
  of triples from which two candidate asset names are built; the release's own
  `checksums.txt` decides between them. It is not a function returning one raw
  name.
* The unpublished pair is `win32/arm64` and `linux/arm64` -- the extension
  tracks them per version in `HOSTS_WITHOUT_RELEASE_ASSET`, at
  `src/alpCli/service.ts:168` on `origin/main` (the branch the link above
  points at) and `:218` on `origin/dev`. The entry
  `"0.6.0-rc1": ["win32/arm64", "linux/arm64"]` exists on `dev` (no `"0.6.0"`
  entry has been added there yet); main's table still ends at `"0.5.1"`,
  matching its `SUPPORTED_CLI_VERSION` pin.

`release.yml`'s header calls this document the thing the extension "MUST match
exactly". That claim is only checkable if something fails when the two drift,
and nothing does today: `python/tests/gates/test_release_docs_match_the_workflow.py`
parses `## Targets published`, asset counts, publish jobs and install commands,
and never reads this section. Until such a gate exists, treat the list above as
dated orientation, not as the contract's teeth.

## glibc floor (the Linux asset)

PyInstaller has no equivalent of zigbuild's `--target …-gnu.2.31` pin: a freeze
inherits the glibc of the machine that froze it. **The old distro is therefore
the mechanism** — the Linux asset is frozen inside `python:3.12-slim-bullseye`
(Debian 11, whose own glibc is 2.31). Freezing on bare `ubuntu-latest` would
link its 2.39 and reproduce `GLIBC_2.39 not found` exactly as before. Debian
11's own glibc version is not the same number as the measured payload floor,
though — see the table below: the actual `GLIBC_` symbol versions the frozen
payload references top out at 2.30, one minor below the distro's own libc.

The floor published in the release notes is **measured, in the build image,
over the payload**, and how it is measured matters:

| Where you look | What you get | Useful? |
| --- | --- | --- |
| `readelf -V` on the onedir executable | `GLIBC_2.14`, under every image | **No.** That is PyInstaller's vendored bootloader. It is a container-INVARIANT constant — measured identical from bullseye (real floor 2.30) and trixie (real floor 2.38) — so it cannot detect the build image regressing to a newer glibc, which is the only thing the measurement is for. Lower bound only. |
| the appended payload | the real floor | **Yes.** libpython + the extension modules + their `.so` dependencies, enumerated by walking the collected onedir tree (`dist/tan/`, the launcher plus `_internal/`) and probing every file as an ELF, then read with `pyelftools`. An earlier revision of this step enumerated `.build/tan/PKG-00.toc` instead and claimed that was "unchanged by --onedir vs --onefile" -- that was false: under `--onedir` PyInstaller collects the natives into `_internal/` instead of appending them, so the TOC lists only 2 BINARY/EXTENSION entries, the floor step refuses to guess, `build` fails, and `release` (needs: `build`) is skipped under an already-pushed tag. That is what happened to the v0.5.0 tag; fixed by 70f9846 (#451). |

The build step refuses to emit a number if the scan finds implausibly few
native files or no `GLIBC_` version at all, and the release job refuses to
publish notes without one. An unverified floor in the notes is a compatibility
promise nobody checked — the retired `-gnu` asset asserted 2.31 in a comment
while its consumers hit `GLIBC_2.39 not found`.

For reference, the retired Rust `-gnu` asset (v0.3.1) measured `GLIBC_2.30`:
ran on `ubuntu:24.04` (2.39), `ubuntu:22.04` (2.35), `debian:11` (2.31); failed
on `ubuntu:18.04` (2.27). **Do not repeat the "2.31 floor / `GLIBC_2.39` not
found" wording** that `alp-sdk-vscode/src/alpCli/service.ts` carries — the
phenomenon is real, both numbers in it are wrong (alp-sdk-vscode#370).

## Dependency reproducibility (release lock)

tan-cli#437. Through v0.6.x, `build`'s two `pip install` calls resolved
`".[monitor]"` and `"pyinstaller>=6.10"` LIVE against PyPI on every run. That
made the input set to a release build **not** a pure function of the tagged
commit: re-running the exact same immutable tag on a later day could resolve
a different typer/click/rich/pyyaml/jsonschema/truststore/certifi/pyinstaller
release and ship different executable bytes under an identical version
string. A checksum or build-provenance attestation (below) authenticates
whichever bytes a given run happened to produce; neither proves the tag
deterministically maps to those bytes.

**Fixed by pinning the whole third-party input set.**
`python/release-requirements.lock.txt` is a `uv pip compile --universal
--generate-hashes` resolution of the runtime dependency set (`[project.
dependencies]` + the `monitor` extra) plus the two build-time-only tools
`pyproject.toml` deliberately does not declare (`pyinstaller`, `setuptools`
— see `build_binary.sh`'s header for why they stay out of `dependencies`).
Every entry is an exact version with every sha256 hash PyPI publishes for it,
covering all four release platforms in one file (markers like `sys_platform
== 'win32'` gate the Windows-only `pywin32-ctypes`/`pefile` entries). Both
`release.yml`'s `build` job and `clean-host.yml`'s `freeze-and-smoke` job
install it with `pip install --require-hashes -r
release-requirements.lock.txt`, then the local `tan-cli` package separately
with `--no-deps --no-build-isolation` (its deps are already satisfied by the
lock; build isolation would otherwise re-resolve `setuptools` live). `pip`
**refuses the entire install** on any hash mismatch or any unhashed
requirement once `--require-hashes` is in effect for a file — there is no
silent fallback to an unpinned resolution.

The lock is regenerated by `python/scripts/generate_release_lock.py` (needs
`uv`; `--check` verifies without touching the committed file) and is itself
verified structurally, on every `python -m pytest tests -q` run, by
`tests/gates/test_release_lock_covers_dependencies.py` — no network or `uv`
needed for that check, it is a static comparison against `pyproject.toml`.

Run with no flags, `generate_release_lock.py` reads the existing committed
lock as a preference and keeps every already-valid pin exactly as it is —
useful right after editing `dependencies = [...]`, but it does not move a
pin to a newer release just because one shipped. Moving a pin needs
`--upgrade` (every pin) or `--upgrade-package NAME` (one distribution,
repeatable); `--check` never upgrades, matching whichever of those the last
regenerate used. `.github/workflows/release-lock-update.yml`
(`workflow_dispatch`) is the reviewed path for actually moving a pin: its
`upgrade_package` input selects between the two (blank upgrades everything),
it regenerates the lock and opens a PR against `dev`, which then exercises
the new lock through `clean-host.yml`'s full four-platform
freeze-and-conformance matrix before it ever reaches a tag.

The Linux build container is pinned the same way, for the same reason: both
workflows reference `python@sha256:<digest>` (with the human-readable
`python:3.12-slim-bullseye` tag kept in a trailing comment), not the mutable
tag alone, so a Docker Hub repoint of that tag cannot silently move the glibc
floor the section above measures.

**Byte-for-byte reproducibility is NOT claimed, and is not achievable with
PyInstaller as-is** — a freeze embeds build-machine metadata (timestamps in
the bootloader, absolute build paths in some `.pyc` headers) that varies
run-to-run even from an identical locked input set on an identical runner
image. What the lock + digest pin make deterministic is the **complete build
INPUT set**: same tag, same source tree, same third-party dependency
versions and hashes, same build container digest, every time. That is the
property this issue asked for — a failed release is reproducible in the
sense that matters (rebuild it and get functionally identical bytes with the
identical dependency closure), not in the sense of an identical SHA256 on
the archive, which PyInstaller does not offer.

## Build provenance

Every release asset (all four `tan-*` archives plus `checksums.txt`,
`envelope-contract.json`, and `dependency-lock.txt` — a copy of
`python/release-requirements.lock.txt` at the tagged commit, staged so an
auditor does not need a separate checkout to see exactly what a downloaded
binary was built from — the step's `subject-path` is `assets/*`) carries
a GitHub **build-provenance attestation**, generated by
`actions/attest-build-provenance` in the `release` job. Verify a downloaded
asset with:

```
gh attestation verify <downloaded-file> --repo alplabai/tan-cli \
  --signer-workflow alplabai/tan-cli/.github/workflows/release.yml
```

`--repo` alone binds the artefact to *some* workflow in this repository;
`--signer-workflow` is what pins it to the release job specifically.

`checksums.txt` (sha256 of every archive) is itself a release asset and is
covered by the same attestation. The `release` job is the only job with
`id-token: write` / `attestations: write` — every other job keeps the
workflow-level `contents: write` (or, for `gates`, `contents: read`).

## macOS signing and notarization (tan-cli#1506)

A freshly downloaded macOS asset that is only ad-hoc signed pays a 7.7-8.7 s
first launch (Gatekeeper/XProtect inspect each of the ~54 bundled Mach-O
files); later launches take ~0.21 s. `release.yml` therefore Developer ID signs
and notarizes both darwin legs **when the secrets exist**. With any secret
absent the step logs a `::notice::` (a `::warning::` when only some are set)
and the asset stays ad-hoc signed, exactly as before; the release never fails
for lack of them.

**First signed run is on a tag.** `release.yml` runs only on `v*` tag pushes,
so the first tag after the secrets are added is the first time import, sign
and notarize execute, and any failure there withholds every asset and spends
the tag. Add the secrets, then cut a throwaway pre-release tag (for example
`v<next>-rc0`, deleted afterwards) to prove the path before a real one.

The identity is imported only **after** the freeze-and-test step (pip,
every locked dependency, PyInstaller, pytest), so no third-party code ever
runs while the keychain is unlocked. A separate step then signs the onedir,
rebuilds the archive with `/usr/bin/python3 -I` (stdlib only), re-checks the
size ceiling and locks the keychain.

The notary values reach only the notarize step (straight from `secrets.`);
none is written to `GITHUB_ENV`. The `.p12` is deleted right after import, the
`.p8` is decoded inside the notarize step and deleted on its exit, and the
keychain is locked at the end of the sign step and deleted in an `if: always()` step.

**Store the five secrets as environment secrets**, not repository secrets:
Settings > Environments > `release-signing` (the `build` job names it), with
deployment branches and tags limited to the tag rule `v*`. Repository secrets
are readable by a workflow pushed on any branch; environment secrets reach
only a `v*` tag run.

**Prerequisite:** a paid Apple Developer Program account, a *Developer ID
Application* certificate exported with its private key as `.p12`, and an App
Store Connect API key (Users and Access > Integrations > Keys; Developer
access suffices) for `notarytool`.

| Repo secret | Content |
|---|---|
| `APPLE_DEVELOPER_ID_P12_BASE64` | `base64 -i cert.p12` of the Developer ID Application identity |
| `APPLE_DEVELOPER_ID_P12_PASSWORD` | the `.p12` export password |
| `APPLE_NOTARY_KEY_ID` | App Store Connect API key ID |
| `APPLE_NOTARY_ISSUER_ID` | issuer UUID shown on the Keys page |
| `APPLE_NOTARY_KEY_P8_BASE64` | `base64 -i AuthKey_XXXX.p8` |

How it works: the identity is imported into a throwaway keychain
(deleted in an `if: always()` step); `build_binary.sh` signs every Mach-O under
`dist/tan/` (nested code first, `tan` last, `--options runtime --timestamp`,
entitlements `python/scripts/macos_entitlements.plist` on `tan` only) before
the archive is made, so the tarball carries signed bytes;
`scripts/macos_notarize.sh` then submits a zip of the same tree with
`notarytool submit --wait` and fails the leg unless the status is `Accepted`.
`test_packaged_binary.py` runs against the signed binary, so a hardened-runtime
start failure fails the leg. The entitlement set is deliberately minimal
(`allow-unsigned-executable-memory` only); widen it only on evidence.

**No stapling.** A ticket cannot be stapled to a bare tarball or Mach-O. The
notarization still takes effect through Gatekeeper's online ticket lookup by
code-directory hash; an offline first launch can still take the slow path.

**Measuring quarantine cost** (run on macOS, on a fresh copy each time, never
a copy that has already launched once):

```
d=$(mktemp -d) && tar -xzf tan-aarch64-apple-darwin.tar.gz -C "$d"
xattr -w com.apple.quarantine "0083;5f000000;curl;" "$d/tan"   # quarantined
time "$d/tan/tan" --version
d2=$(mktemp -d) && tar -xzf tan-aarch64-apple-darwin.tar.gz -C "$d2"
xattr -dr com.apple.quarantine "$d2"                           # stripped
time "$d2/tan/tan" --version
```

`tar` does not itself add the flag, hence the explicit `xattr -w`. Compare the
first-launch time of the signed+notarized asset against the ad-hoc one; the
issue closes only once that measurement exists.

## The board repeat test must pass BEFORE every tan tag

**Required for every tag, pre-releases included (tan-cli#1693).** Tests without a board cannot
show that connecting to one is reliable. Before you push the tag:

1. Install `tan` from a git checkout of the commit you will tag (`pip install -e ./python`), so that
   the summary can name the commit. `tan --version` must print the version to release.
2. Run the full [board repeat test](board-repeat-test.md) (300 connections, 50 RAM runs,
   20 flashes) **on Linux and on Windows**, each with one real board. It does not run on macOS.
   Both flash projects need a program for both Cortex-M55 cores, otherwise the flash stage is "not tested"
   and the result cannot be stored.
3. Both runs must end with exit code 0, and both summaries must be titled "PASS". Exit code 2
   (incomplete) or 3 (partial) is not a pass.
4. Check that both summaries name the commit you will tag, without local changes.
5. Post both `summary.md` files in the release issue or pull request. Do not post `results.json`.
6. Store each result on the tested commit. Use the folder that the test wrote and the link of the
   comment with its `summary.md`:

   ```sh
   python python/scripts/board_proof.py post --results DIR --summary-url URL
   ```

   Run it in a checkout of the tested commit: it refuses when the board repeat test there is another
   one. It needs the GitHub CLI (`gh`), signed in with write access. `--dry-run` shows what it would
   store. Only the numbers of runs, the J-Link version, the tan version and the commit are sent.
7. Ask for the verdict that the release workflow will give, then push the tag:

   ```sh
   python python/scripts/board_proof.py check --tag vX.Y.Z --commit "$(git rev-parse HEAD)"
   ```

The result belongs to one commit. Merge the release branch into `main` first, then test and tag the
commit that is on `main`. Any later commit has another ID and needs its own test. The test covers an
install from source, not the released files, which are built after the tag.

**The workflow refuses a tag without this proof.** Before anything is built, `verify-version` reads
the commit statuses `board-repeat-test/linux` and `board-repeat-test/windows` of the tagged commit.
The newest one of each counts. A `success` counts only with the text that `post` writes: at least 300
connections, 50 RAM runs and 20 flashes, and the version of the tag. The table calls anything else
"not `success`".

| Version | Linux | Windows | Tag |
|---|---|---|---|
| any | missing, or not `success` | any | refused |
| `0.9.0` | `success` | missing, or not `success` | refused |
| `0.9.0-rc6` | `success` | missing | refused, unless `CHANGELOG.md` has the line below |
| `0.9.0-rc6` | `success` | `failure`, or any other state than `success` | refused, also with the line |
| any | `success` | `success` | goes on |
| without a `-`, but with the line below | any | any | refused |

When GitHub does not answer, or the answer cannot be read, the tag is refused too.

**A pre-release without a test on Windows is an exception that the maintainer must approve before
anybody writes the line.** The section of exactly that version in `CHANGELOG.md` must then have this
sentence on a line of its own, so that customers can read it:

```
Board repeat test: not run on Windows for this pre-release.
```

A version without a `-` has no exception, and with this line its tag is refused. The line changes the
commit, so write it before the test on Linux. When the test on Windows then passes after all, the tag
goes on, and the release page says that the changelog was written before that test.

**A tag on a commit without this check is not checked.** A tag push runs the `release.yml` of its own
commit, so an old commit runs the old workflow. For such a commit, look at both results yourself.

**Whoever replaces a failure with a later pass** on the same commit says in the comment with
`summary.md` why the earlier test failed. Another run that passes does not prove a fix.

**After a refusal this attempt has built and published nothing.** When only a result is missing, the tag does
not have to move: post the result, wait until the workflow run has ended, and run its failed jobs again
with `gh run rerun <run ID> --failed`. That also starts the jobs that were skipped. A correction in
the repository, also the line above, is a new commit and needs a new test and a new tag.

The release page shows the result in one line, also when the test did not run on Windows. The proof
stops mistakes, not intent: whoever may write to the repository can also copy such a status by hand.

## alp-sdk must be released BEFORE (or with) the tan tag that requires it

**Check this before every tag.** `tan/planner/` is a hash-audited mirror of
alp-sdk's planner, and a re-sync can start REQUIRING a `metadata/**` fact that
only unreleased alp-sdk carries. When it does, the released `tan` refuses on a
released alp-sdk, and the refusal reads to a customer as a defect in their own
board or SoM metadata. That is not hypothetical — it is tan-cli#591, found in
the v0.6.0 triage sweep, and the maintainer's 2026-08-09 decision on it was
**option 3: cut an alp-sdk release when tan is about to release.** No SDK
version floor in tan, no graceful degradation. This section is where that
decision lives, because an issue is not a checklist.

**The order.** A tan release that needs newer alp-sdk data takes these steps, in
this order (tan-cli#1688):

1. **alp-sdk publishes the release.** Its tag has to exist first: the scaffold's
   doc links carry the alp-sdk version (`blob/v0.19.0-rc1/`, for example), and
   the emitter only writes them for a tag it can find.
2. **tan vendors the scaffold again and moves its alp-sdk pins to that
   release.** Until then `scaffold_byte_parity.py` fails against the new
   release, even when only its version number changed.
3. **tan is tagged**, after the `release/v*` pull request has passed
   `release -- parity vs published alp-sdk`.

**The release PR runs the tag's comparison.** The `release-sdk-parity` job in
`parity.yml` runs on every pull request from a `release/v*` branch, and again
on the tag push. Both compare with the same alp-sdk release: the newest
published one, pre-releases included only when `TAN_VERSION` is a pre-release.
The branch has to be named `release/v*`, or the job does not run. It is not a
required check, so read its result before merging. If alp-sdk publishes a
release between that run and the tag, run it again. `v0.9.0-rc3` is why this
exists: every PR check passed, the tag was pushed, and only then did the job
fail at "toolchain lock byte-parity". Nothing was published.

**The check.** Three kinds of change bind a tan tag to an alp-sdk release:

1. **A requirement.** The planner has started requiring a `metadata/**` fact.
   This is the tan-cli#591 class: a released `tan` refuses on a released
   alp-sdk.
2. **An emit difference.** tan now emits bytes that differ from the released
   alp-sdk's own emitter: an added manifest key, a new `alp.conf` line. Nothing
   refuses, so a check limited to the first kind lets it through.
3. **The vendored scaffold point.** `python/tan/templates/vendored/MANIFEST.md`
   names an alp-sdk commit that the released tag does not contain.

**Tag containment is the check; the job is only a backstop.** For every such
change since the last tag, confirm its alp-sdk commit is contained in the
release a tag push is measured against, which is `releases/latest`.
`git tag --contains` is not that test: it also lists pre-release tags, and
`releases/latest` never returns one.

```
T=$(gh api repos/alplabai/alp-sdk/releases/latest --jq .tag_name)
git -C <alp-sdk> merge-base --is-ancestor <PINNED_SDK_COMMIT> "$T" && echo contained
git -C <alp-sdk> merge-base --is-ancestor <commit> "$T" && echo contained   # per change
```

The planner mirror and the vendored fixtures are pinned no later than
`PINNED_SDK_COMMIT`. So when the first command says `contained`, every change
taken from upstream is covered. It does not cover a tan-side forward-port that
landed ahead of the pin; that still needs the job.

**What the `release-sdk-parity` job (`parity.yml`) actually decides.**
Its verdict is narrower than "any difference reds it":

- `kconfig_fixture_parity.py`, `toolchain_lock_parity.py` and
  `scaffold_byte_parity.py` each fail the job on a non-zero exit. Kind 3 reds
  the job here, reliably.
- The planner step runs pytest under `set +e` and does not act on its exit
  status. Once the guard (`test_a_bound_sdk_root_still_ships_the_planner_oracle`)
  PASSES, the only verdict is whether
  `test_the_breadth_layer_still_covers_every_board` PASSED, meaning at least 90
  boards and 2900 artefacts were compared. A SKIPPED guard is accepted only
  when the released alp-sdk has retired `scripts/alp_orchestrate/` and the
  frozen planner oracle is bound.
- Only `GENERATE_MODES` and the board-tree comparison feed that counter. A
  difference confined to a mode that appears only in `RENDER_MODES`
  (`system-manifest`, `dts-reservations`, `dts-partitions`,
  `storage-mounts-c`, `tfm-conf`) fails
  `test_every_mode_is_byte_identical` and still leaves the job green. The
  `memory[]` pane (tan-cli#1251) is exactly that case: on its own it does
  **not** red the job. Kinds 1 and 2 red the job only when they drop enough
  boards below the breadth floor.

So "green" on a tag push means all of the following, not one test id:

- all three `--sdk` scripts exit 0;
- the guard PASSED;
- the breadth node PASSED;
- the pytest log shows no failures in `test_planner_emit_parity.py` or
  `test_planner_axis_build_plan_parity.py`, because the step itself ignores
  them.

`test_every_mode_is_byte_identical`, taken on its own, once hid five of the six
rows below.

**CLEARED for tan `0.6.0` on a STABLE floor as of 2026-08-23. These two rows
stopped withholding that tag; the next tag is withheld by the NOT CLEARED
section below:**

| Requirement | alp-sdk commit | In a tag? |
|---|---|---|
| SE-owned ATOC reservation (`atoc` in `memory_map:`) — alp-sdk#1289 | `d639e777` | **YES, stable** — contained in `v0.16.0` (`Latest`, 2026-08-23T19:23:04Z). Was pre-release-only (`v0.16.0-rc1`) until that tag existed |
| `zephyr_peripherals_dtsi` on the SoC JSON — alp-sdk#1352 | `7d58ef32` | **YES, stable** — descendant of the above, same answer |

Both are reached by `tan generate --target zephyr-board` on any `E1M-AEN*`
SKU. Re-measured 2026-08-24 against alp-sdk's published releases:
`compare/d639e777...v0.16.0` and `compare/7d58ef32...v0.16.0` both report
`status=ahead`, so each commit is an ancestor of the released `v0.16.0` tag.
An AEN user on the newest STABLE alp-sdk a default install produces can now
run the command.

**How the call was made, for the record.** This section previously left the
release engineer a choice: cut on a pre-release floor, or wait for alp-sdk
`v0.16.0` final. For **tan `v0.6.0`** the choice was *wait* — alp-sdk
`v0.16.0` was released first, on 2026-08-23, and tan `v0.6.0` was cut after
it. That is also the shape the maintainer's 2026-08-09 decision on
tan-cli#591 (option 3, "cut an alp-sdk release when tan is about to release")
prescribes, so the two now agree rather than trading off. The choice is
recorded here as well as in the release PR, because a release PR is harder to
find later than this file.

**For those two rows the trigger has fired.** The refusal this section used to
quote (*"upgrade alp-sdk to a release that includes alp-sdk#1289"*) no longer
exists in tan's `zephyr_board.py`. A checkout that predates either requirement
now gets `SdkTooOldError` from `tan/planner/sdk_capability.py` (tan-cli#591).
That error names the missing capability and its alp-sdk issue, and says
*"upgrade alp-sdk, or pin tan to a release that predates the requirement"*. It
still names an issue rather than a released version. **alp-sdk#1354** was
closed on 2026-08-27 (alp-sdk#1732). The ATOC message is still not the one a
user sees first: `_aen_peripherals_dtsi()` runs first, and `d639e777` is an
ancestor of `7d58ef32`, so every checkout with the field already has the
region.

**CLEARED for a stable tag on 2026-10-13.** alp-sdk `v0.17.0`
(`84132b98a53a9f0e5ef9e7622a38c6d637439873`) is `releases/latest` and contains
the floor `4b206c8a60d56af318741491a6fecdc499dfcd36` (`compare/4b206c8a...v0.17.0`
reports `status=ahead`; against `v0.16.0` it reports `behind`). tan's pins moved
from `7584a3562e9e5b9c09c86ada233cac42d2103b14` (an ancestor of `v0.17.0`,
`ahead_by=15`, `behind_by=0`) to the `v0.17.0` tag commit itself.
`planner_resync.py --to 84132b98` reported up to date; the planner oracle was
recaptured and only `sdkVersion` changed (`0.17.0-rc2` -> `0.17.0`, all 103
build-plan emits); the vendored scaffold's doc links were re-vendored from
`v0.17.0-rc2` to `v0.17.0` (19 files). Measured against the `v0.17.0` checkout:
`kconfig_fixture_parity.py`, `toolchain_lock_parity.py` and
`scaffold_byte_parity.py` (10/10 pairs) exit 0, and with `ALP_SDK_ROOT` bound
to it `tests/parity/test_planner_emit_parity.py` (the guard and the breadth
node included) passed with 0 failures. The table and the "Done when" list
below are the pre-release record; `v0.17.0` resolves every **NO** row in it.
The text below is the record of how the gate stood before that release.

**NOT CLEARED for a stable tag as of 2026-10-10.** A pre-release tag is
cleared separately; see "Pre-release cut" below. The planner mirror, the
vendored scaffold point and the frozen planner oracle are pinned at alp-sdk
`v0.17.0-rc2` (`84a6e0d211d6cc7898e1c3827cfff9b43ed309c7`). The release a tag push is measured
against is the stable `v0.16.0`, which contains none of the six commits below.
The pre-release `v0.17.0-rc1` (2026-10-08) contains the floor commit
`b04bb0f7a0edf6af759053311ba66eda0158968b` (`compare/b04bb0f7a...v0.17.0-rc1`
reports `status=ahead`), but `releases/latest` never returns a pre-release, so
it does not clear the tag; it does not contain `a5a137c7b` either, which is
fine, because the pin is not the floor (see the decision below).

The six rows were measured on 2026-09-10 against a pin of `20fec7a7`, with the
`release-sdk-parity` job replicated step by step on a `v0.16.0` SDK:
`scaffold_byte_parity.py` exited 1 on 8 of 10 (template, SKU) pairs and the
planner step's breadth node failed, while `kconfig_fixture_parity.py` and
`toolchain_lock_parity.py` exited 0. Every row is an ancestor of the floor.
Tracked in tan-cli#1258, with the full measurement.

| Change | Kind | alp-sdk commit | On `dev` since | Effect against `v0.16.0` | In a tag? |
|---|---|---|---|---|---|
| Vendored scaffold point — alp-sdk#1914 | scaffold point | `ff27f179` | before #1251 | `scaffold_byte_parity.py` exit 1, 8 of 10 pairs FAIL (10 of 10 PASS against `20fec7a7`). This alone reds the job | **NO** |
| `CONFIG_ALP_SDK_SOM_HW_REV` in per-core `alp.conf` — alp-sdk#1862 | emit | `b3775381` | before #1251 | zephyr-conf render differs; boards drop out of the breadth count. Against an alp-sdk that predates this commit (no `ALP_SDK_SOM_HW_REV` Kconfig symbol — true of every stable release through `v0.16.0`), the emitted `alp.conf` assignment is undefined, and `west build`'s own Kconfig configure step aborts on it (`error: Aborting due to Kconfig warnings`) for *every* Zephyr board, not only AEN/V2N/V2M — see the decision below and `CHANGELOG.md`'s floor entry | **NO** |
| Boot-banner block in `alp.conf`, and a **requirement** on `metadata/e1m_modules/aen/on-module-links.yaml` — alp-sdk#1964 | emit + requirement | `eff266b6` | before #1251 | The Boot-banner block is the first diff on all 98 failing `--emit zephyr-conf` renders, which is what drops those boards out of the breadth count. AEN `tan generate --target zephyr-board` also exits 3: `ZephyrBoardEmitError: no <sdk>/metadata/e1m_modules/aen/on-module-links.yaml` | **NO** |
| **Requirement** on `metadata/e1m_modules/v2n/supervisor-links.yaml` — alp-sdk#1924 | requirement | `dbfa06bd` | before #1251 | V2N/V2M `tan generate --target zephyr-board` exits 3: `ZephyrBoardEmitError: no <sdk>/metadata/e1m_modules/v2n/supervisor-links.yaml` | **NO** |
| `memory[]` pane in `system-manifest.yaml` — alp-sdk#1365 / #2030 | emit | `96a382929b` | #1251 | `--emit system-manifest` differs on 99 of 100 boards. `system-manifest` is in `RENDER_MODES` only, so on its own this does **not** red the job (see "The check.") | **NO** |
| `e1m_i2c0` **required** in `on-module-links.yaml` — alp-sdk#2036 | requirement | `20fec7a7` | #1251 | Not reached against `v0.16.0`, because the file is missing first. Refuses on alp-sdk trees in [`eff266b6`, `20fec7a7`) | **NO** |

Released `tan` `0.6.0` is unaffected; this binds the next tag cut from `dev`.
Against `v0.16.0`, `tan build --materialise` on an AEN example still exits 0,
because `--materialise` never runs `west build`, so Kconfig configure never
sees the undefined symbol. (No `tan build` path invokes the zephyr-board
emitter at all; only `tan generate --target zephyr-board` does.) A full
(non-`--materialise`) `tan build` on *any* Zephyr board against an alp-sdk
that predates `b3775381` (every stable release through `v0.16.0`) does reach
`west build`'s Kconfig configure step and aborts there on the `b3775381`
row's undefined symbol — see the decision below. The failure a customer running `tan generate --target zephyr-board`
would see is the tan-cli#591 class this section exists for; AEN/V2N/V2M hit
that exit-3 refusal earlier still, before Kconfig is ever reached.

**Decision for the next tag (maintainer, 2026-09-10; current as of 2026-10-10).**
The same option 3 as tan-cli#591: tan `0.7.0` waits for a STABLE alp-sdk
release whose tag contains `b04bb0f7a0edf6af759053311ba66eda0158968b`.
alp-sdk#2047 (milestone `v0.17.0`) tracks cutting it. No SDK-capability gate
is added around `memory[]` or any other row.

**Pre-release cut (maintainer, 2026-10-10).** That decision binds the stable
`0.7.0` only. The maintainer approved a tan pre-release, `v0.7.0-rc1`, paired
with an alp-sdk pre-release. For a hyphenated tan tag, `release-sdk-parity`
now resolves alp-sdk's newest non-draft release, pre-releases included. A
stable tan tag still uses `releases/latest`, so the stable gate above is
unchanged. `v0.17.0-rc1` could not be the pair; measured against it on
2026-10-10, the job's own steps gave:
- `scaffold_byte_parity.py` exit 1, 2 of 10 pairs FAIL (`edge-ai/E1M-AEN801`
  and `edge-ai/E1M-V2N101`, `src/cold_chain.c: content differs`);
- the planner module 76 failed, every AEN `zephyr-board` emit exiting 3 with
  `SdkTooOldError` (`aen.som_power_domains`, alp-sdk#2784, schema added in
  `4b206c8a60d56af318741491a6fecdc499dfcd36`, which is not in rc1).

So alp-sdk `v0.17.0-rc2` was cut from `dev` at
`1d20103ba367668ab4ed9b139dc69c246198d2f1` (tag commit
`84a6e0d211d6cc7898e1c3827cfff9b43ed309c7`, 2026-10-10), tan's pins moved to
the tag commit, and tan `v0.7.0-rc1` requires it. The planner mirror had nothing
to port across that range (`planner_resync.py`: up to date); the planner oracle
was recaptured, and the only change was `sdkVersion` on all 103 build-plan
emits. Measured against the tag the same day:
`kconfig_fixture_parity.py` and `toolchain_lock_parity.py` exit 0,
`scaffold_byte_parity.py` exits 0 with 10/10 pairs after the link re-vendor,
and the planner module has 1860 passed, 0 failed.

- **The floor is not the pin.** Each planner re-sync (tan-cli#1268, #1275,
  #1278, #1309, #1216, #1401, #1425, #1393) moved the pin along the same seven
  sites; only #1268 -> #1275 -> #1278 -> #1309 -> #1216 moved the floor, through
  `81a9d515`, `c81cb5db`, `34c11c9de` and `ac0e2a5e0` (each an ancestor of the
  next) to `b04bb0f7a`, the one commit in the last range that adds a hard
  requirement: `tan generate --target zephyr-board` for a V2N/V2M `m33_sm` core
  reads the SoC spec's `openamp_carveout` block (alp-sdk#2685) and refuses an
  SDK whose spec has none. `STRICT_LOADERS_PINNED_SDK_COMMIT` stays at
  `34c11c9de`, since `scripts/strict_loaders.py` did not change after it.
- **Newer planner features are not requirements.** Past the floor, the plan's
  `alp.overlay` / `cmake-args.txt` / `alp_hw_info_build.h` / `alp-west-libs.yml`
  artefacts (alp-sdk#2771, #2778) and the `pinctrl_som_power` group
  (alp-sdk#2795) are rendered by tan's own in-process planner. Two behave
  differently on an SDK older than the pin and are documented rather than
  gated: the AEN `zephyr-board` emit renders `alp,som-power` from
  `power_domains:` in `metadata/e1m_modules/aen/on-module-links.yaml`
  (`on-module-links-v2`, alp-sdk#2784) and refuses an older checkout with
  `SdkTooOldError` (`aen.som_power_domains`), and a board.yaml `cameras:` entry
  selects its owner core's camera from the connector's `zephyr_shields:` /
  `linux:` (alp-sdk#2791), so against an older checkout a project WITH
  `cameras:` gets a `camera-select-failed` plan warning and no slice command
  for the cores that could own the camera.
- **E1M-NX9101 removal is a contract change (tan-cli#1425, PR #1427; the mirror-side removal came with the #1216 re-sync to `6159a7b1a`).**
  alp-sdk dropped the module (alp-sdk#2781, #2782; it was never produced) and
  tan removed every `E1M-NX9101` / i.MX 93 row it kept: the `E1M-NX9` family
  in `_SOM_FAMILIES`, the buildability, scaffold, `pinmux` and model-zoo arms,
  the `rpmsg-imx93` parity and planner-oracle fixtures, and the NX9101 leg of
  `release-combination.yml`. A `board.yaml` or `--som` naming `E1M-NX9101` is
  no longer planned or buildable, `tan explain --template` publishes
  `initRefusesSkuPrefixes: []`, and `tan new-som --ethos-u-variant` no longer
  offers `u65`. This is one of the `BREAKING` entries in `CHANGELOG.md`'s
  `## [0.7.0-rc1]` preamble (carried into `## [0.7.0]` at GA); no NX9101 leg
  exists in the tag-time matrix any more.
- **Renumbered `0.6.1` -> `0.7.0` (maintainer, 2026-09-19).** Pre-1.0 SemVer
  puts a break in the minor: the floor breaks a v0.6.0 consumer's `tan build`
  on *any* Zephyr board (Kconfig configure aborts on the undefined
  `ALP_SDK_SOM_HW_REV` symbol; `b3775381`, alp-sdk#1862, is an ancestor of the
  floor), not only AEN/V2N/V2M's `tan generate --target zephyr-board`. That is
  one of several `BREAKING` entries; `CHANGELOG.md`'s `## [0.7.0-rc1]` preamble
  (carried into `## [0.7.0]` at GA) names every one.

Done when:

- every row above reads **YES** and names a stable tag that contains
  `b04bb0f7a` (so its `metadata/e1m_modules/*.yaml` presets are
  `schema_version: 2` with `inference.auto_order`);
- the **whole** `release-sdk-parity` job is green on the tag push, in the sense
  defined under "The check.": all three `--sdk` scripts exit 0, the guard and
  the breadth node PASSED, and the pytest log shows no parity failures (the
  planner step does not act on them);
- the release CHANGELOG states "requires alp-sdk `vX.Y.Z` or newer", as `0.6.0`'s
  did for `v0.16.0` (tan-cli#1258). Done for `0.7.0`: `## [0.7.0]` names
  `v0.17.0`.

## Decisions

- **Archive, not a raw binary (tan-cli#349, from v0.5.0).** The build
  switched from PyInstaller `--onefile` to `--onedir`, so each release asset
  is now a `.zip`/`.tar.gz` archive of a directory (`tan` + `_internal/`), not
  a single raw executable. **Why**: `--onefile` re-extracts its whole ~14 MB
  runtime into a fresh temp dir on EVERY invocation — measured 13–19 s for
  `--version` on the published v0.5.0-rc4 macOS asset (unsigned re-extracted
  `.dylib`s get re-verified by the OS on every load) — which blew past
  alp-sdk-vscode's own 3 s version-probe budget (`vscodeAdapter.ts:1406`): that
  asset's `--version` TIMED OUT under the extension's own probe, not merely
  "slow". `--onedir` extracts once, at install time, instead of once per
  invocation — measured 0.337 s mean vs 0.880 s mean for `--version` on the
  same host, a >2x win even on Windows, which was never the platform in
  trouble. This is a real behavioural cost, not a preference, so raw-binary
  stays retired for NEW tags even though it was simpler for a consumer to
  fetch: `install.sh` / `install.ps1` absorb the extra unpack step so most
  consumers never see it. Retired for new tags is not the same as gone: the raw
  assets already published stay published and stay installable, which is why
  both installers keep a working path for them and pick per release rather than
  per version number (tan-cli#356).
- **Four targets, one per runner.** A PyInstaller freeze embeds the interpreter
  it ran under, so there is no cross-build to be had: the runner IS the target.
  Eight targets were possible while the binary was a `cargo` build (Windows
  arm64 and macOS x64 cross-compiled via `rustup target add`; every Linux
  target via `cargo-zigbuild`) and none of that survives the port.
- **Every asset is executed before it is published.** `cargo build` proved a
  binary linked; a freeze proves nothing until it runs, so each build leg runs
  `python/tests/conformance/test_packaged_binary.py` against the artefact it
  just produced (archive layout, `--version` inside the extension's 3 s probe
  budget, `tan init --preview` to prove the packaged scaffold templates
  survived).
- **Race-free publish.** Matrix jobs upload artifacts; a single `release` job
  collates and creates the release, so parallel jobs never race on release
  creation.
- **The GitHub release needs no secrets** — archives, `checksums.txt`,
  `envelope-contract.json` and the provenance attestation all run on the default
  `GITHUB_TOKEN`. `CARGO_REGISTRY_TOKEN` and `NPM_TOKEN` are both gone with
  their jobs, and the channel that replaced them **reads no secret at all**:

  | Job | State | Consequence |
  |---|---|---|
  | `publish · crates.io` | **deleted** | Do not advertise a `cargo install` path; the name on crates.io resolves only to a stale Rust program. |
  | `publish · npm shim` | **deleted** (tan-cli#1054) | The shim was a downloader for four platform-specific assets and 404'd at install time on `win32/arm64` and `linux/arm64` (tan-cli#436). It was never published, so there is no installed base. |
  | `publish · PyPI` | **live, opt-in** — final tags only, and then only when the repository variable `TAN_PYPI_PUBLISH` is `true` | Unarmed, the job still builds the sdist + wheel and records `published=false` in the run summary. Armed, it uploads and `release_gate` fails the tag if it did not. |

  **PyPI uses Trusted Publishing (OIDC), not a token.** This is the whole
  reason the channel moved. `NPM_TOKEN` was configured for v0.4.1 and the job
  still failed — `npm error code EOTP`, because a classic/publish token on a
  2FA account makes `npm publish` demand an interactive one-time password no
  CI run can answer. Only an npm **automation** token was exempt. A
  missing-secret refusal cannot catch that shape: the token is present, so the
  job proceeds and fails at the registry, after signing a provenance statement
  into the public transparency log for a version that never published (#233).
  Trusted Publishing removes the whole credential class rather than
  re-provisioning it — `publish_pypi` has `id-token: write` and no
  `secrets.*` reference anywhere.

  There is a second reason not to reach for a token here: PyPI cannot scope an
  API token to a project that does not exist, so any token minted before the
  first publish is necessarily **account-scoped** — publish and yank rights on
  every project under that account. The pending-publisher flow binds the
  identity before the project exists and skips that window entirely.

  Both retired jobs previously emitted a `::warning::` and exited **0**, so the
  run summary read `publish · crates.io  success` while crates.io answered
  `crate does not exist` — what shipped for v0.4.0 (#151). The lesson survives
  both deletions: a publish channel that cannot work must fail or be switched
  off, never report success. And a job existing is still not a package
  existing — `TAN_PYPI_PUBLISH` being `true` is necessary, not sufficient; the
  pending publisher has to be configured on pypi.org first.
