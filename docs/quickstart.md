<!-- SPDX-License-Identifier: Apache-2.0 -->
# Quickstart in detail

The full walkthrough from an empty directory to a flashed board. The short version is in the [README](../README.md#quickstart).


Start in an empty working directory:

```sh
git clone https://github.com/alplabai/alp-sdk
tan bootstrap --sdk-root ./alp-sdk
tan init --name my-app
cd my-app

tan validate
tan build
tan size
tan run --flash --confirm
```

What those commands do:

1. `bootstrap` prepares west, Zephyr, the Python environment and SDK
   dependencies into a workspace venv **next to the SDK checkout** -- which
   for the Quickstart's own invocation means `./.venv`, not
   `alp-workspace/.venv`: `west init -l ./alp-sdk` forces the west topdir to
   be the checkout's PARENT, and starting in an empty directory makes that
   parent the current directory. `alp-workspace/` appears only in the two
   cases further down: you pass `--workspace`, or the directory held
   something besides the checkout and `bootstrap` relocated it there for
   you.

   After the Python packages are installed, `bootstrap` runs
   `west zephyr-export`, which registers the workspace's Zephyr with CMake
   (tan-cli#1616). If that fails, it warns with `bootstrap.zephyr-export` and
   the command to retry, and still completes: `tan build` does not use the
   registration, only plain CMake or a `west build` without `ZEPHYR_BASE` set
   does. If the cause is a missing Python module, `tan build` can fail too;
   re-run `tan bootstrap` (without `--no-pip`). The step is skipped with
   `--no-west` and for an existing `$ZEPHYR_BASE` workspace that `bootstrap`
   reuses.

   `bootstrap` then, as its final phase (ADR 0021 Lane 1 P1),
   acquires the Zephyr SDK cross-toolchain (`arm-zephyr-eabi`) that
   `tan build` needs for real silicon, into the artifact-keyed store
   `~/.alp/toolchains/zephyr-sdk-<version>-arm-zephyr-eabi/` (or
   `$ALP_TOOLCHAIN_ROOT`, shared across every project pinning that same
   version). It reads the version to install from the SDK checkout's own
   `metadata/toolchains.json`, so a pin bump there reaches you on your next
   `tan bootstrap` with no `tan` upgrade needed. A second `tan bootstrap`
   against the same pin is near-instant: it probes the existing install's
   compiler and re-verifies its stamp rather than reinstalling. Pass
   `--no-toolchain` to skip this phase (the rest of `bootstrap` is
   unaffected, and `native_sim` builds never need a cross toolchain at all).
   What the phase verifies (tan-cli#1496, tan-cli#1556): `tan` downloads both
   pinned archives itself -- the SDK's minimal bundle and the
   `arm-zephyr-eabi` toolchain -- and hashes each against alp-sdk's sha256 pin
   (`metadata/toolchains.json`) while it streams. Nothing is re-hashed from
   disk afterwards. A hash mismatch refuses with
   `bootstrap.toolchain-pin-mismatch` -- and only then does `tan` read the
   release's own `sha256.sum`, to say what it is consistent with (an upstream
   republish, or bytes changed in transit) -- as evidence to check on the
   release page, never as a reason to move the pin (tan-cli#1559); the sum
   never blocks an
   install on its own. An archive that cannot be fetched (offline, a SOCKS
   proxy) refuses with `bootstrap.toolchain-pin-unverified`; both stamp
   nothing; a pinned archive upstream does not serve (HTTP 404/410) refuses
   with `bootstrap.toolchain-install` and is not retried. The stamp records
   what was checked: an install by a `tan` before tan-cli#1556 is reported as
   having had only its toolchain archive pin-checked, and one before
   tan-cli#1496 as never compared with the pin.
   `tan` no longer runs `west sdk install` for this. West ignored
   `--install-dir` whenever CMake could find the pinned SDK version anywhere
   it searches (your home directory, a `bin` directory on `PATH`, the CMake
   package registry), and it registered tan's temporary install directory in
   that registry. It also listed releases through the rate-limited GitHub
   API. None of that happens now: the phase needs no GitHub token, writes no
   CMake package-registry entry, and removes the dead entries older `tan`
   versions left (tan-cli#1553). It also installs nothing from the SDK's
   `hosttools/` bundle, so it needs no `file` on PATH; Zephyr treats `dtc`
   and `openocd` as optional and a real-silicon build needs neither, but if
   you want them, run the manual command below (and then you do need `file`).

   **See the changes first.** `tan bootstrap --dry-run` downloads and writes
   nothing. It shows the toolchain's version, folder and download size, or that
   it is already installed, and lists every place outside the workspace that the
   real run changes: the toolchain folder, the CMake package registry, the
   default SDK files in `~/.alp` when the checkout is moved, and pip's download
   cache. With `--format json` these are `data.toolchain` and
   `data.outsideWorkspace` (tan-cli#1716).

   **LLVM/Clang (opt-in).** `tan bootstrap --toolchain llvm` also installs
   the Zephyr SDK LLVM toolchain alp-sdk pins (`llvm-toolchain` in
   `metadata/toolchains.json`) into the same store as `llvm/`, where the
   SDK's `cmake/zephyr/llvm/` finds it. Nothing installs it without the
   flag, and `tan build` never downloads it; GNU stays installed and stays
   the default compiler. The GNU store must already be verified (a normal
   `tan bootstrap` first, or the same run). Before downloading, text mode
   prints the archive, its source URL, size, sha256, the free disk it needs
   (alp-sdk's measured extracted size plus 15% and the archive, ~2.1 GiB on
   linux-x86_64) and where its licence is recorded. The archive is hashed
   against the pin, extracted beside the store, and only moved into place
   after `clang --version` and `ld.lld --version` run, `lib/clang-runtimes`
   exists and the file bytes reach at least 98% of alp-sdk's measurement. It gets its own
   stamp, `.alp-toolchain-stamp.llvm-toolchain.json`; the GNU stamp is not
   touched. The flag still downloads under `--no-toolchain`/`--no-west`, into
   an already verified store only. On Windows, a store path long enough to
   push the deepest LLVM file past MAX_PATH warns with
   `bootstrap.llvm-long-path`; enable `LongPathsEnabled` or set a shorter
   `ALP_TOOLCHAIN_ROOT`.
2. If you skip the toolchain phase, or need to point at a different pin, run
   `west sdk install` by hand from inside the workspace venv:

   ```sh
   source .venv/bin/activate    # Windows: .venv\Scripts\Activate.ps1
   export ZEPHYR_BASE="$PWD/zephyr"
   west sdk install --version 1.0.1 -t arm-zephyr-eabi
   ```

   This command does not check the download against the alp-sdk pin;
   `tan bootstrap` does. On a minimal Linux host the manual command also
   needs `file` on PATH (Debian/Ubuntu: `sudo apt-get install -y file`);
   without it the SDK's own host-tools step fails with "Host tools installation failed" and names nothing. alp-sdk's `metadata/bootstrap.json`
   (`manualInstallHints.posix.note[2]`) calls a missing `file` "WARN-only, not
   a bootstrap.sh prerequisite", and both statements are true: that note is
   written for the `--no-hosttools` invocation in its own `note[0]`, which
   never runs the host-tools step. The command above installs host tools, so
   it needs `file`. Add `--no-hosttools` and it does not.

   Those two paths are the Quickstart's own layout -- an empty starting
   directory and no `--workspace`, so the west topdir is the current
   directory. **Do not hand-adjust them for a different layout: ask `tan`.**
   `tan bootstrap` prints the activate and `ZEPHYR_BASE` lines for the
   workspace it actually created, and `tan bootstrap --print-env` reprints
   them at any time, on stdout so the block can be redirected into a file.
   Note that the venv-activation line it emits is a **comment**: sourcing
   that output sets `ZEPHYR_BASE` and `ZEPHYR_TOOLCHAIN_VARIANT` but does
   NOT activate the venv, so run the `source ...` line yourself as well.
   Reach for it if you passed `--workspace <path>`, whose venv is
   `<path>/.venv` and Zephyr `<path>/zephyr`, or if `bootstrap` relocated
   the checkout into `alp-workspace/` because the starting directory held
   something besides the checkout, whose venv is then `alp-workspace/.venv`.
   `tan build` and `tan doctor` always use the resolved west workspace's
   `zephyr/`; an `env ZEPHYR_BASE=<other tree>` override is **ignored**. When
   it names a different tree they say so (`build.zephyr-base-ignored`, info;
   the `zephyrBase` doctor check). To build against another tree, run `tan`
   from that workspace. Before it builds, `tan build` also compares that
   `zephyr/VERSION` with the Zephyr the SDK's `west.yml` pins: any
   difference in `MAJOR.MINOR.PATCH`, a patch level included, refuses the
   build (`build.zephyr-version-mismatch`, naming both versions; run
   `tan bootstrap`). It is the same check `tan doctor` reports as
   `zephyrVersion`.
3. `init` creates a Zephyr application and pins the SDK checkout in
   `.alp/sdk-path`.
4. `validate` checks `board.yaml` and related metadata.
5. `build` plans, materialises, and builds every core slice.
6. `size` reports firmware use against the SoM memory budget.
7. `run --flash` builds and then runs or programs the selected target. On a
   hardware target (a native_sim/host target always just runs), `--flash`
   alone only *previews* the write: every slice comes back `planned`, nothing
   reaches the device, and the run exits non-zero naming the remedy. Add
   `--confirm` (as above) to actually arm the write, or set
   `ALP_FLASH_FORCE=1` in the environment, or `flash_args.confirm: true` in
   the manifest -- the same three-way gate `tan flash --confirm` already has.
   This is deliberate, not a bug: a fresh checkout must not silently
   reprogram an attached module. On an Alif Flow D slice (`alif_mram_jlink`,
   the AEN MRAM path) tan asks before a write that can stop another program on
   the board from starting. `--atoc-unqueryable` says yes in advance: a run
   without a terminal needs it then, and every chip other than the Ensemble E8
   always does. A Flow A slice
   (`zephyr_west_flash` on the `alif_flash` runner, over the SE-UART) is
   checked by the runner itself, which refuses to delist a resident entry;
   `--replace-atoc` overrides that check, and is never the same flag -- see
   [SETOOLS setup](setools.md).

Run `tan doctor` if setup or toolchain discovery fails; its `toolchain` check
reports stamp-vs-pin for the resolved project (a version-skewed or
never-verified install is a `fail` naming `tan bootstrap`, never a silent
"looks present"), and its `zephyrSdk` check answers the broader "does any
toolchain exist on this host at all" question, unconditionally. Its
`llvmToolchain` row covers the opt-in LLVM toolchain: "not installed (on
demand)" is a pass, an install shows its clang and ld.lld versions, and a
stamp for another pin or host, a failed install probe, or a tree missing
clang, ld.lld or `lib/clang-runtimes` warns with `doctor.llvm-toolchain` and
names `tan bootstrap --toolchain llvm`. `tan doctor
--fix` installs missing prerequisites, but only at a real, interactive
terminal -- it is a no-op (exit 4) under a pipe, a redirect, or CI, so it is
not a scripted-onboarding remedy. It never spawns `sudo` itself: it runs a
prerequisite's manifest install command directly when already root, and
otherwise prints the exact command to run by hand.

If you do not want the west workspace next to the SDK checkout, choose it
explicitly:

```sh
tan bootstrap --sdk-root ./alp-sdk --workspace /path/to/alp-workspace
```

`--workspace` does not simply relocate where the workspace metadata is
written: the west topdir is always the checkout's parent, so this **moves**
the `alp-sdk` checkout itself to `/path/to/alp-workspace/alp-sdk` and updates
the machine-global `~/.alp/sdk-default` pointer to it. If that pointer
already names a different SDK, `bootstrap` first saves the old file as a
new `~/.alp/sdk-default.<UTC time>.bak` and warns
`bootstrap.global-default-replaced`, naming the backup. Under `--no-west`
(which still moves the checkout) it keeps an old pointer that names a working
alp-sdk and warns `bootstrap.global-default-kept` instead; a pointer it cannot
read is always kept (tan-cli#1645). Backups accumulate, one per replace, and
any you no longer need can be deleted. Run this before
anything else that references `--sdk-root ./alp-sdk` by its old path, or
those calls stop resolving; if a project's `.alp/sdk-path` already pins the
old location, re-run `tan init`/`tan bootstrap` from that project after the
move.

