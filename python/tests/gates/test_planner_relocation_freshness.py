# SPDX-License-Identifier: Apache-2.0
"""Staleness gate: catch `tan/planner/**` falling behind alp-sdk's
`scripts/alp_orchestrate/**` a second time.

`tan/planner/` is alp-sdk's `scripts/alp_orchestrate/` relocated. The first
relocation was cut from a branch 19 commits behind alp-sdk main, so the port
carried an OLDER shape than the SDK actually ships (five modules had moved
upstream in that window: `__init__.py`, `loader.py`, `manifest.py`,
`models.py`, and the then-brand-new `sdk_compat.py`). Every parity number the
port produced before that fix compared tan against its own stale copy of the
oracle, proving self-consistency, not fidelity.

This gate is the guard against that happening silently again. It pins the
SHA-256 of every upstream `scripts/alp_orchestrate/*.py` file this port was
last audited against -- `PINNED_SDK_COMMIT` below names it, and is the only
place that commit is written down. When `ALP_SDK_ROOT` is bound, the gate re-hashes the SAME
files out of the bound checkout; a mismatch means the SDK moved and this port
has NOT been re-audited against the new shape -- the fix is to diff the
changed file(s), port the behavioural delta into `tan/planner/`, and update
`PINNED_HASHES` (and `PINNED_SDK_COMMIT`) to match, the same way this gate's
own history was produced.

This is deliberately a content hash, not a byte-identical port comparison:
`tan/planner/paths.py` and a few import lines legitimately differ from their
alp-sdk counterparts for relocation reasons (a path that became a bound SDK
root, an import that changed shape) and always will -- see each file's own
"RELOCATED" docstring. What must NOT drift unnoticed is the upstream side of
that comparison: if `scripts/alp_orchestrate/loader.py` changes again, this
gate fails even though nothing in `tan` changed, because the fact this port depends on -- "this is what alp-sdk's loader.py did as of
the last audit" -- is no longer true.

Without `ALP_SDK_ROOT` there is no oracle to compare against, so the gate
SKIPS -- visibly, naming the missing env var, never a silent pass.

The root is resolved through `tests.conftest.sdk_root()` AT MODULE IMPORT
TIME, and that is load-bearing, not style. This gate used to read
`os.environ["ALP_SDK_ROOT"]` from inside the test body -- where the autouse
`_scrub_sdk_discovery_env` fixture has already deleted it -- so it skipped on
EVERY run, including runs with the variable exported. It had therefore never
once compared a hash, which is how the fork drifted eleven alp-sdk commits
without a word (tan-cli#275). A gate that cannot fail is not a gate.

tan-cli#279: PINNED_HASHES only ever looks inside `scripts/alp_orchestrate/`,
so a HAND-PORT of some OTHER alp-sdk file is invisible to it by construction --
`git log <pinned>..<new> -- scripts/alp_orchestrate` comes back empty and
reassuring while such a file drifts. `zephyr_board.py`
(`scripts/gen_zephyr_board.py`) and `project_loader.py`
(`scripts/alp_project_loader.py`) both did, and both shipped real defects
before anything noticed (a missing `CONFIG_USE_DT_CODE_PARTITION=y`, and an
unaudited unknown-`hw_rev` path). `HAND_PORT_HASHES` below closes that for the
ten known hand-ports; `test_every_planner_module_is_tracked_or_declared_exempt`
closes it for the CLASS, by asserting every `.py` file under `tan/planner/`
is named in one of PINNED_HASHES, HAND_PORT_SOURCES, or
EXEMPT_FROM_RELOCATION_TRACKING, so a future hand-port with none of the three
has nowhere to hide.

tan-cli#296: PINNED_HASHES and HAND_PORT_HASHES are two audits of two
different things, pinned at two different alp-sdk commits (PINNED_SDK_COMMIT
and HAND_PORT_PINNED_SDK_COMMIT). For a while `parity.yml` bound a single
alp-sdk checkout and pointed both tests at it, so the hand-port test was
silently measured against PINNED_SDK_COMMIT's tree -- a plan-shape-parity
commit, not the one HAND_PORT_HASHES was actually audited against -- and its
failures reported drift that was really just the wrong oracle. Per
`docs/ROADMAP.md`'s Standing Rule ("a frozen tree is measured at its own
freeze vendor point; a shipped Python surface is measured at PINNED_SDK_TAG"),
two audits with two pins need two checkouts. `test_hand_ported_planner_
modules_match_their_pinned_sdk_source` now reads its own root from
`ALP_SDK_HAND_PORT_ROOT`, never `ALP_SDK_ROOT`/`ALP_SDK_PARITY_ROOT` (which
stay the relocated-planner test's root, pinned at PINNED_SDK_COMMIT).

WHEN THIS GATE FAILS, SOMETHING HAS PROBABLY ALREADY PROPOSED THE FIX.
`python/scripts/planner_resync.py` + `.github/workflows/planner-resync.yml`
(alp-sdk#855, ADR-0020's cross-repo remediation) turn a red run here into a PR
against `dev` on the branch `auto/planner-resync`: look there before re-typing
an upstream delta by hand. It fires on alp-sdk's existing
`alp-sdk-planner-change` `repository_dispatch` and, as a backstop that needs no
alp-sdk credential and no path filter to be right, on a daily cron. Locally:

    python python/scripts/planner_resync.py --sdk-root <alp-sdk> --to origin/dev

(dry run; add `--apply` to write). What it will and will not do, because the
three tables below are NOT one thing:

  * PINNED_HASHES is 3-WAY MERGED, not copied. `tan/planner/` is not the
    verbatim mirror it is sometimes called: measured at `7d58ef32`, 16 of the
    20 relocated modules differ from their upstream counterpart, by 2 lines
    (`__init__.py`) to 329 (`kconfig_symbols.py`) -- only the UPSTREAM side of
    this comparison is pinned, and the tan side carries real adaptations. So
    the tool merges `base = upstream@PINNED_SDK_COMMIT`, `theirs =
    upstream@<new>`, `ours = tan/planner/<f>`. A conflict writes nothing and
    blocks PINNED_SDK_COMMIT.
  * HAND_PORT_HASHES is FLAGGED, never merged. These counterparts are
    restructured, renamed, split (`alp_project_loader.py` -> TWO tan modules)
    or inlined (`sentinels.py`), so there is no base/ours/theirs triple a merge
    could be correct over. The tool attaches the upstream diff and stops; it
    does not move HAND_PORT_PINNED_SDK_COMMIT, so this test stays red until a
    human ports it. That is the intended state, not a bug in the automation.
  * STRICT_LOADERS_PINNED_SDK_COMMIT is checked and NEVER moved automatically
    -- it pins a hand-port, so a human ports `scripts/strict_loaders.py` and
    moves it with STRICT_LOADERS_HASH (see that block below; the open gap it
    once recorded was closed by tan-cli#582).

The automation does not weaken any of this. It proposes; it never merges, and
a re-sync it could only partly apply opens a PR that says so and fails its own
job rather than a green one that quietly dropped a file.

Like that test, a missing `ALP_SDK_HAND_PORT_ROOT` SKIPS rather than fails --
a run that never bound this root (ci.yml's `python` job, a local `pytest
tests/`, a contributor's checkout) is not set up to do this audit, not
broken, and must not go red for it. tan-cli#308 first made this branch
`pytest.fail` instead, on the reasoning that an invisible skip is how #275
drifted eleven commits unnoticed -- and that took ci.yml's `python` job down
with it, since it runs the whole suite with neither root bound. The
enforcement #308 wanted belongs where the root IS actually bound:
`parity.yml`'s seam1 job, the one place both roots are ever set, asserts BY
NODE ID that neither freshness test skipped there (see that job's
`python/tests/gates` step) -- so a skip in the job meant to run the audit is
still a hard CI failure, and this branch can go back to skipping everywhere
else without reopening #275.
"""

from __future__ import annotations

import hashlib
import os
import pathlib

import pytest

from tests.conftest import sdk_root

#: alp-sdk commit this port was last audited against. Bumped from
#: `f4d87a1f` by the tan-cli #485 re-sync (#320 recurred: the #320 pin bump
#: held two days before alp-sdk landed two more contract-surface commits).
#: This bump carries alp-sdk #1169 (`_DRIVER_STATUS_SUFFIX` -- a
#: `<x>_driver_status` on_module field is a maturity tier, never a chip
#: slug; without the filter the literal string "none" reached
#: `CONFIG_ALP_SDK_CHIP_NONE=y`, an undeclared Kconfig symbol that aborted
#: Zephyr's CMake configure on every V2N-family SKU) and #1088 (`kind:
#: rpmsg` refuses `cacheable: true` -- `<alp/rpc.h>` has no
#: cache-maintenance implementation -- plus the companion
#: `_emit_cross_core_shmem_cache` widening to `entry.kind in ("raw_shmem",
#: "rpmsg")`) into `tan/planner/`. Also carries alp-sdk #1069's `carveout:
#: false` memory_map exclusion (`carveout.py`, already ported ahead of this
#: bump) and doc-only wording drift in `buildplan.py`/`orchestrator.py`
#: (alp-sdk #1214, no behavioural delta).
#:
#: `53557a60` -> `f30f4d4b` (tan-cli#543/#531, the audited bump #485 deferred
#: -- "`validate.py` ... stays for its own audited bump"; this is it). SIX
#: upstream commits, each classified by reading its diff rather than its
#: subject line, and every behavioural one ported into `tan/planner/`:
#:
#:   - `bc73b66c` (#1241) BEHAVIOURAL, and the live red: `_chip_has_driver`
#:     + the `som_chips = {s for s in som_chips if _chip_has_driver(s)}`
#:     filter in `kconfig.py`. `ethernet_phy: dp83825` made an undriven chip
#:     reachable from `on_module:` for the first time, so tan emitted
#:     `CONFIG_ALP_SDK_CHIP_DP83825=y` -- a symbol declared nowhere, since
#:     every `zephyr/kconfigs/chips.kconfig` entry reads "Compile
#:     chips/<part>/<part>.c" and there is no `chips/dp83825/`. This is what
#:     reddened `parity` on eight consecutive dispatch runs. Driver presence
#:     is checked ON DISK against the BOUND SDK root (`paths.REPO`), not read
#:     off `driver_status:`, exactly as upstream.
#:   - `66275c08` (#1331) BEHAVIOURAL: `partition.py`'s storage-region bounds
#:     check -- `_reserved_spans` + `_first_free`, the SoM's own `memory_map:`
#:     regions seeded into the overlap set, the bump allocator advancing PAST
#:     them, and a WARNING when the device origin cannot be derived+verified.
#:     Fixes a silent-corruption default (a littlefs mount resolving onto
#:     MCUboot at offset 0 of `mram_main`, `status` clean). tan-cli#545.
#:   - `5146f70d` (#1278) BEHAVIOURAL: `_slice_config_artefact` no longer
#:     returns `("cmake-args.txt", ...)` for a baremetal slice. The artefact
#:     was materialised and consumed by nothing; alp-sdk's own commit message
#:     names THIS repo as the half that still wrote it (tan-cli#492), so the
#:     removal had to land here or `--emit build-plan` parity stays red on
#:     every baremetal slice. `_slice_cmake_args` itself is untouched and
#:     still serves `tan generate --target cmake-args`.
#:   - `3e32ba1e` (#1228) DOC-ONLY *within this surface*: the whole
#:     `alp_orchestrate` delta is six lines inside `_emit_inference`'s
#:     DOCSTRING, naming `ETHOS_U_VARIANT_{U55,U65,U85}` /
#:     `TFLM_KERNEL_{NEON,HELIUM,REF}`. Verified rather than inherited: the
#:     emitting code already wrote those spellings (`kconfig.py:1083`,
#:     `:1038-1049`), so no emitted byte moves. Ported anyway to keep the
#:     mirror diffable.
#:   - `89b8112f` (#1267) NO BEHAVIOURAL DELTA, but NOT doc-only despite the
#:     `docs(accuracy)` subject -- it MOVES `_BLOCK_SLUGS` from `kconfig.py`
#:     to `slugs.py` (same frozenset, same single consumer). The move is
#:     ported so the two files stay diffable against upstream.
#:   - `f7c69cea` (#1223) BEHAVIOURAL ON BOTH FILES, again despite a
#:     `docs(accuracy)` subject -- `docs(...)` in a subject is not proof, and
#:     this is the commit that proves it. `loader.py` DROPS the legacy
#:     `raw: true` -> `fs: raw` normalisation (measured: the current
#:     `board.schema.json` declares no `raw` property and sets
#:     `additionalProperties: false` on storage items, so such a board is now
#:     rejected at validation instead). `validate.py` replaces the
#:     hand-listed `_CURATED_LIBRARIES` frozenset with
#:     `_curated_library_names(METADATA_ROOT)`, derived from
#:     `metadata/libraries/*.yaml` + `library-aliases-v1.json` -- the same
#:     reachability rule alp-sdk's `check_library_registry.py` cross-checks,
#:     so the two can no longer drift (9 curated libraries were silently
#:     missing from the old list).
#:
#: `f30f4d4b` -> `ccd34f06` (tan-cli#552/#553/#554/#555/#557/#558/#559/#562/
#: #563). THREE upstream commits touch `scripts/alp_orchestrate/` in this
#: range, all three BEHAVIOURAL, all three ported. Every one of the nine tan
#: issues they close was reproduced on `dev` and re-run after the port; none
#: was taken on the commit subject's word:
#:
#:   - `f6dcad09` (alp-sdk#1345) -> tan-cli#552/#553/#554. `carveout.py` gets
#:     `_endpoint_window` (`access_windows:`, the RZ/V2N CM33's 256 MiB DDR
#:     aperture -- a top-down allocation handed it `0x147f80000`, a 33-bit
#:     address that truncates BELOW the DDR base when cast to a pointer on
#:     the M33), `_first_free_down`, `placed_spans`, and a TWO-PASS placement
#:     that runs explicit `ipc[].address:` pins before the bump allocator so
#:     two channels can no longer resolve onto one physical address and both
#:     report `ok`. `partition.py` gets the same two-pass shape for
#:     `storage[].offset_kib:` -- in one pass a pin was only ever an obstacle
#:     for the siblings that sorted BEFORE it, so `offset_kib: 0` collided
#:     with an already-auto-allocated sibling and was dropped from
#:     `dts-partitions.dtsi` entirely.
#:   - `cf4ba601` (alp-sdk#1347) -> tan-cli#562/#563. `sdk_compat.py`'s
#:     family-table reader stops failing open: `_load_family_table` is RENAMED
#:     PUBLIC to `load_family_table` and now refuses four distinct
#:     present-but-unusable shapes (unreadable, unparseable, not a mapping, no
#:     `hw_revisions:` block) instead of answering `{}` -- which all three
#:     hw_rev gates read as "nothing to judge", so one tab-indented line
#:     disabled every one of them and emitted a wrong-hardware artefact at
#:     exit 0. `secure.py` stops hard-defaulting every SoM family to `mcuboot`
#:     (`_FAMILY_BOOT_METHOD_DEFAULTS`) and returns "" for a project with no
#:     Zephyr slice at all, so a Yocto-only V2N project with
#:     `boot.method: rsa3072` -- a value `validate.py` PERMITS for
#:     renesas-rzv2n -- no longer takes the whole build-plan emit down with
#:     sysbuild advice for a platform that never runs sysbuild.
#:   - `f01a2b94` (alp-sdk#1348) -> tan-cli#555/#557/#558/#559. `libraries.py`
#:     gains `scoped_names` + `_check_slice_requires` + `yocto_unwireable` so
#:     the core-scoped `libraries:` channel goes through the SAME ADR-0018
#:     layer as the project-wide one; `kconfig.py` gains `_split_server_url` /
#:     `_hawkbit_server_lines` (the URI was handed whole to
#:     `CONFIG_HAWKBIT_SERVER`, a DNS lookup that can never resolve, and
#:     `_PORT`/`_USE_TLS` were never emitted), `_hawkbit_poll_line` (the
#:     Kconfig symbol is MINUTES, board.yaml is SECONDS -- the schema's own
#:     1800 s default was emitted as 1800 minutes = 30 hours), and the
#:     `_LOG_MODULES` guard table behind a `_emit_diagnostics` that emits the
#:     CHOICE-symbol form `CONFIG_<MOD>_LOG_LEVEL_<LEVEL>=y` (the old int form
#:     was promptless and could not build for ANY key).
#:
#: `ccd34f06` -> `7d58ef32` (tan-cli#493/#591). Three upstream commits are in
#: this range and only two touch a tracked file:
#:   - `e85ba808` (alp-sdk#1246, `metadata/libraries/**` pin repairs) -- no
#:     `scripts/` file at all.
#:   - `a712a275` (alp-sdk#1344) -> `__init__.py`, `buildplan.py`,
#:     `orchestrator.py`. An `os: baremetal` slice planned one
#:     `cmake -S <app> -B <buildDir>` step, which only CONFIGURES: the PLANNER
#:     half is re-synced here (a `postCommands` step per baremetal slice, the
#:     configure's `-B` relative to its own cwd, the `-DALP_*` settings in
#:     both shapes CMake accepts, and `alp-baremetal.cmake` as the baremetal
#:     `_slice_config_artefact`). It had to move: `7d58ef32` is its child, and
#:     `metadata/socs/alif/ensemble/e8.json`'s new `zephyr_peripherals_dtsi`
#:     (which the re-synced `zephyr_board.py` REQUIRES) exists only in trees
#:     that also contain `a712a275`, so the emit-parity oracle cannot be
#:     pinned between the two. The CONSUMER half landed separately, in
#:     tan-cli#550/#551: `tan.core.build_plan` now parses `postCommands` and
#:     `tan.commands.build.execute` runs them, so a baremetal slice builds and
#:     an empty `artifacts.outputDir` is refused rather than reported `ok`.
#:     That is a `tan/core/` + `tan/commands/` change; the freshness hashes
#:     below still say nothing about it either way.
#:   - `7d58ef32` (alp-sdk#1352) -> `scripts/gen_zephyr_board.py` only, a
#:     HAND_PORT file; see HAND_PORT_PINNED_SDK_COMMIT below.
#: Every other file in both tables is byte-identical between `ccd34f06` and
#: `7d58ef32` -- re-hashed one by one, not assumed -- so this bump re-freezes
#: nothing unaudited.
#:
#: `7d58ef32` -> `1a9f753c` (tan-cli#657/#661/#662, unblocking all three).
#: Three upstream commits touch `scripts/alp_orchestrate/` in this range, all
#: three BEHAVIOURAL, ported into the four files this bump moves (`loader.py`,
#: `manifest.py`, `models.py`, `orchestrator.py`; the other 16 tracked modules
#: re-hashed byte-identical, not assumed):
#:
#:   - `c3de155a` (alp-sdk#1362) the read-only SW-DP IDR (DPIDR) wrong-board
#:     preflight. `loader.py` splits `_resolve_jlink_flash_device`'s variant
#:     match out into its own `_resolve_variant_debug` (so a future `debug:`
#:     fact cannot resolve against a different variant than its siblings),
#:     adds `_resolve_flow_d_preflight` (`expect_dpidr` +
#:     `jlink_device[core_id]`, both-or-neither, never one of the two) and
#:     `_enforce_flow_d_preflight_pair` (refuses a Flow-D-armed slice whose
#:     variant publishes `expect_dpidr` with no matching `jlink_device` for
#:     that core -- an unarmed guard is recoverable, a guard silently
#:     dropped is not). `models.Slice` gains `expect_dpidr`/`jlink_device`.
#:     `orchestrator._slice_flash_recipe` emits both into `flash_args` as
#:     one inseparable pair (a downstream flasher refuses a half-armed one).
#:     tan's consumer side (`tan.core.flash_plan.validate_flow_d_preflight_
#:     args`, `tan flash`'s `swd_probe`/Flow D arms) already read this shape
#:     -- landed ahead of the planner re-pin, per tan-cli#661/#662.
#:   - `496e32ad` (alp-sdk#1364) the helper_mcu three-axis projection.
#:     `manifest._helper_mcus` stops treating `update_channel` as mutually
#:     exclusive with `flash_method`/`flash_args`: a helper (the GD32 bridge)
#:     can declare an OTA channel for normal field updates AND a
#:     `flash_policy: recovery_only` swd_probe method for a bricked board,
#:     and dropping the flash keys because a channel exists would delete
#:     that recovery path from the manifest instead of letting `tan flash`
#:     decline it on `flash_policy`. Every declared key
#:     (`firmware_path`/`flash_method`/`flash_args`/`flash_policy`/
#:     `update_channel`) is now projected independently. tan's consumer side
#:     (`tan.core.flash_plan`'s `HelperMcu.flash_policy` field, `flash_cmd.py`'s
#:     recovery-only gate) already reads `flash_policy` -- landed ahead of
#:     this re-pin, per tan-cli#611.
#:   - `1a9f753c` (alp-sdk#1374) `flash_args.slot0_load_address` (tan-cli#353):
#:     the AEN MRAM slot0-XIP load address Flow D's auto-sign-via-SETOOLS
#:     path needs, which alp-sdk never emitted before this. `loader.py` adds
#:     `_resolve_slot0_load_address` (sourced from the SoM preset's
#:     `memory_map:`, NOT the SoC JSON -- this is SDK/module build policy,
#:     not a silicon fact; reuses `zephyr_board.py`'s own
#:     `_aen_role_slot0_map` via a LAZY import -- `zephyr_board.py` imports
#:     `_load_yaml` from `loader.py` at module scope, so a module-level
#:     import back would be circular) and
#:     `_enforce_slot0_disjoint_across_roles` (refuses a dual-M55 AEN SoM
#:     whose `m55_he`/`m55_hp` slices resolve to the SAME address -- not
#:     reachable today, kept as a guard against re-introducing #1069's
#:     HE/HP MRAM collision). `models.Slice` gains `slot0_load_address`;
#:     `orchestrator._slice_flash_recipe` emits it into `flash_args`. tan's
#:     consumer side (`tan.core.flash_plan`'s `slot0_load_address` handling,
#:     `plan_alif_mram_jlink`) already reads this key -- landed ahead of
#:     this re-pin, per tan-cli#657.
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` moves to the same commit in this same
#: change (see that pin's own comment) -- re-hashed, not a bare bump: all
#: ten `HAND_PORT_HASHES` source files are byte-identical between `7d58ef32`
#: and `1a9f753c`, so nothing is re-frozen past an unaudited delta.
#: `STRICT_LOADERS_PINNED_SDK_COMMIT` does NOT move -- it names the alp-sdk
#: commit that INTRODUCED `strict_loaders.py`'s known read-escape gap (see
#: that pin's own comment), not merely "the last audit point"; moving it
#: would erase that meaning even though `scripts/strict_loaders.py` is also
#: byte-identical between `26b0040e` and `1a9f753c` (re-hashed, confirmed).
#:
#: `a3173305` -> `d00dbdc1` (tan-cli#560), BEHAVIOURAL: alp-sdk#1360/#1401.
#: `_slice_artifacts` in `buildplan.py` now reports a zephyr slice's six
#: `artifacts` paths (`elf`/`map`/`bin`/`sizeReport`/`symbols`/
#: `compileCommands`) rooted at `<buildDir>/build/`, the tree `west build`
#: -- run with cwd=`<buildDir>` and no `-d` -- actually writes; the old
#: spelling named `<buildDir>/zephyr/zephyr.elf`, a file west never
#: creates. `orchestrator.py`'s change in the same alp-sdk commit is
#: comment-only (the `_slice_command` docstring no longer claims the
#: consumer "reconciles" the nesting -- it doesn't have to any more).
#: `tests/parity/seam1_field_diff.py`'s vendored twin gains the matching
#: `_NESTED_ARTIFACT_TAILS` allowance, keyed on the same six fields and the
#: same one-segment `build/` insertion, so the frozen 97ad481b oracle's
#: un-nested paths keep passing against a live emit at this pin.
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` moves to the same commit in this same
#: change (see that pin's own comment) -- re-hashed, not a bare bump: eight
#: of the ten `HAND_PORT_HASHES` source files are byte-identical between
#: `a3173305` and `d00dbdc1`; the two that moved (`scripts/gen_zephyr_
#: board.py`, `scripts/alp_template.py`) carry their own BEHAVIOURAL
#: deltas, ported into `zephyr_board.py` / `template.py` -- see that pin's
#: comment for the breakdown. `STRICT_LOADERS_PINNED_SDK_COMMIT` does NOT
#: move, same reasoning as above: `scripts/strict_loaders.py` does not
#: appear in the `a3173305..d00dbdc1` diff at all.
#:
#: WHY THIS PIN IS NOT ON `dev`, AND WHY IT STILL STOPS HERE (tan-cli#756
#: review). `88318e75` is the merge commit of alp-sdk#1454 and is reachable
#: from `origin/main` only -- `git merge-base --is-ancestor 88318e75
#: origin/dev` exits 1, because dev's merge queue SQUASHED the release
#: back-merge (`e9aea71b` has the single parent `b5fe22aa`), so main's
#: history never became an ancestor of dev. The comment on this line said
#: `origin/dev` and was simply wrong.
#:
#: The obvious repair is to pin `e9aea71b`, alp-sdk dev's tip, which is
#: byte-identical to `88318e75` across every `scripts/alp_orchestrate/`
#: file, all ten `HAND_PORT_HASHES` sources and `scripts/strict_loaders.py`.
#: It is NOT taken, and the reason is not the planner: `e9aea71b` is the
#: back-merge of the `v0.16.0-rc1` version bump, and the scaffold emit
#: interpolates the SDK's own version into the documentation links it
#: renders. Pinning it fails `seam1`'s scaffold byte-parity on SEVEN
#: vendored `README.md` files (measured: 7 FAIL / 2 PASS), and the only way
#: to make that gate green is to re-vendor them -- shipping customers
#: `https://github.com/alplabai/alp-sdk/blob/v0.16.0/docs/...` links while
#: alp-sdk's tag list holds `v0.15.0`, `v0.15.0-rc1` and `v0.16.0-rc1` and
#: no `v0.16.0` at all. Every one of those links 404s until that release is
#: cut.
#:
#: KNOWN COST, ACCEPTED DELIBERATELY: `parity.yml`'s `pin freshness (warn
#: only)` counts one contract-surface commit between here and live dev
#: (`e9aea71b` itself), so this lands emitting that warning. A warn-only
#: step that is right is still better than a green gate that ships dead
#: links, but it IS the "warning nobody reads" shape, so it carries a
#: retirement condition rather than an apology: when alp-sdk cuts `v0.16.0`,
#: move all four sites (`PINNED_SDK_COMMIT`, `HAND_PORT_PINNED_SDK_COMMIT`,
#: `parity.yml`'s `PINNED_SDK_TAG`, `ci.yml`'s `gates` SDK `ref:`) onto a
#: dev commit at or past the bump and RE-VENDOR the seven scaffold READMEs
#: in that same change. The three hash tables below need no re-audit when
#: that happens -- they already match `e9aea71b`.
#:
#: `88318e75` -> `94378a05` (tan-cli#846). The hold above is RETIRED, by the
#: other exit its own reasoning implies: it was never about `v0.16.0` being
#: cut, it was about the scaffold emit rendering a `blob/v0.16.0/` link that
#: 404s. alp-sdk#1535 (`94378a05`) makes `_docs_ref()` require the tag to
#: RESOLVE before pinning to it, so a checkout at the `v0.16.0` version bump
#: with no `v0.16.0` tag degrades to `main` instead. The seven scaffold
#: READMEs the hold named are re-vendored to `main` in this same change
#: (measured: `scaffold_byte_parity.py --sdk <94378a05>` 9/9 PASS, rc 0
#: after; 7 FAIL / 2 PASS before), and `parity.yml`'s `PINNED_SDK_TAG` plus
#: `ci.yml`'s `sdk_parity` `ref:` move with it.
#:
#: NOT a behavioural re-pin for THIS table: `scripts/alp_orchestrate/**` and
#: `scripts/strict_loaders.py` are byte-identical across `88318e75..
#: 94378a05` (`git diff --stat` over both paths is empty), so every
#: `PINNED_HASHES` and `STRICT_LOADERS_HASH` entry below is unchanged and
#: nothing unaudited is re-frozen by moving this line. The whole alp-sdk
#: delta in that range is `scripts/alp_cli/doctor.py`,
#: `scripts/alp_template.py`, `scripts/bootstrap.{sh,ps1}`,
#: `scripts/check_bootstrap_manifest.py` and
#: `scripts/west_commands/alp_emit.py` -- all `HAND_PORT_HASHES` territory,
#: which is why `HAND_PORT_PINNED_SDK_COMMIT` stays at `88318e75` and does
#: NOT move with this pin. See that pin's own comment.
#:
#: `94378a05` -> `ac38a069` (tan-cli#868). A BEHAVIOURAL re-pin, and the first
#: one here that is: ten of the twenty-one entries below move, and every one
#: of them moved because a delta was PORTED into `tan/planner/`, not because a
#: hash was refreshed. The range holds four alp-sdk commits touching
#: `scripts/alp_orchestrate/` -- `522ea320` (#1482), `85b6b905` (#1485),
#: `064fc17b` (#1484) and `54f67c7e` (#1602, carrying #1556) -- and they land
#: as three ports:
#:
#:   * alp-sdk#1485 (every resolver reads the PROJECT's metadata root, not the
#:     module-level constant) was already fixed independently in tan as
#:     tan-cli#573, so only the residue moved: `libraries.py`'s nine
#:     `= METADATA_ROOT` defaults became required parameters, `kconfig.py`'s
#:     `_per_core_library_kconfig` / `_emit_subsystems` / library-layer calls
#:     now pass `project.effective_metadata_root()`, `slugs.peripheral_kconfig`
#:     lost its import-time module constant and took the root as an argument
#:     (with #1545's validation), and `loader._validate_topology_cores` threads
#:     the root down to `_enforce_loader_rules`.
#:   * alp-sdk#1484 + #1556 (a `carveout: false` region is not a flash device;
#:     a defaulted `dt_label` may not reach `status: ok`) had NO tan-side
#:     equivalent and was ported wholesale into `partition.py`.
#:   * alp-sdk#1487's chip -> subsystem entries. This one is not in the range
#:     at all -- it is `HAND_PORT_HASHES` territory
#:     (`scripts/alp_project_emit/__init__.py`), pinned at the older
#:     `HAND_PORT_PINNED_SDK_COMMIT`, which is exactly why nothing here caught
#:     it: tan's `_CHIP_SUBSYSTEMS` was missing ten SoM-intrinsic chips and
#:     `gd32g553` -> `("SPI", "I2C")`, so tan emitted no `CONFIG_SPI=y` on any
#:     GD32-bearing SoM and alp-sdk did. That single line is what the
#:     dispatched parity suite reported as `--emit build-plan differs -- line
#:     24` on 57 boards. `tests/planner/test_chip_subsystem_table_tracks_alp_
#:     sdk.py` now compares that table against the bound checkout directly, so
#:     the next such addition fails by NAME here rather than as a byte-diff in
#:     a build-plan blob.
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` deliberately does NOT move with this pin. The
#: other five hand-port sources in its own range (`gen_zephyr_board.py`,
#: `alp_project_loader.py`, `alp_template.py`, `alp_project_emit/__init__.py`
#: and `alp_project_emit/west_libs.py`) are NOT audited by this change --
#: `west_libs.py`'s #1485 threading was ported because tan's copy of
#: `_emit_west_libraries` would not otherwise compile against the new
#: `libraries.py` signature, and that is a consequence, not an audit. Moving
#: that pin would re-freeze four unaudited files. It stays red-capable, which
#: is the honest state.
#:
#: `ac38a069` -> `eb96112b` (tan-cli#891). The first move here that lands on a
#: RELEASED alp-sdk tag rather than a dev commit: `eb96112b` is the
#: `release/v0.16.0-merge` merge into `main`, and alp-sdk tagged it `v0.16.0`
#: the same day (2026-08-23). Not a planner audit at all -- it moved because
#: the vendored fixtures and the checkout this gate's sibling parity job
#: compares against have to name the SAME commit. `contract/fixtures/
#: toolchains/toolchains.json` was re-vendored against `v0.16.0` first
#: (tan-cli#888), which left `parity.yml`'s `seam1 -- plan-shape parity` job
#: failing: it still checked alp-sdk out at `ac38a069`, where `metadata/
#: toolchains.json` has the OLD shape -- alp-sdk#1603 (`e48cc993`) adds
#: `tier`/`licence` to every toolchain artifact, and that commit sits INSIDE
#: the `ac38a069..eb96112b` window. Re-measured every seam1 byte-comparison
#: against `eb96112b`, not just the one that surfaced the drift, because a
#: pin move is exactly the moment another vendored fixture can go stale
#: unnoticed:
#:
#:   * toolchain-lock: already re-vendored (tan-cli#888), PASS at 8168 bytes
#:     (was 6592) against `eb96112b` -- unchanged by this move.
#:   * kconfig-fixture: PASS, 814 bytes, byte-identical -- no re-vendor.
#:   * bootstrap: DIFFERED. alp-sdk#1605 (`44de2867`), also inside this
#:     window, adds a ~50-line `artifactProvenance` block (per-artifact
#:     `tier`/`source`/`sizeBytes`/`licence`) to `metadata/bootstrap.json`.
#:     Re-vendored `contract/fixtures/bootstrap/manifest.json`, 8643 -> 9772
#:     bytes; `bootstrap_manifest_parity.py --sdk <eb96112b>` now reports
#:     MATCH, and `test_bootstrap_command.py`'s field-for-field fallback
#:     comparison still passes (158 passed).
#:   * scaffold: 7 of 9 (template, sku) pairs FAILED on `README.md` content --
#:     NOT a code drift. `eb96112b` is itself tagged `v0.16.0`, so
#:     `alp_template.py`'s `_docs_ref()` (the alp-sdk#1535 guard: pin doc
#:     links to the release tag only once it RESOLVES, else fall back to
#:     `main`) now resolves the tag and renders `blob/v0.16.0/` links instead
#:     of `blob/main/` -- the first vendor point where that guard actually
#:     fires. Re-vendored all 7 READMEs (diagnostics x2, iot, minimal x2,
#:     sensor x2; edge-ai's pair was already unaffected and stayed PASS);
#:     `scaffold_byte_parity.py --sdk <eb96112b>` is 9/9 PASS, rc 0 after --
#:     measured against a checkout with tags fetched. The same commit
#:     without tags reproduces the 7 FAIL / 2 PASS split every time
#:     (`_tag_resolves()` reads LOCAL refs only, never the network); 9/9 is
#:     what a tagged clone measures, which is what `parity.yml`'s and
#:     `ci.yml`'s `clone alp-sdk` steps now always provide
#:     (`fetch-tags: true`, tan-cli#891).
#:
#: NOT a behavioural re-pin for THIS table: `scripts/alp_orchestrate/**` is
#: byte-identical across `ac38a069..eb96112b` (`git diff --stat` over that
#: path between the two commits is empty, checked directly against the
#: worktree), so every `PINNED_HASHES` entry below is unchanged and nothing
#: unaudited is re-frozen by this move.
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` and `STRICT_LOADERS_PINNED_SDK_COMMIT` do NOT
#: move with this pin -- neither audit's surface is what changed here
#: (toolchains.json and bootstrap.json are contract/vendored-fixture
#: territory, not `HAND_PORT_HASHES`/`STRICT_LOADERS_HASH` files), and moving
#: either would re-freeze unaudited hand-port sources for no reason tied to
#: this change. `HAND_PORT_PINNED_SDK_COMMIT`'s own trailing comment said
#: "alp-sdk origin/main" -- that is now stale on its face, not just unmoved:
#: alp-sdk's `main` advanced past `88318e75` with the `v0.16.0` release, and
#: `88318e75` is an ancestor of that tag (`git describe` there reads
#: `v0.15.0-88-g88318e75`; `git tag --contains` lists both `v0.16.0-rc1` and
#: `v0.16.0`). Corrected below to say what the commit actually is; the pin
#: value itself is unchanged.
#:
#: The second reason to move this pin (tan-cli#791) is met: alp-sdk#1470
#: merged on 2026-09-25, and the pin now carries `npu_toolchain.vela` and the
#: `metadata/npu_ops/**` tables. Two parts of ADR-0028 did not land with it:
#: `scripts/alp_model/` is still in alp-sdk, so two tests in
#: `tests/model/test_package.py` still skip, and `person_detect_int8.tflite`
#: was never added (tan-cli#1682).
#:
#: `eb96112b` -> `722320a1` (tan-cli#996, auditing `auto/planner-resync`'s
#: machine-proposed re-sync; the placeholder that used to sit here made no
#: claim about behaviour and is replaced below). ONE file in `PINNED_HASHES`
#: moved: `scripts/alp_orchestrate/buildplan.py`, by alp-sdk#964 (the 3-way
#: merge `planner_resync.py` already applied cleanly). COSMETIC, not
#: behavioural: the entire upstream diff is `_slice_toolchain`'s own
#: docstring gaining one clause ("...the SoM preset's `topology.<core>.
#: toolchain` default, or a project's `cores.<core>.toolchain` override
#: (issue #964)...") -- no code changed. The feature the docstring now
#: names was already load-bearing in `tan/planner/` before this bump:
#: `loader._resolve_topology_for_core` already merges a project's
#: `cores.<id>` block (which can carry its own `toolchain:`) over the SoM
#: preset's `topology.<id>` ("Per spec section 4.5: project's `cores.<id>`
#: overrides the SoM preset's `topology.<id>`"), so `Slice.toolchain` was
#: already resolving a per-project override the same way upstream's fix
#: describes -- the docstring is catching up to behaviour `tan/planner/`
#: already had, the same shape the `522ea320`/#1482 paragraph documents
#: for `gen_zephyr_board.py` below. The other twenty `PINNED_HASHES`
#: entries are unchanged in this range (only `buildplan.py` appears in
#: `git diff --stat eb96112b..722320a1 -- scripts/alp_orchestrate/`), so
#: nothing else is re-frozen past an unaudited delta.
#:
#: Upstream commits in range touching this table's files:
#:   - 722320a1 feat(scripts,metadata): --cores template selector and optional per-core toolchain (#1652, #964) (#1835)
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `722320a1` -> `f1b1c9df`
#: (tan-cli#1026, auditing `auto/planner-resync`'s machine proposal against a
#: real `f1b1c9df` checkout). Two upstream commits touch this table's files in
#: the range, both from `alp-sdk` on 2026-08-30/31:
#:
#:   - `ec8be8b9` feat(dts): give the E8 low-power bank, DMA2 event router and
#:     BOD a devicetree presence (#1858) -- touches `partition.py` ONLY, and
#:     only a devicetree-line citation inside `_has_real_dt_label`'s own
#:     docstring: `ensemble_e8_peripherals.dtsi:503` -> `:688`, because that
#:     commit inserted lines ahead of it in the dtsi. INERT: no code changed.
#:   - `b3775381` fix(hw_info): warn at boot when the compiled SoM revision
#:     disagrees with the module's EEPROM (#1862) -- touches `kconfig.py`
#:     ONLY, and IS behavioural: `_emit_som_caps` now appends
#:     `CONFIG_ALP_SDK_SOM_HW_REV="<hw_rev>"` to EVERY board's generated
#:     `alp.conf`, unconditionally -- not scoped to boards with an EEPROM
#:     wired, so E1M-NX9101 (no `on_module.eeprom` today) gets the symbol
#:     too, on the "harmless now, not silently dropped later" rationale the
#:     upstream commit message states. The Kconfig symbol is declared by
#:     this SAME commit (`zephyr/kconfigs/core.kconfig:84`), so every
#:     alp-sdk checkout new enough to resolve the `PINNED_SDK_COMMIT` pin
#:     above also declares the symbol -- no undefined-Kconfig-symbol risk.
#:     `tan/planner/kconfig.py`'s merged hunk is byte-identical to the
#:     upstream diff.
#:
#: MEASURED, not assumed: this line moves emitted bytes, on every board.
#: `python/tests/parity/test_planner_emit_parity.py`, serial, bound to the
#: NEW pin `f1b1c9df`: 761 passed / 8 skipped / 0 failed -- tan's planner is
#: byte-equal to upstream's new output. The SAME suite bound to the OLD pin
#: `722320a1` (tan's already-ported new line vs. upstream's pre-move output):
#: 393 failed / 368 passed / 8 skipped, every failure the same one inserted
#: `CONFIG_ALP_SDK_SOM_HW_REV` line. The frozen oracle fixture
#: (`python/tests/fixtures/planner_oracle/`) was re-captured against
#: `f1b1c9df` in this same change for the identical reason -- see
#: `PROVENANCE.txt` there and `PINNED_PLANNER_ORACLE_SDK_REF` below.
#:
#: The other twenty `PINNED_HASHES` entries are unchanged in this range (only
#: `kconfig.py` and `partition.py` appear in
#: `git diff --stat 722320a1..f1b1c9df -- scripts/alp_orchestrate/`), so
#: nothing else is re-frozen past an unaudited delta.
#:
#:   scripts/alp_orchestrate/kconfig.py: merged (behavioural -- see above)
#:   scripts/alp_orchestrate/partition.py: merged (inert -- citation only)
#:
#: Upstream commits in range touching this table's files:
#:   - b3775381 fix(hw_info): warn at boot when the compiled SoM revision disagrees with the module's EEPROM (#1862)
#:   - ec8be8b9 feat(dts): give the E8 low-power bank, DMA2 event router and BOD a devicetree presence (#1858)
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `f1b1c9df` -> `0914da38`
#: (tan-cli#1103, auditing `auto/planner-resync`'s machine proposal, PR #1103,
#: against a real `0914da38` checkout). Three upstream commits touch this
#: table's files in the range:
#:
#:   - `1d695037` fix(orchestrate): refuse an app-less baremetal core at
#:     validate, not at build (#1897) -- touches `validate.py` ONLY, and IS
#:     behavioural: `_enforce_loader_rules`'s `os: baremetal` arm now refuses
#:     a slice whose (inherited or explicit) `app:` is one of the two stock
#:     tokens (`alp-stock-shim`/`alp-image-edge`) instead of letting it
#:     reach the executor as a real, wrong-target build command. Applied
#:     cleanly on the tan side too (+48/-0, same shape); the extracted
#:     `_enforce_baremetal_app_rule` sibling (split for the 50-line
#:     function-count budget, tan-cli#1103) and
#:     `tests/planner/test_baremetal_plan_emit_coverage.py`'s new
#:     `test_a_baremetal_core_carrying_a_stock_token_is_refused_not_built`
#:     port the upstream `tests/scripts/test_orchestrate_baremetal_slice.py`
#:     coverage this commit shipped alongside itself.
#:   - `f5c7ff5b` fix(orchestrate): an unresolved cores[].type yields
#:     unresolved, not a crash and not a guess (#1852) (#1888) -- touches
#:     `kconfig.py` + `topology.py`. This is alp-sdk BACK-PORTING tan's own
#:     fix: the diff's own comments cite `tan-cli#914`/`#957`/`#962` by
#:     name. Confirmed, not assumed -- all five upstream `isinstance`-guard
#:     sites already have a behaviourally-equivalent guard on the tan side,
#:     just relocated by tan-cli#870's `tan.core.os_class` extraction:
#:
#:       * `topology.py::_default_os_from_core_type` <->
#:         `tan.core.os_class.default_os_from_core_type` -- same
#:         `t = core_type.lower() if isinstance(core_type, str) else ""`.
#:       * `topology.py::_runtime_class` <->
#:         `tan.planner.topology._runtime_class` -- same idiom.
#:       * `topology.py::_allowed_os_for_core` <->
#:         `tan.core.os_class.allowed_os_for_core` -- same
#:         `if not isinstance(core_type, str) or not core_type: return []`.
#:       * `topology.py::core_os_topology`'s `soc_types` dict comprehension
#:         <-> `tan.planner.topology.core_os_topology`'s `soc_types` -- same
#:         `c["type"] if isinstance(c.get("type"), str) else ""`.
#:       * `kconfig.py::_emit_inference`'s `vec`/`ctype` <->
#:         `tan.planner.kconfig._emit_inference`'s `raw_vec`/`raw_type`
#:         locals -- same `isinstance` guard.
#:
#:     So this half of the diff is a 3-way MERGE CONFLICT, not a judgement
#:     call: `planner_resync.py` correctly refused to write either file
#:     (the lines upstream edited no longer live where upstream edits them,
#:     because tan refactored them out under #870), and nothing on the tan
#:     side needed to change -- the equivalence above IS the audit.
#:
#: MEASURED, not assumed: `python scripts/capture_planner_oracle.py --sdk
#: <checkout> --sdk-ref 0914da38ebbecac3c1546064dd506f7fafe0bfa7` produces a
#: ZERO-file diff against the existing `tests/fixtures/planner_oracle/`
#: fixture (99 boards, 693 emits, 1,129,537 bytes, unchanged) -- confirmed
#: by scanning every `examples/**/board.yaml` at both `f1b1c9df` and
#: `0914da38` for `os: baremetal`: zero hits at either ref, so #1897's new
#: refusal has nothing in the corpus to fire on, and #1888's guards change
#: no valid-input output. Only `PROVENANCE.txt`'s own `alp-sdk ref` line
#: moved.
#:
#: The other eighteen `PINNED_HASHES` entries are unchanged in this range
#: (only `kconfig.py`, `topology.py` and `validate.py` appear in
#: `git diff --stat f1b1c9df..0914da38 -- scripts/alp_orchestrate/`), so
#: nothing else is re-frozen past an unaudited delta.
#:
#:   scripts/alp_orchestrate/kconfig.py: 3-way conflict, resolved -- see above (inert for tan)
#:   scripts/alp_orchestrate/topology.py: 3-way conflict, resolved -- see above (inert for tan)
#:   scripts/alp_orchestrate/validate.py: merged (behavioural -- see above)
#:
#: Upstream commits in range touching this table's files:
#:   - 1d695037 fix(orchestrate): refuse an app-less baremetal core at validate, not at build (#1897)
#:   - f5c7ff5b fix(orchestrate): an unresolved cores[].type yields unresolved, not a crash and not a guess (#1852) (#1888)
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `0914da38` -> `ff27f179`
#: (tan-cli#1118, auditing `auto/planner-resync`'s machine proposal, which
#: opened as an ISSUE rather than a PR because its computed diff against
#: `python/` was EMPTY and its verdict was still `partial`).
#:
#: NOTHING IN THIS TABLE'S SURFACE MOVED, and that is verified rather than
#: taken from the tracker's summary line. Two independent measurements:
#:
#:   - `gh api repos/alplabai/alp-sdk/compare/0914da38...ff27f179`'s FULL
#:     changed-file list (79 paths across 12 commits) contains no path under
#:     `scripts/alp_orchestrate/` at all.
#:   - `test_relocated_planner_modules_match_the_pinned_sdk_audit` PASSES
#:     with `ALP_SDK_ROOT` bound to a real `ff27f179` checkout, against the
#:     UNCHANGED `PINNED_HASHES` literals below -- so all 21 entries re-hash
#:     identically at the new ref, and the module SET is unchanged too (that
#:     test pins the set as well as the contents). No literal in
#:     `PINNED_HASHES` is touched by this change.
#:
#: This pin therefore moves on the same "in lockstep, so a later diff shows
#: it staying current rather than falling behind for no stated reason" rule
#: `HAND_PORT_PINNED_SDK_COMMIT` records for its own no-op ranges below. The
#: ONE thing that did move in this range is a hand-port source
#: (`scripts/alp_template.py`) -- audited at that pin, not this one.
#:
#: ALL FIVE REFS MOVE IN THIS ONE CHANGE, which is what the repo's only
#: worked precedent for this situation does. `parity.yml`'s
#: `PINNED_SDK_TAG` and `PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s
#: `sdk_parity` checkout `ref:`, and this file's two pins all land at
#: `ff27f179` together, alongside the re-vendored
#: `python/tan/templates/vendored/` tree.
#:
#: A first cut of this change moved only the two pins here and filed the
#: other three as a follow-up. That was wrong, and MEASURED wrong rather
#: than argued wrong: `tests/parity/test_planner_emit_parity.py::
#: test_the_scaffold_mode_agrees_on_stdout_through_argv` byte-compares
#: tan's `--emit scaffold` stdout against the BOUND SDK's own, and
#: `parity.yml`'s `python-tests-shard` binds `ALP_SDK_ROOT` to
#: `PINNED_SDK_TAG` on every leg. With the port landed and the tag left at
#: `0914da38` that node was `3 failed, 1 passed` (`peripheral`, `sensor`,
#: `edge-ai` -- tan correctly AHEAD of the tag), which reddened all three
#: `python -- pytest across python/` required contexts. The follow-up PR
#: would have been equally red on its own (`dev`'s `template.py` against an
#: `ff27f179` root fails the same three), and `dev`'s merge-queue ruleset is
#: `max_entries_to_build: 1`, so the two could never have been evaluated
#: together. Split here means deadlock; the rule is simply that a
#: BEHAVIOURAL planner port moves the parity tag with it.
#:
#: The precedent, corrected: an earlier revision of this comment cited
#: "#996/#1001" as a comparable two-PR split. It is not. tan-cli#996 was
#: CLOSED UNMERGED ("Superseded by #1001") and tan-cli#1001 landed the port,
#: BOTH audit pins, `PINNED_SDK_TAG`, `PINNED_PLANNER_ORACLE_SDK_REF`,
#: `ci.yml`'s `ref:`, `PROVENANCE.txt` and 21 vendored files in ONE PR.
#: Verified from `gh pr diff 1001`, not from the issue titles.
#:
#: What the tag move cost here, measured:
#:   - Scaffold re-vendor: 9 files across 6 of the 10 (template, sku) pairs,
#:     one upstream cause (alp-sdk#1855). 17 of `scaffold_byte_parity.py`'s
#:     62 `DELIBERATE_EDITS` retired -- they exist only to qualify the bare
#:     referents the emit now rewrites itself, so upstream took over their
#:     job rather than merely rewording around them.
#:     `multicore-mailbox`'s `peer_build_path` is the proof: tan's own
#:     hand-fix (tan-cli#1009) and alp-sdk#1855 produce BYTE-IDENTICAL
#:     output (`./peer`), so that file needed no re-vendor, only the
#:     redundant entry dropped. `scaffold_byte_parity.py --sdk <ff27f179>`
#:     is now 10/10 PASS.
#:   - TWO entries were NOT retired despite being flagged, and that
#:     distinction had to be read per entry rather than batched:
#:     `sensor`'s `historical_note_boards_pointer` (both SKUs) sits in the
#:     same re-flowed paragraph as a retired sibling, so a `--theirs` merge
#:     dropped it silently -- but it qualifies bare
#:     `metadata/boards/*.yaml` mentions, and alp-sdk#1855 deliberately
#:     leaves `metadata/` and `scripts/` alone. Re-applied, not retired.
#:   - Frozen planner oracle: ZERO-file diff, as predicted. `python
#:     scripts/capture_planner_oracle.py --sdk <checkout> --sdk-ref
#:     ff27f179c3baa9e04e8b6a536a4e0b8cee7be7b2` reproduced 693 emits over
#:     99 boards (7 error-contract), 1,129,537 B -- byte-for-byte the
#:     `0914da38` numbers. Only `PROVENANCE.txt`'s `alp-sdk ref` line moved.
#:     That fixture freezes the per-board planner emits, which alp-sdk#1855
#:     does not touch.
#:   - kconfig-fixture and toolchain-lock: unchanged in range; neither
#:     `metadata/toolchains.json` nor the kconfig golden appears in the
#:     compare's 79-path file list.
#:
#:   no mirrored module moved in this range; hashes unchanged
#:
#: Upstream commits in range touching this table's files:
#:   (none)
#: AUTOMATED RE-SYNC (mirror / PINNED_HASHES): `ff27f179` -> `eff266b6`, proposed by
#: `python/scripts/planner_resync.py`. THIS BLOCK IS MACHINE-WRITTEN and
#: records only WHAT moved -- it makes no claim about behaviour, and no
#: claim that anything was audited. Replace it with the audited narrative
#: (which of the commits below are behavioural, what was ported, what was
#: re-measured rather than taken on a subject line) before merging. That
#: narrative is the reviewer's job and is the reason this PR does not
#: auto-merge.
#:
#:   scripts/alp_orchestrate/kconfig.py: merged
#:   scripts/alp_orchestrate/sdk_compat.py: merged
#:
#: Upstream commits in range touching this table's files:
#:   - eff266b6 feat(aen): make the on-module RTC and temperature sensor first-class, and correct what the module reports about itself (#1964)
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `eff266b6` -> `15b2f32c`
#: (tan-cli#1239/#1223, auditing `auto/planner-resync`'s machine proposal at
#: `e52bec2a`). Four upstream commits touch `scripts/alp_orchestrate/` in
#: this range, all four BEHAVIOURAL:
#:
#:   - `2fd045411` (alp-sdk#1365 split B, #1983): `aperture.py`, `carveout.py`,
#:     `memregion.py`, `partition.py` gain the derived flash-class /
#:     write-authority IPC-eligibility split (P1/P2). Already present in
#:     `tan/planner/` AHEAD of this pin -- measured, not assumed: diffed all
#:     four tan-side files against their 15b2f32c counterparts line-by-line;
#:     every difference is a known relocation shape (`alp-sdk#1365` vs bare
#:     `#1365` in a same-repo comment, `.som_metadata`/`alp_project` import
#:     paths, the inlined TBD-string check vs the shared `sentinels.is_tbd`
#:     upstream factored out), none behavioural. `aperture.py` itself was
#:     the one entry in `EXEMPT_FROM_RELOCATION_TRACKING` -- that entry's own
#:     comment named "the same day `PINNED_SDK_COMMIT` advances past split
#:     B's merge" as when to retire it into this table instead; this is
#:     that day.
#:   - `8ac9b3707` (alp-sdk#1961/#1987, #2005): `loader.py`/`orchestrator.py`
#:     (`_load_yaml`, `_resolve_app_path`, `_zephyr_app_dir`) wrap
#:     `.resolve()`/`.is_file()` so a symlink-loop or otherwise-unresolvable
#:     `app:`/`profile:` path raises a clean `OrchestratorError` instead of
#:     an unhandled `OSError`/`RuntimeError` escaping the loader. Ported
#:     verbatim by `auto/planner-resync`'s 3-way merge (the +19 `loader.py` /
#:     part of the +172 `orchestrator.py` in `e52bec2a`); tan-cli#1237's
#:     CPython-version split already covers the one platform difference
#:     (`RuntimeError` on POSIX ELOOP vs a plain Windows `OSError`) in the
#:     test suite.
#:   - `3211dc850` (alp-sdk#1967, #2006) -- the commit tan-cli#1223 was filed
#:     for: `YOCTO_MACHINE_UNBUILDABLE` + `UnbuildableYoctoMachineError` in
#:     `orchestrator.py`, consulted by `_slice_command` before considering
#:     `image`/`app`/`recipe` for a yocto slice (five AEN A32-cluster
#:     MACHINEs, three distinct failure shapes -- see the dict's own
#:     comment); `buildplan.py` catches it and emits `command: null` plus a
#:     `yocto-machine-unbuildable` warning, the same "carry the slice, never
#:     emit a broken command" shape `no-command` already used. Ported
#:     verbatim by the same merge (the rest of the +172/+16).
#:   - `f133da463` (alp-sdk#1980, #2008): `slugs.py`'s
#:     `_slugs_from_on_module` stops auto-enabling a chip named by a
#:     top-level scalar field (e.g. `secure_element:`) when the SAME chip's
#:     `i2c_devices[].assembled` is `false` (hard DNP) or `optional` --
#:     E1M-AEN801's Optiga (DNP, footprint shared with E1M-AEN803) was
#:     reaching `CONFIG_ALP_SDK_CHIP_OPTIGA_TRUST_M=y` before this. Ported
#:     verbatim (the +38 `slugs.py`).
#:
#: MEASURED, not assumed: re-captured the full 100-board oracle
#: (`python scripts/capture_planner_oracle.py --sdk <checkout> --sdk-ref
#: 15b2f32ce82b0ff088b850723e10f1d38f8060b4`) -- 700 emits (7 error-contract),
#: 1,220,703 B (was 1,205,650). 87 of 700 files move; every one is explained
#: by the three behavioural commits above and none by anything else: every
#: AEN801-based board's `a32_cluster` yocto slice gains `command: null` plus
#: the `yocto-machine-unbuildable` warning (#1967); every AEN801-based
#: zephyr slice's `alp.conf` drops `CONFIG_ALP_SDK_CHIP_OPTIGA_TRUST_M=y`
#: (#1980); `multicore/rpmsg-aen` and `multicore/mproc-mailbox`'s
#: IPC-blocked reason text is reworded from "hasn't been HW-mapped yet" to
#: naming the derived flash class / write authority (#1365 split B, already-
#: ported `carveout.py`). alp-sdk's OWN much smaller
#: `tests/parity/oracle/{audio_i2s-tone,multicore_rpmsg-aen}.build-plan.json`
#: -- tan-cli#1223's own prediction, a DIFFERENT, alp-sdk-repo-internal
#: fixture pair tan-cli has no file at that path for -- show the identical
#: two-part diff (`command: null` + the warning): confirms #1223's
#: prediction was correct, just not yet landed at the time of that issue's
#: own last comment ("zero commits touch those two files", measured against
#: a pre-`3211dc850` tree).
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` moves to `15b2f32c` in this SAME change --
#: see that pin's own comment for the two-commit audit
#: (`scripts/alp_project_loader.py` INERT, `scripts/gen_zephyr_board.py`
#: NOT: the rtc_alarm.risk dict crash and the missing V2N/V2M `.dts`
#: generator, both found only once `PINNED_SDK_TAG` moved and
#: `test_planner_emit_parity.py`'s live comparison actually exercised
#: them). A first pass at this re-sync left it behind, reasoning the two
#: audits were independent -- they are not: `test_planner_emit_parity.py`
#: binds `ALP_SDK_ROOT` to `PINNED_SDK_TAG` and calls
#: `emit_zephyr_board()`, the SAME hand-ported code
#: `HAND_PORT_PINNED_SDK_COMMIT` audits, for every board. Moving
#: `PINNED_SDK_TAG`/`PINNED_SDK_COMMIT` without also auditing and porting
#: `gen_zephyr_board.py`'s own delta reds that comparison regardless of
#: which freshness pin is left behind -- there is no shape in which the
#: mirror moves and the hand-port audit can safely wait.
#:
#: Upstream commits in range touching this table's files:
#:   - 2fd045411 feat(build): derive a memory region's flash class and split the two eligibility predicates (#1365 split B) (#1983)
#:   - 3211dc850 fix(aen): make the A32 Yocto path honest about not building (#1967) (#2006)
#:   - 8ac9b3707 fix(alp_orchestrate): make three user-supplied paths fail cleanly instead of crashing (#1961, #1987) (#2005)
#:   - f133da463 fix(metadata): gen_board_header.py honours i2c_devices assembled: false (#1980) (#2008)
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `15b2f32c` -> `20fec7a7`
#: (tan-cli#1248, auditing `auto/planner-resync`'s machine proposal at
#: `7a8e619d`, tan-cli#1249, which exited "needs a human"). Three upstream
#: commits touch `scripts/alp_orchestrate/` in this range:
#:
#:   - `96a382929` (alp-sdk#2030, #1365 item 3): NEW module `memory.py`
#:     (`resolve_memory_regions`), plus the `__init__.py` re-export, the
#:     `manifest.py` call and `models.py`'s `SystemManifest.memory_regions`
#:     field -- `system-manifest.yaml` gains a `memory[]` pane, OMITTED
#:     rather than emitted empty. BEHAVIOURAL. The bot 3-way-merged the three
#:     existing files faithfully (measured: each file's upstream-vs-tan
#:     relocation delta is line-for-line the same before and after its
#:     merge) but, correctly, would not invent `memory.py` -- so its branch
#:     imported a module that did not exist, and `import tan.planner` raised
#:     `ImportError` there. Merging that proposal unread would have broken
#:     every in-process plan render. `memory.py` is relocated by hand:
#:     `from alp_project import resolve_memory_map` becomes
#:     `from .som_metadata import resolve_memory_map` (the `carveout.py`
#:     precedent); its code is AST-identical to upstream's.
#:   - `23e265203` (alp-sdk#2010/#2022, pinning the mutants a post-merge
#:     review of split B found): `memregion.py`'s `_region_size_bytes` flips
#:     to `size_mib`-FIRST and records why kib-first misread the module's own
#:     history; `aperture.py` gains a docstring note that the move from
#:     `check_atoc_reservation.py` also hardened a `bool` guard; `carveout.py`
#:     gains a reachability comment on its `ram` leg. The bot flagged
#:     `memregion.py` and `aperture.py` as conflicts. Only `memregion.py` is
#:     BEHAVIOURAL, and only for a region authoring BOTH `size_mib` and
#:     `size_kib` as integers -- no preset under `metadata/e1m_modules/` does,
#:     so no emitted byte moves -- and it is taken verbatim because this
#:     table is a mirror and upstream's own `system-manifest-v1` schema now
#:     documents `size_bytes` as "from `size_mib` (preferred)". tan's
#:     previous kib-first docstring called that order "the alp-sdk#1365
#:     split B fix"; #2022 is upstream saying otherwise. `aperture.py` needs
#:     NO tan-side change: tan's code was already AST-identical to upstream's
#:     at both pins (the guard predates `15b2f32c`; #2022 only documents it),
#:     and the paragraph upstream rewrote was never in tan's relocated
#:     docstring.
#:   - `55fa73f04` (alp-sdk#2009/#2018): `carveout.py`'s IPC-blocked message
#:     stops implying `write_authority: customer_runtime` rescues a region
#:     CONTAINED in the aperture. Text-only, but emitted: it reaches
#:     `ipc-contract-h`, `dts-reservations`, their embedded copies in
#:     `build-plan.json`, and `system-manifest.yaml`'s `ipc[].reason`. Merged
#:     cleanly by the bot.
#:
#: MEASURED, not assumed: re-captured the 100-board oracle at
#: `20fec7a7e9ea0479e5a9241edc75c6a8354d0fd0` -- 700 emits (7 error-contract,
#: all `multicore/rpmsg-imx93`, none of them moved), 1,220,703 -> 1,343,563 B.
#: 105 emit files move, and a script attributed every changed byte to one of
#: three causes with zero left unexplained: `memory[]` added to all 99
#: `system-manifest.yaml` goldens (#2030; 74 carry 7 rows, 25 carry 3);
#: `hw_info.board_hw_rev: r1 -> r2` on 74 of them, which is not a planner
#: change at all -- #2036 moves `metadata/boards/e1m-evk.yaml`'s
#: `default_hw_rev` to the E1M-EVK-2626-R2 bench revision, and tan reads that
#: data late; and #2018's rewording in 8 goldens across
#: `multicore/rpmsg-aen` and `multicore/mproc-mailbox` (6 moved for it alone;
#: the other two are those boards' `system-manifest.yaml` `ipc[].reason`,
#: already counted in the 99).
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` moves to `20fec7a7` in this SAME change, for
#: the reason the `eff266b6 -> 15b2f32c` paragraph above already measured:
#: `scripts/gen_zephyr_board.py` changed in range (#2036), and
#: `test_planner_emit_parity.py` exercises that hand-port for every board once
#: `PINNED_SDK_TAG` moves -- see that pin's own comment.
#:
#: `20fec7a7` -> `81a9d515` (tan-cli#1265). MEASURED, not assumed: re-captured
#: the 100-board oracle at `81a9d515` and NOTHING MOVED -- 700 emits (7
#: error-contract), 1,343,563 B, byte-for-byte the previous capture, with
#: `git status` over `tests/fixtures/planner_oracle/` showing only
#: `PROVENANCE.txt` itself modified. Zero changed bytes to attribute, and that
#: is the expected result rather than a skipped step: the only
#: `scripts/alp_orchestrate/` changes in range are `aperture.py`'s
#: behaviour-neutral swap to the shared `is_whole_device_alias()` predicate and
#: a `kconfig.py` docstring, while every emitted-byte change in the range lives
#: in `scripts/gen_zephyr_board.py`, whose `zephyr-board` output this fixture
#: does not capture (its modes are build-plan, system-manifest, ipc-contract-h,
#: dts-reservations, dts-partitions, storage-mounts-c, tfm-sysbuild-conf).
#: The board-tree side is covered instead by `test_planner_emit_parity.py`,
#: which compares tan's in-process engine against the bound checkout
#: byte-for-byte and is green at this pin -- it was 72 boards RED before the
#: hand-port landed, which is what the port had to clear.
#:
#: `HAND_PORT_PINNED_SDK_COMMIT` moves to `81a9d515` in this SAME change, for
#: the same reason as every prior move: `scripts/gen_zephyr_board.py` changed
#: in range -- five times here (#2073, #2062/#2065, #2075, #2043, #2046) --
#: and `test_planner_emit_parity.py` exercises that hand-port for every board
#: once `PINNED_SDK_TAG` moves.
#:
#: Upstream commits in range touching this table's files:
#:   - 81a9d515 fix(gen): give the AEN memory-map overlap check the whole-device-alias exception aperture.py has (#2073) (#2089)
#:       `aperture.py`: `classify_region()` and `is_partition_inside_aperture()`
#:       drop their inline `lo == full_lo and hi == full_hi` for the shared
#:       `is_whole_device_alias()`. Upstream keeps that predicate in a FLAT,
#:       package-free `scripts/whole_device_alias.py` so `gen_zephyr_board.py`
#:       -- which lives OUTSIDE the `alp_orchestrate` package -- can import it
#:       without dragging in the orchestrator or creating a package-to-generator
#:       import loop. Neither hazard exists here: both tan callers are inside
#:       `tan.planner`, so it is relocated as the ordinary sibling module
#:       `tan/planner/whole_device_alias.py` and tracked in HAND_PORT_HASHES
#:       below, NOT in this table -- its upstream source is not under
#:       `scripts/alp_orchestrate/`. Behaviour is identical on both sides: the
#:       same both-edge comparison, still evaluated BEFORE the subset check.
#:   - 80614020 fix(aen): correct the OSPI0 NOR and E1M-EVK encoder part identities (#2062, #2065) (#2087)
#:       `kconfig.py`: docstring only. `_emit_soc_summary`'s prose stops saying
#:       E1M-AEN801 carries "256 Mbit HyperRAM only, NOR left DNI/optional" and
#:       says it populates neither. No emitted byte moves; carried verbatim by
#:       `auto/planner-resync`'s own 3-way merge (tan-cli#1265).
#:
#: `81a9d515` -> `c81cb5db` (tan-cli#1269 proposed the mechanical half at
#: `0fe9958d`; this pin move + the four conflicts below are the human half,
#: tan-cli#1269's own successor PR). FOUR upstream commits touch this
#: table's files; `auto/planner-resync` merged one cleanly and flagged four
#: hunks (across three files) as conflicts because they land inside a
#: paragraph tan had already reworded on relocation -- read one by one:
#:
#:   - `6e5101c0` (#2053, resolve `mram_main.base` to `0x80000000` on all
#:     seven AEN presets) -- DOCSTRING ONLY on the tan side, in every file
#:     it touches. `aperture.py`'s `is_partition_inside_aperture` and
#:     `carveout.py`'s `_region_ipc_eligibility` both stop describing
#:     `mram_main`'s `base` as presently `"TBD"` and instead say #2053
#:     resolved it, `carveout.py` additionally naming the closed-both-sides
#:     reasoning (flash-class once resolved; already disqualified via
#:     `write_authority: composite` before). No emitted byte moves: neither
#:     function's CODE changed upstream, only the prose describing a branch
#:     `is_whole_device_alias()`/`classify_region()` already took correctly
#:     on both sides of the resolution. `partition.py` already carries the
#:     equivalent update (`#2053 resolved its base to 0x80000000`,
#:     `partition.py:189`), landed by the bot's clean merge alongside #2088
#:     below -- confirmed present, not re-added.
#:   - `f6b93a65` + `fe4c3563` (#2197, the IMPLICIT-ENCODING drain) --
#:     BEHAVIOURAL, `buildplan.py` and `kconfig_symbols.py`.
#:     `buildplan.py::_sdk_commit` adds `encoding="utf-8"` to the `git
#:     rev-parse --short HEAD` spawn that already had `text=True` (tan's own
#:     `env=spawn_env()` divergence, tan-cli#797, is unaffected and kept).
#:     `kconfig_symbols.py::_load_board_symbols` adds `encoding="utf-8",
#:     errors="replace"` plus `PYTHONIOENCODING=utf-8` (folded into tan's
#:     own `spawn_env()` overrides rather than `os.environ.copy()`, since
#:     tan already restores `LD_LIBRARY_PATH` there) to BOTH `west build`
#:     spawns. Real fix, not cosmetic: without an explicit encoding,
#:     `text=True` decodes the child's stdout/stderr with
#:     `locale.getpreferredencoding()`, which is not UTF-8 on every
#:     supported host (e.g. Windows' legacy code pages); a `west build`
#:     failure whose Kconfig/CMake diagnostic contains a non-ASCII path or
#:     quote character could raise `UnicodeDecodeError` INSIDE
#:     `subprocess.run` itself before `_load_board_symbols` ever sees a
#:     `returncode`, turning a normal build failure into an unhandled crash
#:     instead of the `OrchestratorError` this function means to raise.
#:     `errors="replace"` keeps that decode from ever raising again.
#:   - `ad9ce6bd` (#2088, composite alias) -- BEHAVIOURAL, `partition.py`
#:     only, already landed by the bot's clean 3-way merge and RE-VERIFIED
#:     here, not re-applied: `_RUNTIME_WRITABLE_AUTHORITY` /
#:     `_DEFERRING_ALIAS_AUTHORITY` / `_composite_alias_coverage_gap` are
#:     present verbatim (`partition.py:45,62,273`), and `_resolve_flash_device`
#:     refuses a runtime mount on a region whose `write_authority` is
#:     neither `customer_runtime` nor a `composite` alias that verifiably
#:     tiles its own window. Confirms `HAND_PORT_HASHES`'s `whole_device_alias.py`
#:     hash below is unaffected (it is a SEPARATE upstream source, `scripts/
#:     whole_device_alias.py`, byte-identical between `81a9d515` and
#:     `c81cb5db` -- re-hashed, not assumed).
#:
#: RE-MEASURED against the 100-board planner oracle, not assumed inert:
#: `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF` (`.github/workflows/
#: parity.yml`) and `ci.yml`'s `sdk_parity` checkout `ref:` move to this
#: SAME commit, in lockstep, per this repo's own precedent (tan-cli#1268/
#: `3344475e`'s identical six-site move) -- an earlier draft of this PR
#: left them behind, reasoning that neither #2053 nor #2197 changes
#: `--emit` bytes; that reasoning covered only 2 of the 4 commits and
#: missed that #2088 (`ad9ce6bd`) is ALSO in this range. It IS
#: behavioural (see `partition.py`'s own docstring/`_composite_alias_
#: coverage_gap` above), so its inertness on THIS oracle capture had to be
#: measured, not assumed, before either pin could move.
#: `python scripts/capture_planner_oracle.py --sdk <checkout> --sdk-ref
#: c81cb5db9945c8f448a7bb952d374f874e2f42c0` re-captured the fixture: 100
#: boards, 700 emits (7 error-contract) -- unchanged counts -- but a REAL
#: 80-of-700-file diff, 1,343,563 -> 1,323,853 B. Every changed byte
#: attributes to #2053 alone: `mram_main`'s `memory[]` pane entry flips
#: `kind: unresolved`/`status: unresolved`+`reason:` to `kind: flash`/
#: `status: ok`/`base: 2147483648` on all 74 AEN-preset
#: `system-manifest.yaml` goldens, and the `mram_main` clause of the
#: IPC-blocked message rewords (still blocked, clearer reason) in the 6
#: goldens across `multicore/mproc-mailbox` and `multicore/rpmsg-aen`
#: that also carry copies of that string in `build-plan.json` /
#: `dts-reservations.dtsi` / `ipc-contract-h.h` (74 + 6 = 80). #2053 alone
#: flips `classify_region`'s verdict on `mram_main` (its extent now equals
#: the aperture exactly, the whole-device alias, once resolved); #2088's
#: composite-alias verification runs against every one of those same
#: boards but contributes NO byte delta of its own: `connectivity/production-
#: deployment` is the only one of the 100 boards whose `board.yaml`
#: targets a `storage[].flash_device:` at a `composite` alias
#: (`flash_device: mram_main`, five entries), and its `storage-mounts-
#: c.c` / `build-plan.json` bytes are IDENTICAL either side of this pin
#: move -- the coverage-gap verification passes cleanly against that
#: board's `memory_map:` both before and after, so the accepted case does
#: not move; only the newly-resolved classification's own prose does.
#: Re-measured, not assumed: bound to `c81cb5db`,
#: `tests/parity/test_planner_emit_parity.py` +
#: `tests/parity/test_planner_axis_build_plan_parity.py` +
#: `python/tests/planner/test_storage_region_bounds.py` +
#: `python/tests/planner/test_storage_dt_label_verification.py` together
#: report 977 passed, 10 skipped, 0 failed (measured twice: once citing
#: the reviewing pass's own number, once independently re-run for this
#: change -- both agree). `python/tests/planner/test_storage_write_
#: authority.py` (new, this change) hand-ports alp-sdk's
#: `tests/scripts/test_orchestrate_storage_write_authority.py` (`ad9ce6bd`)
#: directly against `_resolve_flash_device()` / `_composite_alias_
#: coverage_gap()`: 15 passed. alp-sdk's own edits to `tests/scripts/
#: test_orchestrate_storage_region_bounds.py` and `test_orchestrate_
#: storage_dt_label_unverified.py` in the same commit touch test
#: functions (`test_a_named_alternative_with_a_real_dt_label_round_trips`,
#: `test_mram_main_isolated_repro`,
#: `test_remedy_names_a_verified_alternative_when_one_exists`) that have
#: NO tan-side counterpart to edit -- `test_storage_region_bounds.py`'s
#: own module docstring already scopes it to exactly two P1/P4 gaps
#: (alp-sdk#2010) and defers the rest of that upstream file "a separate
#: unit of work"; `test_storage_dt_label_verification.py` hand-ports a
#: DIFFERENT pair of defects (alp-sdk#1484/#1556) -- its similarly-spelled
#: upstream source, `test_orchestrate_storage_dt_label_UNVERIFIED.py`, is
#: a distinct file this test does NOT mirror -- and is hermetic by
#: design, never reading a bound checkout's `memory_map:` at all. A
#: no-op port with evidence, the same shape as `alp_template.py::
#: validate()` above.
#:
#: `c81cb5db` -> `79c834e65` (this change, auditing alp-sdk#2322/#2321 --
#: mirrors alp-sdk#2311/#2312 respectively; CORRECTED per review, replacing an
#: earlier revision of this paragraph that misattributed the kconfig.py
#: docstring move and wrongly claimed `0767baacb` touches nothing tracked --
#: both claims below are re-derived from `git log`/`git show` output actually
#: run against the bound checkout, not assumed from commit subjects). TWO
#: upstream commits touch `scripts/alp_orchestrate/` in the range
#: (`git log c81cb5db..79c834e65 -- scripts/alp_orchestrate/`: exactly these
#: two hits):
#:
#:   - `0767baacb` (#1470, ADR-0028 proposed) BEHAVIOURAL ON NEITHER FILE IT
#:     TOUCHES, confirmed by reading its actual diff rather than its subject
#:     line (a `feat(metadata)` squash-merge that also happens to touch this
#:     tree): `kconfig.py` gets the `_emit_inference` docstring reword
#:     ("the E8 U85 on the shared HG subsystem" -> "the E8 U85, a shared
#:     SoC-level NPU -- Alif block name NPU_HG") -- THIS is the commit that
#:     introduces that line, not `79c834e65` as an earlier revision of this
#:     paragraph said. `partition.py` gets a "KNOWN HAZARD, deliberately not
#:     fixed here (#915 follow-up)" COMMENT ONLY, inserted ahead of
#:     `_resolve_flash_device`'s `on_module.ospi_memories` branch, documenting
#:     the exact gap #2311 later closes with real code -- no code changed by
#:     this commit, and the comment itself is gone (superseded, not merely
#:     edited) once `79c834e65` lands the actual guard.
#:   - `79c834e65` (#2311/#2322) BEHAVIOURAL, and already ported ahead of this
#:     pin bump: `loader.py`'s `storage[].flash_device` cross-field check and
#:     `security.psa.{its,ps}_storage` cross-check, plus `partition.py`'s
#:     `_is_ospi_key_unassembled` + its `_known_flash_devices()`/
#:     `_resolve_flash_device()` call sites (replacing `0767baacb`'s hazard
#:     comment above with the real fix), all landed on
#:     `fix/alp-sdk-2311-partition-unassembled-flash` ahead of this bump
#:     (commits `4c9d4650`, `08f59a82`, `36e71bc4`). Re-diffed line-for-line
#:     against the upstream blob at this pin: identical bodies, same call
#:     sites, same docstrings cross-referencing "#2311" on both sides.
#:
#: `kconfig.py`'s one changed line is COSMETIC (docstring wording only, no
#: emitted byte moves -- the emitting code already used this vocabulary) --
#: `tan/planner/kconfig.py` already carried this exact wording before this
#: audit (verified: an earlier port already matched it), so this bump
#: re-freezes no unaudited behavioural delta on that file either.
#:
#: TWO further upstream commits in the same range touch HAND_PORT_HASHES
#: sources, not this table -- see `HAND_PORT_PINNED_SDK_COMMIT`'s own
#: paragraph below for both:
#:
#:   - `bf602754a` (#2312/#2321) touches ONLY `scripts/alp_project_loader.py`
#:     (confirmed: `git show --stat bf602754a -- scripts/alp_orchestrate/
#:     scripts/gen_zephyr_board.py scripts/alp_project_loader.py` shows one
#:     file, `+45/-2`). NO TAN-SIDE PORT NEEDED -- see below.
#:   - `b1b89a659` (#2288) touches ONLY `scripts/gen_zephyr_board.py`
#:     (confirmed the same way: one file, `+24/-13`). PORTED -- see below.
#:
#: Verified via `python/scripts/planner_resync.py --sdk-root <79c834e65
#: checkout> --to 79c834e65`: reports `kconfig.py` merges cleanly (cosmetic,
#: confirmed already present verbatim in tan's copy) and `loader.py`/
#: `partition.py` as 3-way-merge "conflicts" -- which is the tool's
#: "upstream's hunk already landed on tan's copy, so there is no clean
#: context to merge onto" signal, not unported drift: read line-for-line
#: above, both files' bodies match upstream byte-for-byte at the changed
#: regions.
#:
#: The frozen planner-oracle fixture (`python/tests/fixtures/planner_oracle/`)
#: and `.github/workflows/parity.yml`'s `PINNED_SDK_TAG` /
#: `PINNED_PLANNER_ORACLE_SDK_REF`, plus `ci.yml`'s `sdk_parity` checkout
#: `ref:`, all move to `79c834e65` in the SAME change as this pin -- per this
#: repo's own precedent (tan-cli#1275/#1239: a behavioural planner port moves
#: every lockstep site together, never a subset). Re-captured: 100 boards,
#: 700 emits (692 unchanged + 1 new `connectivity/camera-mjpeg-stream` board +
#: 7 error-contract; `v2n/v2n-rtc-multi-alarm` retired upstream in this same
#: range), a REAL diff attributable to three things and nothing else: (1)
#: `production-deployment`'s `ps_storage: ospi0` -> `mram_main` -- alp-sdk's
#: OWN example board.yaml was fixed to stop tripping the #2311 guard it now
#: enforces; (2) `v2n-brd-i2c-bringup`/`v2n-secure-element-sign`/
#: `v2n-temp-sensor`'s `a55_cluster`/`m33_sm` slice shapes, from #2288's
#: BRD_I2C-to-CA55 move (the A55 core gains a real app, `m33_sm` becomes
#: `alp-stock-shim`); (3) `audio-noise-suppression`/
#: `ai-object-detection-realtime`'s dropped `CONFIG_ALP_TFLM_DRP_AI` library
#: line -- metadata-driven (`metadata/npu_ops/**`/#1470), not a `tan/planner/`
#: code change, since `kconfig.py`'s only code-adjacent delta in this range is
#: the docstring reword audited above.
#:
#: `79c834e65` -> `34c11c9de` (tan-cli#1278 re-sync, carrying tan-cli#1295 and
#: #1297). EIGHT of the 23 tracked modules changed (`git diff --stat
#: 79c834e6..34c11c9d -- scripts/alp_orchestrate/`; the other fifteen hashes
#: re-measured unchanged, and the module SET is unchanged -- no new or deleted
#: `scripts/alp_orchestrate/*.py`). SEVEN upstream commits touch this tree;
#: classified by reading each diff, not its subject line:
#:
#:   - `da6c08db4` (#2469) BEHAVIOURAL, `kconfig.py::_soc_cpu_complement`:
#:     every core entry in `CONFIG_ALP_SDK_SOC_CPUS` gains a `|<cluster>`
#:     suffix from the SoC JSON's `zephyr_cpucluster`, so `alp_banner.c` can
#:     mark the core the image is BUILT for rather than the board.yaml
#:     slice's. Ported verbatim. Changes every Zephyr slice's `alp.conf`.
#:   - `423e0100d` (#866) BEHAVIOURAL, `orchestrator.py::_slice_command`: a
#:     `--sysbuild` slice now gets `-D<image>_EXTRA_CONF_FILE=<alp.conf>`
#:     (image = basename of `_zephyr_app_dir(slice.app)`, sysbuild's own
#:     naming rule) instead of NO conf at all -- the plan-native half of #866
#:     that retires every example's `--emit zephyr-conf --core` CMakeLists
#:     bridge, which is why `python/tan/templates/vendored/` is re-vendored in
#:     this same change (a scaffold keeping the bridge would get `alp.conf`
#:     twice). Ported verbatim. `kconfig.py` gets a one-line comment reword in
#:     the same commit (cosmetic).
#:   - `ed430e271` (#2316) BEHAVIOURAL, `loader.py::_validate_cross_fields`
#:     + new `_is_i2c_chip_unassembled`: `security.psa.attestation_root:
#:     optiga_trust_m` is REFUSED on a SKU whose preset names the part but
#:     marks every `on_module.i2c_devices` entry for it `assembled: false`
#:     (E1M-AEN801/803) -- #2311's OSPI-guard shape applied to OPTIGA.
#:     tan-cli#1295. Ported verbatim; `python/tests/planner/
#:     test_security_psa_optiga_population.py` pins it.
#:   - `7bde5112d` (#2597) BEHAVIOURAL, `loader.py::load_board_yaml`: new
#:     `sku=` keyword overriding `som.sku` after schema validation, for
#:     examples built per sibling SKU. Ported verbatim (tan's own
#:     `skip_advisories=` keyword kept after it); no tan caller passes it yet,
#:     so no emitted byte moves. `test_load_board_yaml_sku_override.py`.
#:   - `169a9be38` (#2328) PERFORMANCE, same semantics, `sdk_compat.py::
#:     load_family_table`: `yaml.safe_load` -> `strict_loaders.fast_safe_load`
#:     (libyaml when PyYAML has it). Ported, importing tan's own
#:     `.strict_loaders` -- the same commit's `strict_loaders.py` half is the
#:     STRICT_LOADERS_* pin below, moved with this one.
#:   - `29df99f9e` (#2024, som-preset schema v2) COSMETIC on this tree:
#:     `som-preset-v1.schema.json` -> `-v2` in four docstrings (`carveout.py`,
#:     `memory.py`, `secure.py`, `topology.py`) and one `kconfig.py` comment
#:     drops the deprecated `npu_population` mention. The behavioural half
#:     of #2024 is in a HAND_PORT source (`alp_project_loader.py`'s
#:     `write_authority` on derived rows -- see HAND_PORT_PINNED_SDK_COMMIT)
#:     and in tan-native code (tan-cli#1297, `SOM_SCHEMA_VERSION` 1 -> 2).
#:   - `42b837a2a` (#2556) COSMETIC: `kconfig.py::_emit_cross_core_shmem_
#:     cache`'s docstring re-explains why `cacheable: true` rpmsg is refused
#:     (no per-channel cache field any more); no code change.
#:
#: RE-MEASURED against the planner oracle, not assumed: re-captured at
#: `34c11c9de` -- 102 boards, 714 emits (7 error-contract), 1,355,493 B (was
#: 100/700/1,334,485). Every changed byte attributed by a YAML/JSON-level
#: compare (long strings diffed line by line), nothing left over:
#: `da6c08db4` -- the `CONFIG_ALP_SDK_SOC_CPUS` line in 97 changed
#: `build-plan.json` goldens (169 lines); `29df99f9e` -- `write_authority` on
#: derived memory rows in 24 `system-manifest.yaml` goldens (72 leaves);
#: `423e0100d` -- 3 sysbuild slice commands in 2 `build-plan.json`s
#: (`connectivity/iot-fleet-ota`, `connectivity/production-deployment`).
#: The rest is alp-sdk DATA in the same range, read by unchanged planner code:
#: `2b01e86e8` + `b8a45ed41` (V2N/V2M `default_hw_rev: r2` and the composed
#: `board_datecode` `2625-<rev>`) -- `som_hw_rev` / `CONFIG_ALP_SDK_SOM_HW_REV`
#: on 24 V2N-family boards; `ed430e271`'s own `production-deployment`
#: board.yaml move to `attestation_root: tfm_internal`; `7e54afd34` (#2421,
#: shared MCUboot dev key path) on the two sysbuild boards; `01c347539`
#: (`iot-dashboard` drops `st7789`); `ce8f3573e` (`v2n-m1-ros-perception`
#: E1M-X EVK parts); and two new boards, `v2n/v2n-pmic-inspect`
#: (`905b210a0`) and `v2n/v2n-drpai-inference` (`f958b6083`).
#:
#: `34c11c9de` -> `ac0e2a5e0` (tan-cli#1309 re-sync). FIVE of the 23 tracked
#: modules changed and the module SET grew by TWO: `ownership.py` and
#: `linux_ownership.py` are new upstream, relocated byte-identical and added
#: to PINNED_HASHES below (`git diff --stat 34c11c9d..ac0e2a5e --
#: scripts/alp_orchestrate/`; the other eighteen hashes re-measured
#: unchanged). Neither new module imports anything outside the package, and no
#: mirror file gained an import of a flat `scripts/*.py`. SIX upstream commits
#: touch this tree (`git log --oneline 34c11c9d..ac0e2a5e --
#: scripts/alp_orchestrate/`); classified by reading each diff, not its
#: subject line:
#:
#:   - `9baf8ab9c` (#2735) BEHAVIOURAL, `kconfig.py::_slice_local_conf`: a
#:     `${NAME}` `ota.server.tenant` no longer emits a self-referencing
#:     `MENDER_TENANT_TOKEN ?= "${...}"`; a comment line points at the
#:     documented local.conf override instead. Yocto slices only.
#:   - `d7d17c7ae` (#2705) BEHAVIOURAL, `buildplan.py`: every build-plan now
#:     carries a top-level `deferredPlaceholders` (always present, additive
#:     under schemaVersion 1), and `emit_build_plan` refuses a placeholder that
#:     collides with a plan token, is not upper-case, is absent from the
#:     project's board.yaml or sits outside `configArtefacts`. `kconfig.py::
#:     _slice_alp_conf` gains `_refuse_live_kconfig_placeholders`: a `${NAME}`
#:     on a LIVE Zephyr Kconfig line is refused (a commented hint line is
#:     not); the `_split_server_url`/`_emit_ota` docstrings are reworded to
#:     match (cosmetic). `test_build_plan_deferred_placeholders.py`.
#:   - `e856e7f53` (#2677) BEHAVIOURAL, `kconfig.py`: new
#:     `_inference_auto_order` reads the SoM preset's `inference.auto_order`
#:     and emits `CONFIG_ALP_SDK_INFERENCE_AUTO_ORDER="..."` in the Zephyr
#:     inference block and `ALP_SDK_INFERENCE_AUTO_ORDER ?= "..."` in a Yocto
#:     slice's local.conf.
#:   - `8d17d15b7` (#2674) BEHAVIOURAL, NEW `linux_ownership.py` (the
#:     `--emit linux-ownership-dts` renderer, an `alp_project.py` mode) and a
#:     refactor of `ownership.py`'s doc lookup (`_ownership_doc_path`/
#:     `ownership_doc_rel`) plus override acceptance for an instance with an
#:     `m33` candidate and an `m33:` block.
#:   - `5a46a9ec8` (#2673) BEHAVIOURAL, NEW `ownership.py`; `loader.py::
#:     load_board_yaml` resolves board.yaml `ownership:` against the family's
#:     `core-ownership.yaml` (`BoardProject.ownership`, a new `models.py`
#:     field), `SystemManifest.to_dict` emits it additively as `ownership:`,
#:     and `kconfig.py::_slice_alp_conf` appends the Kconfig of assignable
#:     peripherals a project hands to the M33 core. `test_core_ownership.py`.
#:   - `319812a16` (#2670) BEHAVIOURAL (a filter), `slugs.py`: `dxm1` joins
#:     `_ON_MODULE_NON_CHIP_FIELDS`, so the new `on_module.dxm1` strap/reset
#:     sub-block is never read as a chip slug.
#:
#: RE-MEASURED against the planner oracle, not assumed: re-captured at
#: `ac0e2a5e0` -- 103 boards, 721 emits (7 error-contract), 1,371,793 B (was
#: 102/714/1,355,493). Every changed byte attributed by a YAML/JSON-level
#: compare (long strings diffed line by line) over the 99 boards present in
#: both captures, nothing left over: `d7d17c7ae` -- `deferredPlaceholders`
#: added to every one of their 98 `build-plan.json` goldens
#: (`["MENDER_TENANT_TOKEN"]` on `connectivity/iot-fleet-ota` and
#: `connectivity/production-deployment`, `[]` on the other 96; the four new
#: boards' plans carry it too, 102 of 102); `e856e7f53` -- `CONFIG_ALP_SDK_INFERENCE_AUTO_ORDER`
#: in 15 plans' Zephyr `alp.conf` and `ALP_SDK_INFERENCE_AUTO_ORDER ?=` in 51
#: plans' Yocto local.conf (the same commit adds `inference.auto_order` to the
#: presets); `5a46a9ec8` -- `ownership:` added to 23 V2N-family
#: `system-manifest.yaml` goldens. alp-sdk DATA read by unchanged code:
#: `ac62fdc6c` (#2653, INA228 in the EVK I2C inventory) --
#: `CONFIG_ALP_SDK_CHIP_INA228` in 21 plans. Board set: `78a71e69b` (#2669)
#: retires `v2n/v2n-emmc-block-stat`, `v2n/v2n-ethernet-dual` and
#: `v2n/v2n-xspi-flash-readwrite`; `8c5e1e23f` (#2678) adds
#: `v2n/v2n-gpu2d-compose`, `8de1d0ca6` (#2672) `v2n/v2n-ros2-som-temperature`,
#: `6916ab968` (#2668) `v2n/v2n-soc-temperature`, `642e81ea3` (#2676)
#: `v2n/v2n-two-models`. NOT VISIBLE in the oracle, by construction:
#: `9baf8ab9c` (no example has a Yocto slice with a `${NAME}` tenant -- both
#: Mender examples' `MENDER_TENANT_TOKEN` text sits on commented Zephyr hint
#: lines, unchanged), `d7d17c7ae`'s live-line refusal (no example trips it),
#: `5a46a9ec8`'s M33 ownership Kconfig (no example assigns a peripheral to
#: m33) and `319812a16` (a filter).
#:
#: RE-MEASURED again at `2d2a85333` (tan-cli#1216) -- 104 boards, 728 emits
#: (7 error-contract), 2,539,625 B (was 103/721/1,371,793). Every changed byte
#: attributed, none left over: #2771 -- the additive `alp.overlay` and
#: `cmake-args.txt` `configArtefacts` entries on every zephyr/baremetal slice
#: of the 99 changed `build-plan.json` goldens (the whole byte growth); board
#: set -- one NEW board, `multicore/microros-ros2-v2n` (`042527fd0`, #2721; 7
#: added files). The V2N board-tree changes (#2747, #2685) are not an oracle
#: mode, and `loader.py`'s itcm refusal is exercised by no example.
#:
#: RE-MEASURED again at `030de105d` (tan-cli#1401) -- 104 boards, 728 emits
#: (7 error-contract), 2,540,037 B (was 2,539,625). The only changed bytes are the
#: plan's `sdkVersion` `"0.16.0"` -> `"0.17.0-rc1"` in 103 `build-plan.json`
#: goldens (the `v0.17.0-rc1` cut, #2763); #2774's console floor is exercised
#: by no example plan: the re-capture shows no other changed byte.
#:
#: RE-MEASURED again at `6159a7b1a` (tan-cli#1216) -- 103 boards, 721 emits
#: (0 error-contract), 3,046,444 B (was 104 / 728 / 7 / 2,540,037). Every changed
#: byte is attributed: +171 pairs of `alp_hw_info_build.h` / `alp-west-libs.yml`
#: `configArtefacts` entries across 100 `build-plan.json` goldens (#2778), and
#: the 7 `.error` goldens of `rpmsg-imx93` deleted with the example (#2782).
#: The plan's `sdkVersion` did not move.
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `ac0e2a5e` -> `2d2a8533` (tan-cli#1216;
#: supersedes the bot's #1310 proposal for the same range, which could not
#: apply the hand-ports and would have broken two things -- see below).
#:
#:   * `buildplan.py` / `__init__.py` -- ported: `_slice_dts_overlay`,
#:     `_slice_cmake_args_artefact`, `_v1_shaped_project`,
#:     `DtsOverlayUnavailable`, and the additive `alp.overlay` /
#:     `cmake-args.txt` `configArtefacts` (alp-sdk#2771). tan adaptations: the
#:     DTS emitter is `tan.planner.project_emit.dts`, which RAISES
#:     `DtsOverlayUnavailable` for a missing header (upstream `sys.exit`s and
#:     converts), and `_sku_family` comes from `tan.planner.som_metadata`.
#:     #1310's clean 3-way merge kept upstream's sibling-package import
#:     (`alp_project_emit`), which does not exist in tan.
#:   * `loader.py` -- upstream (alp-sdk#2762, tan-cli#1350) refuses
#:     `diagnostics.link: itcm`, because alp-sdk's planner cannot emit an
#:     ITCM-linked image. tan's planner implements it, so the refusal is NOT
#:     taken (#1310 took it, which would make `tan build` refuse the knob tan
#:     itself implements); only the pinned hash moves.
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `2d2a8533` -> `030de105` (tan-cli#1401).
#: Three mirrored files changed in range, all from alp-sdk#2774 ("diagnostics.
#: console: ram no longer shrinks an app-set RAM console size"); the rest of the
#: range (#2763 v0.17.0 release merge, #2772 Riverdi panel, #2776 seam1
#: allowance, the version bump) touches no planner file:
#:
#:   * `models.py` -- `BoardProject.source_dir` (the board.yaml's directory).
#:     Ported verbatim (the resync tool merged it cleanly).
#:   * `loader.py` -- `source_dir=Path(path).resolve().parent` on the project.
#:     Ported by hand (the tool reported a conflict: tan's loader carries the
#:     `link_target.apply_link_target` call upstream does not).
#:   * `kconfig.py` -- `_RAM_CONSOLE_MIN_SIZE`, `_app_ram_console_size` (reads the
#:     slice's own `prj.conf`), and `_emit_console`/`_emit_zephyr_console` emitting
#:     max(2048, app value). Ported by hand around tan's own `link_applies_to`
#:     console arm; `import re` was already present.
#:   * tan-native follow-up (no upstream counterpart): `link_target.itcm_conf`
#:     now emits max(16384, the same `_app_ram_console_size`) instead of a bare
#:     16384, because `alp-link-itcm.conf` is layered AFTER `prj.conf` and
#:     would shrink a larger app buffer. `tests/planner/test_ram_console_floor.py`.
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `030de105` -> `6159a7b1` (tan-cli#1216,
#: alp-sdk#2778). Thirteen mirrored files changed in range:
#:
#:   * `buildplan.py` -- #2778: `HW_INFO_ARTEFACT` / `WEST_LIBS_ARTEFACT`,
#:     `HwInfoUnavailable`, `_slice_hw_info_h`, `_slice_west_libraries`,
#:     `_slice_hw_info_artefact` / `_slice_west_libs_artefact`, and the two new
#:     entries appended AFTER `cmake-args.txt` in `emit_build_plan` (a SKU
#:     outside the production families downgrades to a `hw-info-unavailable`
#:     warning). Ported by hand (the tool reported a conflict around tan's
#:     sibling-subpackage import of the emitters); the helpers import
#:     `tan.planner.project_emit.*` rather than `alp_project_emit`.
#:     `planner_emit._render_v1_shaped` now calls the same two helpers for
#:     `--core`, mirroring `alp_project._run_v2_per_core_emit`.
#:   * `aperture.py`, `secure.py` -- E1M-NX9101 removal (#2782), comments and
#:     the `nxp-imx9` boot-method default. Ported by hand (tool conflict on
#:     tan-side comment edits).
#:   * `__init__.py`, `carveout.py`, `kconfig.py`, `libraries.py`, `loader.py`,
#:     `memory.py`, `orchestrator.py`, `partition.py`, `sdk_compat.py`,
#:     `validate.py` -- NX9101-removal and doc-wording edits; merged cleanly.
#:     `libraries.py`'s relocated `_SOC_FAMILY_TOKEN` drops `imx93`.
#:
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `6159a7b1` -> `c4eb27645` (tan-cli#1427).
#: The range is alp-sdk#2782's merge and the #2783 docs commit: no file under
#: `scripts/**` or `metadata/**` changed, every mirrored hash below was re-computed
#: at `c4eb27645` and is unchanged, so nothing is ported.
#:
#: AUDITED RE-SYNC (mirror / PINNED_HASHES): `0dee99fb5` -> `183b05509` (tan-cli#1393).
#: One commit, `183b05509` (#2736, camera DT generation): `cameras.py`'s module
#: docstring now names `scripts/gen_camera_dt.py` as the producer of the sensor
#: DT include -- re-copied verbatim, no code change. `gen_camera_dt.py` and
#: `check_camera_parity.py` are new SDK-side scripts with no planner caller.
#:
#: AUDIT `183b05509` -> `a5a137c7b` (mirror / PINNED_HASHES; tan-cli#1393): one
#: upstream commit, #2795 (`a5a137c7b`, SoM power runtime). No file under
#: `scripts/alp_orchestrate/` changed, so every mirrored hash re-computes
#: unchanged at `a5a137c7b`.
#: RE-MEASURED, not assumed: the planner oracle re-captured at `a5a137c7b`
#: (103 boards, 721 emits, 3,046,444 B) is byte-identical to the committed one
#: (the oracle modes do not render the Zephyr board); `seam1_field_diff.py --sdk`
#: exits 0; `scaffold_byte_parity.py --sdk` is rc 0, 10/10.
#: `5a612e24` -> `1d20103b` (alp-sdk#2822, tan-cli#1487): carveout.py
#: `_resolve_mailbox_channel` replaces `_resolve_default_mailbox_channel` (reserved
#: name -> its channel, else lowest unclaimed `reserved_for: app` channel, else a
#: blocked carve-out with a reason; never a silent channel 0); kconfig.py parses
#: CONFIG_RAM_CONSOLE_BUFFER_SIZE base-10 unless `0x`. Both 3-way merged cleanly.
#: `84a6e0d21` -> `64481b8e9` (tan-cli#1525; alp-sdk#2352, #2831, #2832):
#: `linux_ownership.py` gains `_can_channels`/`can_netdev_map` and `render` emits
#: the disabled-channel nodes plus `alp,e1m-can-netdev` (3-way merged cleanly);
#: `kconfig.py` is a comment-only edit (the removed i.MX 93 m33), applied by hand
#: because tan's copy of that comment sits on a line the merge read as adapted.
#: `64481b8e9` -> `7584a3562` (tan-cli#1541; alp-sdk#2838): `buildplan.py` is a
#: docstring-only edit (the retired `tan renode` reference). The bot's 3-way
#: merge conflicted on tan's own rewording of that line; resolved to upstream's
#: text. No behavioural change; the planner oracle re-captured byte-identical.
#: `7584a3562` -> `84132b98a` (alp-sdk `v0.17.0`, tan `0.7.0`, tan-cli#1258): no
#: `scripts/alp_orchestrate/` file moved (`planner_resync.py`: up to date). The
#: planner oracle re-captured with only `sdkVersion` changed (`0.17.0-rc2` ->
#: `0.17.0`, all 103 build-plan emits).
#: `84132b98a` -> `65583f78a` (alp-sdk `dev`, v0.18.0 + 42 commits, tan-cli#1569):
#: eight mirrored files moved (`buildplan.py`, `carveout.py`, `headers.py`,
#: `kconfig.py`, `loader.py`, `orchestrator.py`, `partition.py`, `secure.py`).
#: `planner_resync.py` 3-way merged five cleanly; `orchestrator.py` and
#: `secure.py` (alp-sdk#3033's sysbuild signing-key change) had already been
#: ported by this same PR, so their merge was a no-op; `loader.py`'s only delta
#: is a comment (the AEN OPTIGA DNP wording, alp-sdk#2958/#2990), applied by hand
#: because the bot's merge read tan's own rewording of that line as a conflict.
#: Behavioural: alp-sdk#3033 (SDK-anchored default MCUboot signing key), #3011
#: (blocked IPC carve-out warning, unresolved-aperture refusal, OTA west module),
#: #3046/#2953/#2952 (storage-mounts PARTITION_ID, unrooted --build-root refusal,
#: RZ/V2N SoC profile default). Planner oracle fully re-captured at this commit
#: (735 emits over 105 boards) and the scaffold re-vendored (10/10).
#: `65583f78a` -> `a70eec741` (alp-sdk `dev`, tan-cli#1585 / #1546): NO mirrored
#: `scripts/alp_orchestrate/` module moved upstream in the range, so every
#: `PINNED_HASHES` entry below is byte-for-byte unchanged and only the pin
#: moves. The range holds 21 commits; three touch planner sources (#3081 AEN
#: HE-only storage/lptimer0, #3080 V2N GD32 TRNG entropy, #3082 EVK hw_rev r3
#: routes), all in the two hand-port sources audited under
#: `HAND_PORT_PINNED_SDK_COMMIT`. Ruled out: #3085 (`scripts/flash_backends/
#: yocto_wic.py`, not in the planner; tan's yocto_wic port is a separate PR),
#: #3095 (an AEN kconfig fragment, `zephyr/kconfigs/vendor-alif-peripherals.
#: kconfig`), #3091 (Alif lptimer counter driver), and #3082's
#: `scripts/gen_board_header.py` (tan has no counterpart); the rest are
#: backends/drivers/Yocto/CI/fuzz/examples. Planner oracle fully re-captured
#: (735 emits over 105 boards): only 76 AEN `system-manifest.yaml` files
#: changed (the storage region's narrowed `accessible_from`), and the scaffold
#: needed no re-vendor (10/10).
#:
#: FORWARD-PORTED without moving this pin (tan-cli#1600, alp-sdk#3155 at
#: `65b7c5a64`): `sdk_compat.py`'s `family_buildable_revisions()` and
#: per-revision `board_datecode` resolution, and `loader.py`'s
#: `_warn_hw_rev_defaulted()` + its `load_board_yaml` call. The next re-sync
#: past `65b7c5a64` sees both files change; that delta is already here, except
#: upstream's `from board_designator import ...`, which tan replaces with the
#: inline hand-port. The tan-cli#1598 re-sync (this pin) deleted
#: `tests/parity/_hw_rev_default_stderr.py`: every example now sets `hw_rev: r2`.
#: tan-cli#1593 / #1598 / #1599 re-sync to alp-sdk `bc9411a37` (the parent of
#: alp-sdk#3163, deliberately: the carrier-hw_rev port is tan-cli#1609 and moves
#: the pin past it). Ports: #3137 (`camera_enable.py` new module, `cameras.py`,
#: `buildplan.py` overlay append, `validate.py`, the validator's `enable` checks in
#: `tan/core/board_validator.py`), #3136 (`zephyr_board.py` routed-UART pinctrl +
#: `alp-uartN` + flow control, `planner_emit.py` passing `e1m_routes`), the
#: `loader.py` PSA memory-map raise (#3098), and the rest of the mechanical
#: mirror (`linux_ownership`/`ownership`/`orchestrator`/`partition`/`kconfig`,
#: #3107/#3113/#3139). `board_designator.py` graduated from
#: HAND_PORT_AHEAD_OF_PIN into HAND_PORT_HASHES. Seeded from
#: `planner_resync.py --to bc9411a37`; the proposal bot PR #1594 targeted
#: `153c4c8f`, which includes #3163.
#:
#: tan-cli#1609 (alp-sdk#3163, carrier `hw_rev:` selector and revision routes) landed on
#: dev against `a70eec74`; this re-sync moves the pin to alp-sdk#3165's merge `3dd74f6e0`,
#: which carries it, so the `gen_board_header.py` hand-port row graduated too. The proposal
#: bot PR #1594 targeted `153c4c8f`; nothing planner-relevant lies between `3dd74f6e0` and it.
#:
#: tan-cli#1593 then moved both pins on to alp-sdk `v0.19.0-rc1` (`94725ffb1`): no
#: `scripts/alp_orchestrate/` file and no tracked hand-port source changed since `3dd74f6e0`
#: (`planner_resync.py --to 94725ffb1` reports up to date), so no hash moved.
#:
#: tan-cli#1634 re-sync `94725ffb1` -> `0d2018149` (alp-sdk#3216's merge). Two
#: commits touch `scripts/alp_orchestrate/`, both ported by hand (the 3-way
#: merge in `planner_resync.py` conflicts on every touched file):
#: alp-sdk#3208 (per-core `build:` / `cache:` / `runtime:` and
#: `memory.workqueue_stack_kib` / `diagnostics.log_mode`: new `build_choices.py`
#: relocated verbatim, plus its `kconfig.py` / `loader.py` / `models.py` /
#: `validate.py` hunks) and alp-sdk#3216 (project-wide `build.compiler`: new
#: `compiler.py`, plus `buildplan.py` / `loader.py` / `models.py` /
#: `orchestrator.py` / `validate.py`). Pinned by
#: `tests/planner/test_build_compiler_3200.py` and
#: `tests/planner/test_build_choices_3208.py`. Planner oracle re-captured at
#: this commit.
#:
#: tan-cli#1650 re-sync `0d2018149` -> `023002f0b` (alp-sdk dev). Three commits
#: touch `scripts/alp_orchestrate/`, eleven files; nine merged cleanly and were
#: read hunk by hunk, `buildplan.py` and `cli.py` were ported by hand:
#: - alp-sdk#3217 (`f59fe60ef`): `security.psa.tfm: true` is refused without a
#:   Zephyr core on a `/ns` board target; `emit_tfm_conf` writes
#:   `CONFIG_BUILD_WITH_TFM=y` into that core's alp.conf; the
#:   `sysbuild/tfm/tfm.conf` shared artefact and the TF-M `--sysbuild` trigger
#:   are gone; `persistent_slots` becomes `CONFIG_MBEDTLS_PSA_KEY_SLOT_COUNT`
#:   plus `-DALP_PSA_KEY_SLOTS=<n>` on every Zephyr slice (empty when unset);
#:   `its_storage` / `ps_storage` / a non-`none` `attestation_root` are refused;
#:   `--emit tfm-sysbuild-conf` is renamed `tfm-conf`.
#: - alp-sdk#3215 (`b56568e29`): `models.py` records `enum_size: packed` on
#:   every `arm-zephyr-eabi` Zephyr slice of the system manifest.
#: - alp-sdk#3205 (`7727446f9`): comment-only in `build_choices.py`; the `-O2`
#:   default itself lives in alp-sdk's `zephyr/Kconfig`.
#:
#: KEPT TAN DIFFERENCES in the two conflicting files: `buildplan.py` renders
#: shared artefacts from the `_SHARED_EMITTERS` table (tan-cli#1216), so the
#: TF-M row was dropped there instead of upstream's inline block; `cli.py`
#: dispatches through `emit_artefact()`, and `tfm-conf` calls `emit_tfm_conf`
#: directly because no shared artefact backs it any more (`_shared_tfm_conf`
#: is gone). Tan-only `link_target.py` lost its TF-M half of the sysbuild
#: refusal for the same reason: TF-M no longer makes a sysbuild project.
#: Pinned by `tests/planner/test_security_psa_wiring_3217.py` and
#: `tests/planner/test_system_manifest_enum_size_3215.py`. Planner oracle
#: re-captured at this commit.
#:
#: tan-cli#1688 moved both pins `023002f0b` -> `f35b289ba` (alp-sdk
#: `v0.19.0-rc2`): no `scripts/alp_orchestrate/` file and no tracked hand-port
#: source changed in range, so no hash moved.
#:
#: tan-cli#1665 moved both pins `f35b289ba` -> `a73f2cd12` (alp-sdk `dev`).
#: Three files changed. `headers.py` merged clean; `buildplan.py` and
#: `orchestrator.py` were ported by hand:
#: - alp-sdk#3277 (`25b319da2`): generated files are named `${BUILD_ROOT}/...`,
#:   `boardYaml` is `${PROJECT_ROOT}/<file name>`, a build root inside the
#:   project is written relative to it, and a relative one outside both the
#:   project and the SDK is refused like an absolute one.
#: - alp-sdk#3278 (`a73f2cd12`): `emit_dts_reservations` uses one address and
#:   size cell when the SoC sets `linux_phys_addr_bits: 32`.
#: KEPT TAN DIFFERENCE: the `diagnostics.link: itcm` files (tan-cli#1350, not
#: upstream) go through `_tokenize_generated` too, so no plan mixes both forms.
#: Pinned by `tests/planner/test_resync_alp_sdk_a73f2cd1.py`.
#:
#: tan-cli#1631 moved both pins `a73f2cd12` -> `10bf23b10` (alp-sdk `dev`): no
#: `scripts/alp_orchestrate/` file changed in range, so no hash here moved. The
#: one hand-port source that did is audited at `HAND_PORT_PINNED_SDK_COMMIT`.
#:
#: tan-cli#1754 moved both pins `10bf23b10` -> alp-sdk `v0.19.0-rc3`: no
#: `scripts/alp_orchestrate/` file and no tracked hand-port source changed in
#: range, so no hash moved.
#:
#: tan-cli#1791 moved both pins alp-sdk `v0.19.0-rc3` -> `d844ebbfe` (alp-sdk
#: `dev`). One file changed: `kconfig.py` (alp-sdk#3308) ties the `usb_device`
#: log module to `USBD` / `USB_DEVICE_STACK_NEXT`. Merged clean. Pinned by
#: `tests/planner/test_resync_alp_sdk_d844ebbf.py`.
#:
#: KNOWN DELIBERATE DIVERGENCE (tan-cli#1675): tan's `secure.py`
#: (`psa_key_slot_count`) refuses `security.psa.persistent_slots` outside
#: 1..65535. Upstream leaves the range to `board.schema.json`, whose released
#: versions up to `v0.19.0-rc1` accept 0. Keep the check on a re-sync until no
#: supported alp-sdk accepts 0. Pinned by
#: `tests/planner/test_psa_persistent_slots_range_1675.py`.
#:
#: tan-cli#1812 moved both pins `d844ebbfe` -> `76da4ef2e` (alp-sdk `dev`).
#: Four files changed here, all merged clean:
#: - alp-sdk#3314 (`85b251064`): `sdk_compat.py` gains `board_at_revision` and
#:   `populated_override_problems`, and `loader.py` applies a carrier revision's
#:   `populated_overrides:` to the board preset. The E1M EVK r3 no longer
#:   enables BMI323, ICM-42670-P, BMP581 and TCAL9538.
#: - alp-sdk#3315 (`76da4ef2e`): `ownership.py` gains `validate_m33_irqsel`
#:   (only alp-sdk's `validate_metadata.py` calls it) and `linux_ownership.py`
#:   words one generated comment differently. The new assignable instance
#:   `e1m_i2c2` is metadata: it shows as `a55` in the V2N system manifests.
#: Pinned by `tests/planner/test_resync_alp_sdk_76da4ef2.py`. Planner oracle
#: re-captured at this commit.
#: AUTOMATED RE-SYNC (mirror / PINNED_HASHES): `76da4ef2` -> `a911e709`, proposed by
#: `python/scripts/planner_resync.py`. THIS BLOCK IS MACHINE-WRITTEN and
#: records only WHAT moved -- it makes no claim about behaviour, and no
#: claim that anything was audited. Replace it with the audited narrative
#: (which of the commits below are behavioural, what was ported, what was
#: re-measured rather than taken on a subject line) before merging. That
#: narrative is the reviewer's job and is the reason this PR does not
#: auto-merge.
#:
#:   scripts/alp_orchestrate/linux_ownership.py: merged
#:
#: Upstream commits in range touching this table's files:
#:   - a911e7095 feat(v2n): enable both CAN-FD channels for Linux on V2N and V2M (#2332) (#3327)
PINNED_SDK_COMMIT = "a911e7095034d2141d8a490ceca53af577bf05f5"  # alp-sdk dev -- tan-cli#1812

#: sha256 of every `scripts/alp_orchestrate/<name>.py` at PINNED_SDK_COMMIT,
#: for every upstream module that has a same-named relocated counterpart
#: under `tan/planner/` (i.e. the actual drift surface -- files renamed on
#: relocation, like `alp_project_loader.py` -> `som_metadata.py`, have no
#: single upstream file to pin and are out of scope for this hash check).
#:
#: KNOWN DELIBERATE DIVERGENCE (tan-cli#938, found reviewing #914): upstream's
#: `topology.py` still hashes to the pinned value above at PINNED_SDK_COMMIT
#: (`eb96112ba7d1cc3b4084c985962ea31772177d74`, unchanged there since -- until
#: `29df99f9e`'s docstring-only `som-preset-v2` citation moved the hash at the
#: `34c11c9de` bump; `_allowed_os_for_core`'s upstream body did not change, so
#: everything below still holds), so this
#: gate stays green -- but this gate only ever hashes the UPSTREAM side
#: (`upstream = root / rel_path`, never `tan/planner/topology.py`), so it
#: cannot see that tan's own `topology.py` no longer matches upstream
#: byte-for-byte (the relocation rewrote the module docstring, moved
#: `_default_os_from_core_type`/`CLASS_RUNTIMES` out to `tan.core.os_class`,
#: and added four imports) or that tan's `_allowed_os_for_core` no longer
#: BEHAVES like upstream's.
#: #914 (tan-cli#870) repointed it to `tan.core.os_class.allowed_os_for_core`
#: -- the SAME shared function `presets_cmd.allowed_os_lookup` calls -- so an
#: unresolved core type (`core_type == ""`) now returns `[]`. Upstream's
#: `topology.py:96-101` at that same pin still open-codes the cross-class
#: subtraction and returns `["baremetal", "off"]` for `""`, because upstream
#: never shipped #914's guard. This was NOT missed: `_allowed_os_for_core`'s
#: own docstring names #914 and the reason (matching `presets_cmd` so the
#: build-time gate and the wizard's dropdown can never disagree on an
#: unresolved type) -- reconciling back to upstream's shape would reopen the
#: exact alp-sdk-vscode#538-shaped defect #870/#914 exist to close, on the
#: `os-topology` emit specifically. Left diverged on purpose. It reaches
#: `core_os_topology`'s `allowed_os` field, which `test_planner_emit_parity`
#: pins byte-for-byte against the oracle -- LATENT, not broken: it only reds
#: for a shipped board with an unresolved core type, and none exist today
#: (parity is green at this SHA). If a future board ever hits it, the fix is
#: NOT to "resync" this file toward upstream's `["baremetal", "off"]` --
#: upstream is the one carrying the bug here.
PINNED_HASHES: dict[str, str] = {
    "__main__.py": "77b98caf27ba425b888a19f8727683bba23e7c24ebb4b6aa1874e5316a291d27",
    "__init__.py": "2358060aab2c5588fd6b651c7829a0e15fb200dcd1a03f337a7639165f9948eb",
    "aperture.py": "2484931ad03a8f2e72d4f70d860a5b543bde66f1e0bcf10b6db98ecfd999a7fb",
    "build_choices.py": "ef4181ff456df401f64fa8a1468b0b7fc43d9591a3088c9723b1176df92e0c1b",
    "buildplan.py": "62bd15b951cc34cf561f9cd0cf06096883a9e1b95007beecea5ede9b0128968e",
    "camera_owner.py": "61995f755650ccb1855ef2ea764c1df86925b5337be6eb747da9e248d591801d",
    "cameras.py": "91e040f2e34da2bcfa9ff6a8db2147e5a44e83130d083a1bd84f3858fc42517f",
    "carveout.py": "92f48ed55a469120c4a434efd62d25b6307e02438e5d35d6b7950a45234d6371",
    "cli.py": "f4a480fcc7c74052e76e94a873982283683bbf378756158e4c251b6fba656f04",
    "compiler.py": "2866396e9a30a60c6fdd163800dbda1f3611194ae05451fc9fba2f15292d6508",
    "headers.py": "54ac6eeb52f06693220fccd28598fb044e4eba47a57c83e7791c5951faa39115",
    "kconfig.py": "9adc080082f08891f27076a6bf0f7f715e01b9904ba1564c77cae23a3e4e81d2",
    "kconfig_symbols.py": "bbbbebe4b70779819ab2aabc6a0574e5fd92a485599a5d7125bfbbad9c1f6acd",
    "libraries.py": "6d73affaefacc2b4597b556e7a58ba4bbc80715a1b903bff693b76da62523d73",
    "linux_ownership.py": "a9cd1f20647ce3650d79d7e960777660a1bcb2aaa20cad0300a603b4334a3598",
    "loader.py": "9cf3e7e6af7ebb2b7f91d16f0d98fc778a9438e9e37d7ee05e76795157d3b7b4",
    "manifest.py": "6038b392d96a15a889a28d6b1b6760f93473f2935605ce86baf4eadce43bd413",
    "memory.py": "6f47dfbe3dd3873afbba3b6736c1c43c3273fc2ff7fb0700a93fa2ff713c26f8",
    "memregion.py": "45d10e7ac94b0febbcf66df70324eb7b9a6fcc0dd09617d3de5aefc65b7c4879",
    "models.py": "955b55b3e692407e49db0f3f779b62684c39acc83a5ab0b3504d978c38f6ad25",
    "orchestrator.py": "8ae8910dbb5a11894834df00dffb8a31a86a5394b33a4f50a5663f0bc55429b3",
    "ownership.py": "cb6f8bb6f0caf774a73622aa556f75486acd2249a3ab68c340604fbe9b0384a0",
    "partition.py": "aa2dcadafd299be74493ec835877e1925faf51f8b0614557118999849517ed53",
    "paths.py": "a2d8b74570f88ad223d797d6428a58fc3851dad6bb9a1ae2c2aa109db789bc93",
    "sdk_compat.py": "d9bc15c1b8c138e7cf4701a800555838f2647487b168b946dd5fa24c539fab08",
    "secure.py": "a0ebee87bc2c22353932b049991a06c14f72ff4d506d3c7a163b957e2e564fdd",
    "slugs.py": "58517401953cbf615ae9a27e80b162bf46df124d55237fea56192596ae5c7846",
    "topology.py": "3cf04e3d3be3c924b25defc1be16a2a5074cd94352dc1b7c0bf7c3709a401e5a",
    "validate.py": "0e28131a44aff6d81124644253449344a2a38bc496c18993d296d718bd84647e",
    "camera_enable.py": "6d8b60e98dc7c58dbf326f2114bf5c1ec54d87bf84d86bd4fdecf08dfa2ef2a1",
}

#: alp-sdk commit the SDK-SIDE SOURCE FILES in HAND_PORT_HASHES were last
#: audited against -- the commit `v0.15.0-rc1` names, not the tag itself, so a
#: tag that is later moved cannot silently repoint what this pins.
#: `zephyr_board.py` and `project_loader.py` were re-vendored to this point in
#: 947f3d0 / 52fdd01.  This pin does NOT claim the `tan/planner/` SIDE is
#: frozen at that same point, and it is not: tan-cli#485 forward-ported alp-sdk
#: #1048's case-insensitive TBD match into `zephyr_board.py:109` and
#: `som_metadata.py:140`, and #1025's status-gate half into
#: `project_loader.py:196` -- both strictly AFTER 996937ac, both ported
#: without moving this pin. This test HASHES THE SDK SIDE ONLY
#: (`upstream = root / rel_path`, never the `tan/planner/` file), so a
#: hand-port racing ahead of its own recorded audit point like this is
#: invisible to it by construction -- a real, standing gap in this gate's
#: coverage that a future audit pass should account for, not a claim that it
#: doesn't exist.
#:
#: `996937ac` -> `f30f4d4b` (tan-cli#544, and the standing gap above CLOSED for
#: this round): TEN upstream commits touch these four files, and the gap is
#: exactly why each was checked against the CURRENT `tan/planner/` file rather
#: than assumed missing. Four were ALREADY PRESENT, forward-ported without
#: moving this pin, and re-confirmed here by measurement, not memory:
#:
#:   - `1ad76193` (#1069, disjoint per-core slot0 windows) -- present in
#:     `zephyr_board.py`'s `_aen_role_slot0_map` / disjoint branch.
#:   - `93ab1a54` (#1048, one `is_tbd()` helper) -- present as the inlined
#:     case/whitespace-insensitive match at `zephyr_board.py:108` and
#:     `som_metadata.py:143` (tan-cli#485).
#:   - `1a91a232` (#1025, the status gate on the second resolution path) --
#:     present at `project_loader.py:205` (`sdk_compat.revision_buildable`,
#:     raising `SdkRevisionNotBuildable`). Re-measured downstream: this is
#:     what makes `seam1_field_diff.py` report `PASS multicore_rpmsg-imx93
#:     (alp-sdk and tan both refuse this board)`, so tan-cli#425's recorded
#:     divergence no longer reproduces.
#:   - `8b1a460a` (#1004) + `f4d87a1f` (#1096) -- NOT APPLICABLE. Both
#:     consolidate alp-sdk's five/four hand-rolled `silicon:` splits onto
#:     `resolve_soc_path()`/`split_silicon_ref()`. `tan/planner` already keeps
#:     ONE soft-fail copy (`som_metadata.resolve_soc_path`, same falsy /
#:     not-exactly-3-parts -> `None` contract) plus the raising variant in
#:     `loader._silicon_to_soc_path`; the remaining upstream delta is
#:     docstring prose about call sites that do not exist here.
#:
#: FOUR carried real deltas and are ported in this change:
#:
#:   - `d639e777` (#1289) BEHAVIOURAL, and the reason this bump exists:
#:     `zephyr_board.py`'s `_aen_flash_partitions` reserves the App MRAM top
#:     for the SE-owned ATOC. `_AEN_STORAGE_KIB` 128 -> 96, new
#:     `_AEN_ATOC_KIB = 32`, an `atoc` region appended after `storage` in BOTH
#:     branches, `_AEN_ATOC_KIB` added to the `reserved` sum, and the four
#:     label/nodelabel maps extended. `96 + 32 == 128`, so `image_kib` is
#:     unchanged and no committed AEN board's slot geometry moves. SETOOLS
#:     top-anchors the ATOC package at the App MRAM window end (`0x80580000`
#:     on the E8) and grows it DOWNWARD at PROVISIONING time; bench-observed
#:     on E1M-AEN801 2026-08-08, ATOC magic `ckBS` (`0x53426B63`) intact at
#:     `0x8057EA50` while a Zephyr app erased `0x80560000` inside the SAME
#:     `storage` partition. Either direction leaves an unbootable part, and it
#:     is silent until the next boot. tan-cli#544/#515.
#:   - `77abfd7c` (#1279) BEHAVIOURAL: `project_emit/hw_info.py`'s per-core
#:     macro guidance. This is EMITTED TEXT inside the generated
#:     `<alp/hw_info.h>`, not a source comment, so the old wording was a live
#:     byte divergence from the SDK oracle.
#:   - `cb7f64ae` (#1125, #1126) BEHAVIOURAL (security): `_safe_join` +
#:     `PathEscapeError` in `template.py`, applied at both `_rendered_bytes`
#:     read sites and at `render_to_envelope`'s `example_dir`. Resolve-then-
#:     contain, so it fails closed on traversal, an absolute `rel`, and a
#:     symlink escape alike. The `#1125` half (`build_model`'s name pattern)
#:     is alp-sdk-only -- that function did not relocate.
#:   - `b24770fa` (#1287) + `560b256e` (#1266) BEHAVIOURAL: `_cmake_core_map`
#:     (each Zephyr core's OWN `--core` rename applied to its OWN
#:     `CMakeLists.txt`, via `orchestrator._zephyr_app_dir`) and
#:     `_scaffold_readme`'s qualified-then-short board-target rewrite plus the
#:     `_m33_sm` `west flash --host <board-ip>` rule. Both change
#:     `--emit scaffold` bytes, which is why `python/tan/templates/vendored/`
#:     is re-vendored in this same change. (`_cmake_core_map` is GONE since
#:     the `34c11c9de` bump: alp-sdk#866 retired the CMakeLists `--core`
#:     bridge it rewrote, and the port deleted it -- see this table's
#:     `79c834e65` -> `34c11c9de` paragraph below. The `_scaffold_readme`
#:     half stands.)
#:
#: `ccd34f06` -> `7d58ef32` (tan-cli#493/#591). ONE file in this table moved:
#: `scripts/gen_zephyr_board.py`, by alp-sdk#1352 -- the upstream fix for both
#: issues, reported against this hand-port and fixed at the source. The other
#: eight are byte-identical between the two commits (re-hashed one by one, not
#: assumed), so nothing else is re-frozen past an unaudited delta. What the
#: re-sync carries: the Ensemble part designator, the family display string and
#: the peripherals-overlay include now come from the SoC JSON (`part`,
#: `family`, the new `zephyr_peripherals_dtsi`) instead of being E8 generator
#: constants applied to every `E1M-AEN*` SKU; a SoC declaring no overlay is
#: REFUSED rather than inheriting the E8's; four fail-open paths raise (a
#: half-authored per-core `<role>_slot0` map, a `silicon_variant:` matching no
#: `order_code`, partition extents/overlaps, and an `mcuboot` base off the App
#: MRAM window); the `atoc`-absent message names the alp-sdk vintage
#: (alp-sdk#1289) instead of the consumer's SoM preset; and the `_defconfig`
#: console pads come from `metadata/pinmux/aen.yaml`.
#:
#: This re-sync REQUIRES a bound SDK whose `metadata/socs/alif/ensemble/e8.json`
#: declares `zephyr_peripherals_dtsi` -- measured: against `ccd34f06` the AEN
#: board emit now refuses, and `test_tan_generate_writes_a_zephyr_board_tree_
#: byte_for_byte` fails. That is why PINNED_SDK_COMMIT and `parity.yml`'s
#: PINNED_SDK_TAG move to the same commit rather than staying behind.
#:
#: `7d58ef32` -> `1a9f753c` (tan-cli#657/#661/#662, moved alongside
#: PINNED_SDK_COMMIT above): a PURE re-pin, not a bare bump -- all ten
#: `HAND_PORT_HASHES` source files below (`scripts/gen_zephyr_board.py`
#: through `scripts/alp_project_emit/west_libs.py`) were re-hashed one by
#: one against `1a9f753c` and are byte-identical to their `7d58ef32`
#: hashes; `git diff --stat 7d58ef32..1a9f753c -- <each path>` confirms
#: empty for every one. Moved to the same commit as PINNED_SDK_COMMIT only
#: because it costs nothing to audit and keeps the two pins from silently
#: drifting apart on a future bump that touches one bundle but not the
#: other.
#:
#: `1a9f753c` -> `a3173305` (tan-cli#639, this re-sync): the same PURE
#: re-pin, and left behind once already -- the first cut of this branch
#: moved `ci.yml`'s `ref:`, `parity.yml`'s `PINNED_SDK_TAG` and
#: `PINNED_SDK_COMMIT` to `a3173305` and left THIS constant at
#: `1a9f753c`, which is the "two pins, one checkout" trap this file's
#: header warns about, in its fourth variant. It passed anyway, but on a
#: coincidence rather than on correctness: all ten `HAND_PORT_HASHES`
#: source files below are byte-identical between `1a9f753c` and
#: `a3173305` (sha256 compared one by one; 44 files changed across that
#: range and not one of them is in this bundle), so a stale pin bound
#: against a freshly-checked-out `a3173305` re-hashed to the same values
#: and nothing went red. Had any one of the ten moved, the gate would
#: have failed pointing at a file the branch never touched. Move all
#: four together or the next bump lands the red instead.
#:
#: `a3173305` -> `d00dbdc1` (tan-cli#560), a REAL re-audit, not a bare
#: bump: `git diff --stat a3173305..d00dbdc1 -- <each of the ten>` is
#: non-empty for exactly two files.
#:
#:   - `scripts/gen_zephyr_board.py` (alp-sdk#1373/#1407, tan-cli#690):
#:     every AEN board's generated `Kconfig.defconfig` gains a `choice
#:     LOG_MODE / default LOG_MODE_MINIMAL` block. Zephyr's inherited
#:     LOG_MODE_DEFERRED needs `CONFIG_LOG_PROCESS_THREAD` to run, and the
#:     AEN bench procedure runs apps whose `main()` never yields (the
#:     non-yielding busy loop is what keeps the Secure Enclave from gating
#:     the DAP/SE-UART) -- so a healthy, fault-free board printed ZERO
#:     UART bytes. Ported verbatim into `zephyr_board.py::
#:     _aen_kconfig_defconfig` as the new `_AEN_LOG_MODE_DEFAULT` constant,
#:     same placement inside the `if BOARD_<sym>` guard as ROM_START_OFFSET.
#:   - `scripts/alp_template.py` (alp-sdk#1394/#1399 + #1400): TWO
#:     behavioural deltas, both ported into `template.py`. #1394 adds a
#:     collision guard to `_derive_pin_doc_renames` -- two `pins:` entries
#:     re-deriving a SHARED `doc:` string to two different targets now
#:     raises `TemplateError` instead of silently keeping whichever
#:     resolution ran last (the separate `resolved` map records every
#:     entry's resolution, not only the renaming ones). #1400 adds
#:     `_rewrite_stale_sdk_root_comment` -- `_scaffold_cmakelists` now
#:     loops instead of `subn`, rewriting each guess block's own preceding
#:     comment paragraph (which used to keep teaching an in-tree
#:     `../../..` fallback the hardened block no longer has) in step with
#:     the code. tan's two deliberate divergences from the oracle (the
#:     `_ALP_SDK_ROOT_REQUIRED_BLOCK in text` idempotence guard, and the
#:     `_SDK_ROOT_DEPENDENT_RE` `TemplateError` raise where upstream
#:     returns best-effort unchanged) are preserved. #1400 changes `--emit
#:     scaffold` bytes, which is why `python/tan/templates/vendored/` is
#:     re-vendored in this same change -- see that tree's MANIFEST.md.
#:
#: The other eight of the (then-)ten are byte-identical between `a3173305`
#: and `d00dbdc1` (re-hashed one by one, not assumed), so nothing else was
#: re-frozen past an unaudited delta. `scripts/strict_loaders.py` does not
#: appear in the diff at all, so `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#:
#: BLOCKER, found in review of tan-cli#560 itself: that "ten" was never the
#: full hand-port surface. `scripts/alp_cli/faultdecode.py` -- the alp-sdk
#: source `tan/core/faultdecode.py` is hand-ported from -- sat OUTSIDE both
#: `scripts/alp_orchestrate/` (PINNED_HASHES) and this table, so the
#: `a3173305..d00dbdc1` re-audit above never looked at it, and alp-sdk
#: dad5b35a (#1389, "lead with the escalated fault, not the escalation") --
#: which lives INSIDE that same range and changes exactly that file -- went
#: completely unaudited. It happened to be harmless (upstream ADOPTED both of
#: tan-cli#616's declared divergences verbatim, so `tan/core/faultdecode.py`
#: needed no code change), but the gate could not have told the difference
#: from a real drift; it never even ran the comparison. `faultdecode.py` now
#: joins this table (11th entry) so the next SDK-side change to it is
#: audited the same way as everything else here.
#:
#: tan-cli#846: `scripts/alp_template.py`'s `HAND_PORT_HASHES` entry below is
#: DELIBERATELY left at its `88318e75` value (`9321c7e3...`) even though
#: `tan/planner/template.py` itself is now ported PAST that pin --
#: `_docs_ref()` carries alp-sdk#1535's `_tag_resolves()` guard, which
#: landed at alp-sdk `94378a05` (`scripts/alp_template.py` sha256
#: `5d453c5d...` there), a commit this pin does not reach. Moving the pin
#: to `94378a05` to match would look like the more "correct" state but was
#: held back: `scripts/alp_cli/doctor.py` also changed inside
#: `88318e75..94378a05` (`efeaf65c`, alp-sdk#1471 -- `f2faa07c...` at the pin
#: vs `fe109d98...` at `94378a05`), and this paragraph originally (through
#: tan-cli#902) asserted that delta was NOT ported.
#:
#: **CORRECTED, tan-cli#910's review:** that assertion was false. The delta
#: IS carried, under names this table has no way to see: alp-sdk's
#: `_prereq_linux_pm()` was hand-ported as `detect_linux_pm()`
#: (`tan/core/bootstrap.py:810`), wired at `tan/commands/doctor_cmd.py:3527-
#: 3531` and `tan/commands/bootstrap_cmd.py:494` -- same `apt-get`-before-
#: `dnf` order, `pacman` never probed. It landed via tan-cli#760 (`4f02f99d`,
#: PR #816), an ancestor of `dev` well before tan-cli#902's own `88318e75`
#: re-audit; that audit had the code available and simply never
#: cross-referenced it against `_prereq_linux_pm()` by name. So both named
#: sources in this `88318e75..94378a05` range (`alp_template.py` above,
#: `doctor.py` here) are, in fact, already ported.
#:
#: The pin is NOT moved by this correction: whether
#: `HAND_PORT_PINNED_SDK_COMMIT` should now advance to `94378a05` (or
#: further) is a re-hash-all-19-entries decision, tracked separately and
#: deliberately at tan-cli#913 rather than decided inline in a comment fix.
#: So the pin stays at `88318e75` for now, `scripts/alp_template.py` sits
#: ahead of it on its own, and `python/scripts/planner_resync.py` will
#: keep re-proposing #1535 as "still unported" (a false negative for the
#: HAND-PORT half specifically, tracked by tan-cli#913, not this comment)
#: until tan-cli#913 re-hashes and re-pins the whole table together.
#:
#: `PINNED_SDK_COMMIT` HAS since moved to `94378a05` (tan-cli#846's pin
#: bump) and this pin still has not, which is the SPLIT the two pins exist
#: to be able to express. It is safe there and not here for one reason:
#: `scripts/alp_orchestrate/**` is byte-identical across
#: `88318e75..94378a05`, so that pin re-freezes nothing, while THIS table's
#: surface (`scripts/alp_cli/doctor.py`, `scripts/bootstrap.{sh,ps1}`,
#: `scripts/check_bootstrap_manifest.py`,
#: `scripts/west_commands/alp_emit.py`, plus `scripts/alp_template.py`)
#: is exactly what moved in that range. `conftest.py`'s tan-cli#691
#: pin-disagreement warning compares `PINNED_SDK_COMMIT` against
#: `PINNED_SDK_TAG`, not this pin, so the split below stays silent by
#: design -- this comment is the record that it is deliberate.
#:
#: tan-cli#896: a re-hash of all 19 `HAND_PORT_HASHES` sources against
#: `PINNED_SDK_COMMIT` above (now `eb96112ba7d1cc3b4084c985962ea31772177d74`,
#: `v0.16.0`) drops the match count from 17/19 (measured at `94378a05` in
#: `docs/planner-duplicated-derivations.md`) to 13/19 -- FOUR more sources
#: changed upstream inside `94378a05..eb96112b`, on top of
#: `scripts/alp_template.py` / `scripts/alp_cli/doctor.py` above. Each was
#: diffed and classified, not assumed:
#:
#:   - `scripts/gen_zephyr_board.py` (`522ea3204`, alp-sdk#1482/#1554):
#:     COSMETIC. The only hunk touching this file is a docstring correction
#:     inside `_aen_flash_partitions` ("...unchanged, and still what every
#:     single-M55 AEN SKU (aen401, aen601) generates" -> "...unchanged.
#:     This now applies only to a genuinely single-M55 AEN SoM..."), and
#:     the commit's own message says so in as many words: "No behaviour
#:     change; comments only." The real #1482 fix landed in the board
#:     trees and `scripts/check_atoc_reservation.py`, not in this
#:     generator. tan's own `zephyr_board.py` carried the pre-fix wording
#:     until this same change, which re-synced it (comment-only, no
#:     emitted-byte change).
#:   - `scripts/alp_project_loader.py`, `scripts/alp_project_emit/
#:     __init__.py`, `scripts/alp_project_emit/west_libs.py` (`85b6b905a`,
#:     alp-sdk#1485 -- thread `--metadata-root` through every
#:     `alp_orchestrate` resolver instead of letting an omitted argument
#:     fall through to the SDK's own in-tree `metadata/`; `__init__.py`
#:     also carries `95eb64ab8`, alp-sdk#1487's ten missing
#:     `_CHIP_SUBSYSTEMS` entries): BEHAVIOURAL upstream, but ALREADY
#:     PORTED here, ahead of this pin -- alp-sdk#1485 was already fixed
#:     independently in tan as tan-cli#573 (see above), so only its
#:     residue, plus alp-sdk#1487's ten entries, moved via tan-cli#868's
#:     `934e74ee` resync ("re-sync tan/planner with alp-sdk ac38a069" --
#:     both source commits are ancestors of `ac38a069`, confirmed with
#:     `git merge-base --is-ancestor`).
#:     Verified by reading the CURRENT tree, not by trusting the resync's
#:     own commit message: `som_metadata.py`'s
#:     `silicon_to_kconfig(silicon, metadata_root)` already takes a
#:     required `metadata_root` and cites "alp-sdk#1485's exact defect" by
#:     name; `project_emit/west_libs.py`'s `_emit_west_libraries` /
#:     `_load_curated_library_manifest` / `_library_alias_table` already
#:     require `metadata_root` the same way; `slugs.py`'s
#:     `_CHIP_SUBSYSTEMS` already carries all ten entries #1487 added
#:     (`act8760` through `gd32g553`'s corrected `("SPI", "I2C")`
#:     OR-dependency), byte-identical to the upstream addition. Nothing
#:     left to re-sync for any of the three.
#:
#: None of the four is missing behaviour tan needs, so none argues for
#: reopening a re-sync, and none argues for moving this pin to `eb96112b`
#: either: `scripts/alp_template.py` / `scripts/alp_cli/doctor.py` above are
#: UNCHANGED between `94378a05` and `eb96112b` (re-hashed: `5d453c5d...` /
#: `fe109d98...` at both refs). **CORRECTED, tan-cli#910's review:** neither
#: is actually an un-ported gap -- see the corrected `88318e75` paragraph
#: above for `doctor.py` (`detect_linux_pm`, tan-cli#760) and its own prior
#: text for `alp_template.py` (tan-cli#846). What genuinely holds this pin
#: back from `94378a05`/`eb96112b` is that moving it would re-freeze all 19
#: `HAND_PORT_HASHES` entries' literal values at once (the pin covers the
#: whole table, not per-entry), and the other 17 have not been re-hashed and
#: re-audited at either ref the way these two now have -- that re-audit is
#: tracked separately at tan-cli#913, deliberately, rather than folded into
#: this comment fix. So the pin, and every one of the 19 entries' literal
#: values, stays exactly as written for now; this paragraph remains the
#: record of the `eb96112b` re-hash and its (corrected) verdict, the same
#: role the `#846` paragraph plays for the first two sources.
#:
#: `88318e75` -> `722320a1` (tan-cli#996, CLOSES tan-cli#913: the
#: re-hash-all-19-entries-at-once decision the paragraph above deferred).
#: Auditing `auto/planner-resync`'s machine proposal against a real
#: `722320a1` checkout (not the placeholder narrative it opened with,
#: which named seven "hand-port-changed" and seven "removed-upstream"
#: entries with no verdict) gives, of the 19:
#:
#:   - FIVE unchanged (`git diff --stat 88318e75..722320a1` over each path
#:     is empty, re-hashed one by one, not assumed): `scripts/sentinels.py`,
#:     `scripts/alp_project_emit/{bom_netlist,dts,hw_info,native_sim}.py`.
#:     Their `HAND_PORT_HASHES` values below are UNCHANGED by this move.
#:   - SEVEN carry a real upstream diff but are each already covered on the
#:     `tan/planner/` side, by an equivalent or already-ported mechanism --
#:     re-hashed to `722320a1`, no `tan/planner/` code changed for any of
#:     them:
#:       * `scripts/gen_zephyr_board.py` (alp-sdk#1354, #1482 doc fix):
#:         solved DIFFERENTLY -- `zephyr_board.py::_aen_peripherals_dtsi`
#:         already checks `require_capability(metadata_root,
#:         AEN_ZEPHYR_PERIPHERALS_DTSI)` and raises `SdkTooOldError` for a
#:         checkout that predates the field, a capability-registry probe
#:         (tan-cli#591) rather than upstream's filesystem-probe-for-an-
#:         overlay-file heuristic; #1482's docstring wording is already
#:         present at `_aen_flash_partitions`'s docstring, citing
#:         tan-cli#896.
#:       * `scripts/alp_project_loader.py` (alp-sdk#1485 continuation --
#:         thread `metadata_root`, `is_relative_to` hardening): already
#:         present -- `som_metadata.py:_load_silicon_kconfig`/
#:         `silicon_to_kconfig` take a required `metadata_root`;
#:         `project_loader._resolve_sku`'s message uses
#:         `preset_path.is_relative_to(REPO)` before calling
#:         `.relative_to(REPO)`. `bind_sdk_root`'s one-shot-root invariant
#:         (`planner_root.py`) forecloses the defect class this hardening
#:         guards against structurally.
#:       * `scripts/alp_project_emit/__init__.py` (alp-sdk#1487's ten
#:         missing `_CHIP_SUBSYSTEMS` entries): already present, relocated
#:         to `slugs.py` (see the `94378a05..eb96112b` paragraph above --
#:         this is the SAME table, re-confirmed byte-identical to the
#:         `722320a1` addition).
#:       * `scripts/alp_project_emit/west_libs.py` (alp-sdk#1485
#:         continuation): already present -- `loader.py:_library_alias_table`
#:         takes a required `metadata_root`, threaded into
#:         `project_emit/west_libs.py`'s `_emit_west_libraries` /
#:         `_load_curated_library_manifest`.
#:       * `scripts/alp_cli/diagnostic_format.py`: DOCSTRING ONLY (names
#:         `tan validate` as `alp_cli.validate`'s retirement replacement,
#:         ADR-0020 end-state B) -- no code changed. Tracked here
#:         deliberately, not a `HAND_PORT_NO_TAN_FILE_PAIRING` gap.
#:       * `scripts/alp_cli/validator.py`: a REAL fix (`additionalProperties`
#:         now walks to the object that actually rejected the extra key
#:         instead of naming its parent's own path segment) -- but only
#:         `load_board_schema`/`iter_schema_errors` are hand-ported into
#:         `tan/planner/loader.py` (see that file's own docstring); the
#:         fixed function, `_schema_error_to_diagnostic`, does not exist in
#:         tan at all. Since tan-cli#270 `tan validate` runs a PORT of
#:         `scripts/validate_board_yaml.py` in-process, so a validator fix is
#:         NOT inherited: it must be hand-ported into
#:         `tan/core/board_validator*.py`, and `PORTED_SOURCE_HASHES`
#:         (`tan/core/board_validator_skew.py`) moved with it -- until then
#:         users on a newer checkout get the old rules, and `tan validate`
#:         warns `validate.sdk-validator-newer`.
#:   - SEVEN are gone from alp-sdk entirely at `722320a1`
#:     (`scripts/alp_cli/{faultdecode,validate,new_som,doctor,explain,
#:     monitor,model}.py` -- confirmed by `git diff --stat`, each a pure
#:     deletion, not a rename: `alp-sdk#1367`/`#1368` via commit `210e9fed`
#:     ("finish the alp_cli retirement"), whose own message says each "already
#:     had a released, native tan-cli v0.6.0 port and no in-repo caller
#:     outside its own tests." RETIRED from this table below (their entries
#:     removed, not zeroed) -- there is no longer an alp-sdk source to audit
#:     tan's still-live native ports (`validate_cmd.py`, `new_som_cmd.py`,
#:     `doctor_cmd.py`/`doctor_libraries.py`, `error_catalog.py`,
#:     `monitor_cmd.py`, `model_cmd.py`, `faultdecode.py`/`faultdecode_cmd.py`)
#:     against. `python/tests/gates/test_hand_port_tan_side.py`'s
#:     `HAND_PORT_TAN_SIDE`/`HAND_PORT_NO_TAN_FILE_PAIRING`/
#:     `_PAIRING_MAY_ONLY_CONTAIN` drop the matching six/two/two entries in
#:     the SAME change, per that file's own "drop them in the same change
#:     that dropped the pin" rule -- `scripts/alp_cli/model.py` is genuinely
#:     retired THIS time (unlike tan-cli#791's premature attempt, corrected
#:     at the `88318e75` paragraph above: that check was against
#:     `eb96112b`/`88318e75`, where the file was still live; `722320a1` is
#:     past alp-sdk#1470 landing #1367/#1368 for real).
#:
#: `scripts/alp_template.py` is the ONE genuine hand-port in this range --
#: alp-sdk#1652 adds `find_template_by_cores` + `AmbiguousCoresError` (a
#: `--cores` topology SELECTOR over the catalog, distinct from tan's OWN
#: `--cores` splice flag on `tan init`) -- PORTED into `tan/planner/
#: template.py` verbatim in this same change, plus a small standalone
#: re-implementation in `tan/core/example_catalog.py` (`find_example_by_
#: cores`) backing the customer-facing `tan init --topology` surface, which
#: cannot import `tan.planner` before an SDK root is bound (see that
#: module's own docstring). `tan.planner_cli`'s `--emit scaffold` gains the
#: matching `--cores` argparse flag, mirroring `alp_project.py`'s own
#: `_run_scaffold_emit`/`_parse_cores_arg` 1:1, since that entry point IS
#: the developer/parity mirror of the SDK's own argv.
#:
#: Net: all 19 entries are re-hashed against `722320a1` below (12 remain,
#: 7 retired), and `HAND_PORT_PINNED_SDK_COMMIT` advances to the same
#: commit as `PINNED_SDK_COMMIT` for the first time since `1a9f753c`.
#: AUDITED RE-SYNC (hand-port / HAND_PORT_HASHES): `722320a1` -> `f1b1c9df`
#: (tan-cli#1026). Neither of the two range commits (`b3775381`, `ec8be8b9`,
#: see the `PINNED_SDK_COMMIT` paragraph above) touches any file this table
#: pins -- `git diff --stat 722320a1..f1b1c9df` over the 12 remaining
#: `HAND_PORT_HASHES` paths is empty. Re-hashed all 12 one by one against
#: `f1b1c9df` to confirm rather than assume: unchanged. This pin moves in
#: lockstep with `PINNED_SDK_COMMIT` (the two have advanced together since
#: `722320a1`, per this table's own "Net:" paragraph above) even though
#: nothing in its own surface moved, so a later diff of this range shows
#: `HAND_PORT_PINNED_SDK_COMMIT` staying current rather than falling behind
#: for no stated reason.
#:
#:   no hand-port source moved in this range; hashes unchanged
#:
#: Upstream commits in range touching this table's files:
#:   (none)
#: AUDITED RE-SYNC (hand-port / HAND_PORT_HASHES): `f1b1c9df` -> `0914da38`
#: (tan-cli#1103). Neither of the two range commits (`1d695037`, `f5c7ff5b`,
#: see the `PINNED_SDK_COMMIT` paragraph above) touches any file this table
#: pins -- `gh api repos/alplabai/alp-sdk/compare/f1b1c9df...0914da38`'s
#: full changed-file list has no path under any of the 12 remaining
#: `HAND_PORT_HASHES` prefixes (`scripts/gen_zephyr_board.py`,
#: `scripts/sentinels.py`, `scripts/alp_project_loader.py`,
#: `scripts/alp_template.py`, `scripts/alp_project_emit/*`,
#: `scripts/alp_cli/{diagnostic_format,validator}.py`). This pin moves in
#: lockstep with `PINNED_SDK_COMMIT` even though nothing in its own surface
#: moved, per this table's own "moves in lockstep" rule above.
#:
#:   no hand-port source moved in this range; hashes unchanged
#:
#: Upstream commits in range touching this table's files:
#:   (none)
#: AUDITED RE-SYNC (hand-port / HAND_PORT_HASHES): `0914da38` -> `ff27f179`
#: (tan-cli#1118). ONE of the 12 pinned paths moved in this range, and it is
#: BEHAVIOURAL for tan -- this is not a lockstep no-op like the two ranges
#: above it.
#:
#:   - `scripts/alp_template.py` (+70/-8), from alp-sdk `5c33ef04`
#:     "fix(scaffold): emit a buildable multicore-rpmsg tree, and rewrite
#:     bare alp-sdk-tree paths in scaffolded comments" (alp-sdk#1906,
#:     closing alp-sdk#1855). PORTED BY HAND into `tan/planner/template.py`
#:     in this same change -- +70/-8 on the tan side too, the same three
#:     behavioural parts, expressed in tan's restructured shape:
#:
#:       1. `_BARE_REPO_PATH_RE` + `_scaffold_bare_repo_paths` -- new, and
#:          copied through verbatim (diffed byte-for-byte against the
#:          `ff27f179` blob; the only edit is the repo-local issue-ref
#:          spelling, `issue #1855` -> `alp-sdk#1855`, which this file's own
#:          more recent comments already use for an upstream number).
#:       2. `_scaffold_readme`'s bare-own-path substitution gains the
#:          `(/\S+)?` capture, so `examples/multicore/mproc-mailbox/peer`
#:          becomes `./peer` instead of surviving verbatim. The line it
#:          replaces was byte-identical to upstream's on the tan side, so
#:          this half applied 1:1.
#:       3. `render_to_envelope` wiring -- the `board.yaml` arm gains the
#:          call at its tail, and a NEW `.c`/`.h` arm gains it too, both
#:          OUTSIDE the sku-conditional. tan's loop is structurally the same
#:          `if board.yaml / elif CMakeLists.txt / elif README.md` dispatch
#:          upstream has (tan's divergence in this function is in the guarded
#:          document READS above the loop, not in the loop), so the two
#:          insertions landed at the same two points. The function's
#:          docstring paragraph is re-worded to match upstream's.
#:
#:     PROVEN, not asserted: `python/tests/planner/test_scaffold_bare_repo_
#:     paths.py` (new, 17 cases) reds 16/17 against the UNPORTED
#:     `template.py` -- 7 of those on their own value assertions through
#:     `_scaffold_readme` / `render_to_envelope`, which both exist pre-port,
#:     and 9 on `AttributeError` (the new helper does not exist yet).
#:     Counted from the run, not estimated.
#:     Mutation-measured by byte-restoring `dev`'s `template.py` under the
#:     new test file and back. The 17th (`test_the_examples_own_path_with_
#:     no_subpath_still_becomes_a_dot`) passes both ways ON PURPOSE: it is
#:     the no-regression control for part 2's optional capture group.
#:
#:     STRONGER THAN THAT, and the measurement that actually settles the
#:     port: `tests/parity/test_planner_emit_parity.py::test_the_scaffold_
#:     mode_agrees_on_stdout_through_argv` BYTE-compares tan's whole
#:     `--emit scaffold` stdout against the bound SDK's own. That node
#:     collects FOUR cases (`minimal`, `peripheral`, `sensor`, `edge-ai` --
#:     `test_planner_emit_parity.py`'s own comment says so); the `5` an
#:     earlier revision of this paragraph quoted was the `-k scaffold`
#:     SELECTION, which also picks up
#:     `test_a_scaffold_without_its_flags_refuses_like_alp_project_does`.
#:     Stated per node, with `ALP_SDK_ROOT` bound to a real `ff27f179`
#:     checkout: `4 passed` with this port, `3 failed, 1 passed` without it
#:     (`peripheral`, `sensor`, `edge-ai`, byte-restoring `dev`'s
#:     `template.py` under the same bound root). By selection: `5 passed`
#:     vs `3 failed, 2 passed`. So the port is not merely plausible -- it
#:     reproduces upstream's emit byte for byte on the real catalog, which
#:     is the only bar a hand-port of an emitter can be held to.
#:
#:     Upstream's own new coverage for this commit is
#:     `tests/scripts/test_alp_template.py` (+89/-2) plus four
#:     `tests/fixtures/emit-snapshots/scaffold.*.snap` updates; the tan-side
#:     file above is the equivalent, not a copy (tan has no emit-snapshot
#:     fixture for scaffold).
#:
#:     MEASURED UPSTREAM PROPERTY, ported rather than improved on: the new
#:     pass is NOT idempotent -- the URL it emits contains the path it
#:     matched, so a second application produces `.../blob/main/https://
#:     github.com/...`. That is upstream's behaviour at `ff27f179` and the
#:     port matches it; a tan-side "already a URL" guard would be exactly
#:     the divergence this whole hash audit exists to catch. Pinned both
#:     ways in the new test file (the property itself, and that each arm
#:     applies the pass exactly once).
#:
#: The other ELEVEN pinned paths are untouched in this range -- verified
#: against the compare API's full changed-file list, which carries no path
#: under `scripts/gen_zephyr_board.py`, `scripts/sentinels.py`,
#: `scripts/alp_project_loader.py`, `scripts/alp_project_emit/*` or
#: `scripts/alp_cli/{diagnostic_format,validator}.py` -- and each was
#: re-hashed at `ff27f179` one by one rather than assumed: all eleven
#: literals below are UNCHANGED by this move. Only
#: `scripts/alp_template.py`'s value changes.
#:
#: NOT IN SCOPE, recorded so it is not rediscovered as a gap: the same
#: upstream commit also edits `metadata/templates/catalog-v1.json` (+2) and
#: `examples/multicore/rpmsg-aen/linux/CMakeLists.txt` (+6/-1) -- its
#: "buildable multicore-rpmsg tree" half. Both are alp-sdk DATA that tan
#: reads out of the customer's own bound checkout at run time (ADR-0017;
#: `metadata/**` did not relocate), so they arrive automatically and there
#: is nothing to port for either.
#:
#:   scripts/alp_template.py: hand-ported (behavioural -- see above)
#:
#: Upstream commits in range touching this table's files:
#:   - 5c33ef04 fix(scaffold): emit a buildable multicore-rpmsg tree, and rewrite bare alp-sdk-tree paths in scaffolded comments (#1906)
#: AUDITED RE-SYNC (hand-port / HAND_PORT_HASHES): `ff27f179` -> `eff266b6`
#: (tan-cli#1156). THREE upstream commits in range touch this table's
#: files, none of them the tip commit the PINNED_HASHES merge above cites
#: -- `git log ff27f179..eff266b6 -- <path>` per file, not assumed from the
#: PINNED_HASHES paragraph's own range summary:
#:
#:   - `scripts/gen_zephyr_board.py` (+584/-31 net, two commits):
#:     `dbfa06bd` (#655, alp-sdk#1924) adds the first V2N/V2M-family
#:     pinctrl.dtsi/_defconfig emitter (`_load_supervisor_links_doc`,
#:     `_v2n_declared_families`, `_load_supervisor_links`,
#:     `_pin_by_peripheral`, `_rzv_pinmux`, `_v2n_sci_channel`,
#:     `_v2n_spi_pfc_mnemonic`, `_v2n_pinctrl_dtsi`, `_v2n_defconfig`,
#:     wired into `emit_zephyr_board()`'s new `elif family in
#:     _v2n_declared_families(...)` branch), reading a new hand-authored
#:     `metadata/e1m_modules/v2n/supervisor-links.yaml`; `eff266b6`
#:     (alp-sdk#1964) adds the AEN BRD_I2C (RTC + temperature sensor)
#:     pinctrl/dts emission (`_load_aen_on_module_links`, `_c_comment`,
#:     `_dt_property`, `_aen_i2c_device_nodes`, `_aen_i2c_pinctrl_group`,
#:     `_aen_brd_i2c_dts`, plus a `links` parameter threaded through
#:     `_aen_pinctrl_dtsi`/`_aen_dts`), reading a new
#:     `metadata/e1m_modules/aen/on-module-links.yaml`. Both also extend
#:     `_generated_banner`/`_with_generated_banner` with an optional
#:     `extra_source` naming whichever of the two files backs a given
#:     emitted file. PORTED BY HAND into `tan/planner/zephyr_board.py`,
#:     both halves, in this same change -- neither new metadata source
#:     needed vendoring (ADR-0017: alp-sdk DATA, read from the bound SDK
#:     root at run time).
#:
#:     PROVEN, not asserted: the AEN half is covered by an EXISTING node,
#:     `tests/parity/test_planner_emit_parity.py::test_tan_generate_
#:     writes_a_zephyr_board_tree_byte_for_byte` -- `1 passed` with this
#:     port (`ALP_SDK_ROOT` bound to a real `eff266b6` checkout), `1
#:     failed` (byte-diverging at `alp_e1m_aen801_m55_he-pinctrl.dtsi`
#:     line 5, the banner's missing `extra_source`) with the port
#:     reverted -- measured both ways, not estimated. The V2N half has no
#:     existing test node (nothing previously exercised the V2N/V2M
#:     branch of `--emit zephyr-board` at all), so it was checked the
#:     same way this test checks the AEN half, by hand: `tan generate
#:     --target zephyr-board --core m33_sm --board-yaml examples/
#:     multicore/rpmsg-v2n/board.yaml`, once with
#:     `TAN_GENERATE_EXECUTOR=subprocess` (the alp-sdk oracle) and once
#:     with `=in-process` (tan), against the same bound `eff266b6`
#:     checkout -- `diff -rq` on the two output directories is empty, all
#:     five files byte-identical, including the two new
#:     `alp_e1m_v2n101_m33_sm-pinctrl.dtsi` / `..._defconfig` files.
#:
#:   - `scripts/alp_project_emit/hw_info.py` (+14/-1, `eff266b6` /
#:     alp-sdk#1964): composes `ALP_HW_BUILD_SOM_HW_REV` through the new
#:     `sdk_compat.board_designator()` (already relocated into
#:     `tan/planner/sdk_compat.py` by this same re-sync's `PINNED_HASHES`
#:     merge -- see that pin's own paragraph above) instead of emitting
#:     the bare `hw_rev`. PORTED BY HAND into `tan/planner/project_emit/
#:     hw_info.py`: `_emit_hw_info_h` gains a required `metadata_root`
#:     parameter (threaded from `planner_emit.py`'s `project.
#:     effective_metadata_root()`, matching `west-libraries`'s existing
#:     call-site pattern) and composes `som_hw_rev` the same way alp-sdk
#:     does. New `tests/planner/test_hw_info_board_designator.py`
#:     (hermetic -- a synthetic `hw-revisions.yaml` under `tmp_path`,
#:     needs no bound SDK) reds on the composition case when the port is
#:     byte-reverted: `1 failed, 2 passed` reverted, `3 passed` restored
#:     -- measured both ways. The two no-datecode / no-file-at-all
#:     controls stay green either way, on purpose (no-regression pins).
#:
#:   - `scripts/alp_template.py` (+13/-0, `43e5b2cb` / alp-sdk#1932,
#:     closing alp-sdk#1916): refuses `constraints.minimum`/`maximum` on
#:     a non-`integer` parameter with a curated `ParameterError`, where it
#:     used to raise a bare `TypeError` on a schema-valid catalog record.
#:     NOT ported -- tan's own `tan/planner/template.py::_check_
#:     constraints` ALREADY carries this exact refusal (tan-cli#1087,
#:     landed well before alp-sdk#1932 closed the gap on alp-sdk's own
#:     side; that function's docstring says so in so many words:
#:     "DIVERGES FROM alp-sdk on this input class, deliberately ...
#:     alp-sdk#1916 tracks closing the gap; until then tan refuses where
#:     alp-sdk still crashes"). alp-sdk#1932 IS that closing commit; tan
#:     was the reference here, not the follower. Confirmed by reading
#:     both bodies side by side, not by the docstring's claim alone: same
#:     three `constraints:` keys guarded (`enum`/`minimum`/`maximum`),
#:     same `type != "integer"` refusal, same error-string shape -- the
#:     only textual difference is `{constraints[bound]!r}` (tan) vs bare
#:     `{constraints[bound]}` (alp-sdk), a repr-vs-str formatting choice
#:     in the message, not a behavioural difference. Hash re-pinned; no
#:     code change.
#:
#: `scripts/alp_cli/diagnostic_format.py` (+53/-2, SAME `43e5b2cb` /
#: alp-sdk#1932) also moved in this range -- the commit's own subject
#: line ("...; render URI-shaped diagnostic paths") is its OTHER half.
#: alp-sdk#1909 makes `_uri()`/`to_sarif` render a proper URI reference
#: (`_is_windows_spelled` + `_path_to_uri_reference`) instead of a bare
#: filesystem path, and its own new docstring says this "Mirrors tan-cli's
#: `path_to_uri_reference` (alplabai/tan-cli#1111, python/tan/core/
#: uri_reference.py) -- ported rather than reimplemented from scratch".
#: tan-cli#1097/#1111/#1117/#1140 landed `tan/core/uri_reference.py` and
#: wired it into `validate_cmd.py`'s `_sarif_document`/diagnostic-v1
#: exporters well before this; that function's own docstring already
#: said "alp-sdk owes the same fix -- tracked as alp-sdk#1909, not fixed
#: here (a different repo, different release cadence)". alp-sdk#1932 is
#: alp-sdk paying that debt, one-directionally (alp-sdk copying tan, not
#: the reverse) -- confirmed by reading both bodies: alp-sdk's ported
#: copy uses the pre-tan-cli#1140 shape (`PureWindowsPath.as_uri()` /
#: `PurePosixPath.as_uri()` called directly, the deprecated stdlib method
#: tan-cli#1140 has since retired on tan's own side), which is fine --
#: alp-sdk is not obliged to track tan's later internal refinements, only
#: to reach the same URI-reference OUTPUT, which it now does for the same
#: inputs. Not counted as a fourth hand-port above: it is the SAME commit
#: as `alp_template.py`'s, just its other file. No port; hash re-pinned.
#:
#: The remaining EIGHT pinned paths (`scripts/sentinels.py`,
#: `scripts/alp_project_loader.py`, `scripts/alp_project_emit/{__init__,
#: bom_netlist,dts,native_sim,west_libs}.py`,
#: `scripts/alp_cli/validator.py`) are untouched in this range: each was
#: diffed byte-for-byte against `eff266b6` directly (`diff -q <ff27f179
#: blob> <eff266b6 blob>`), not inferred from a commit-touches-file log,
#: and all eight came back identical. Their `HAND_PORT_HASHES` literals
#: below are therefore UNCHANGED by this move.
#:
#: Upstream commits in range touching this table's files:
#:   - dbfa06bd feat(boards): generate the V2N/V2M pinctrl.dtsi + _defconfig from a supervisor-links metadata source (#655) (#1924)
#:   - eff266b6 feat(aen): make the on-module RTC and temperature sensor first-class, and correct what the module reports about itself (#1964)
#:   - 43e5b2cb fix(scripts): refuse non-integer min/max bounds; render URI-shaped diagnostic paths (#1932)
#: AUDITED RE-SYNC: `eff266b6` -> `15b2f32c` (tan-cli#1239/#1223, moved
#: alongside `PINNED_SDK_COMMIT` above -- both changed in this range).
#:
#:   - `scripts/alp_project_loader.py` (alp-sdk#1943): moves `TargetSpec`/
#:     `resolve_targets`/`npu_backend`/`accel_config` in from
#:     `scripts/alp_model/targets.py` (ADR-0028 prep, the eventual deletion
#:     of `alp_model`). INERT for `tan/planner/`: `project_loader.py`/
#:     `som_metadata.py` (the two tan-side hand-ports of this file) call
#:     none of the four new names, and the one docstring line they DO
#:     hand-port (the `resolve_soc_path()` callsite paragraph) is untouched
#:     by the move -- confirmed by diffing the two files directly, not
#:     inferred from the commit subject.
#:   - `scripts/gen_zephyr_board.py`: two commits, both ported.
#:     `bc83ce877` (alp-sdk#1988) reshapes `on-module-links.yaml`'s
#:     `rtc_alarm.risk` from a plain string into a per-part map
#:     (`{E8: "..."}`) -- tan's OWN independent fix for the same hazard
#:     (tan-cli#493, gating emission on a hardcoded `if part == "E8"`
#:     against the OLD string shape) went stale the moment this pin moved:
#:     `_aen_brd_i2c_dts()` called `_c_comment(alarm["risk"], "")` against
#:     a dict, crashing `--emit zephyr-board` for every AEN SKU with
#:     `AttributeError: 'dict' object has no attribute 'split'`
#:     (measured: `test_planner_emit_parity.py`'s in-process/subprocess
#:     comparison failed on all ~90 boards touching that code path, not
#:     just AEN ones, because the subprocess crash starved every mode
#:     after it). Re-pointed at `(alarm.get("risk") or {}).get(part)`,
#:     matching upstream's own fix exactly. `e4f2f60e4` (alp-sdk#655
#:     slice 2, #1947) adds `_v2n_dts()` (~190 lines) + `_v2n_part_display()`
#:     + the `_V2N_WDT0_*`/`_V2N_OPENAMP_TAIL` string tables, generating the
#:     V2N/V2M board `.dts` from the SoM preset + SoC JSON +
#:     `supervisor-links.yaml` -- the "future slice" this file's own
#:     docstring had flagged as deferred. Ported verbatim (the new content
#:     is prose/DTS string tables plus one regex-based part-display split,
#:     no invented logic) and wired into `emit_zephyr_board()`'s `v2n`/
#:     `v2n-m1` branch. MEASURED, not assumed:
#:     `test_the_in_process_engine_matches_alp_project_for_every_board_tree`
#:     -- 89 failed before either fix (crash on every board reaching
#:     `_aen_brd_i2c_dts`, plus a board-tree FILE SET mismatch on every
#:     V2N-family board missing its `.dts`) -- 0 failed after both,
#:     `tests/parity -q` (serial, to rule out the known
#:     `test_the_breadth_layer_still_covers_every_board` xdist artefact):
#:     767 passed, 8 skipped, 0 failed.
#: AUDITED RE-SYNC: `15b2f32c` -> `20fec7a7` (tan-cli#1248, moved alongside
#: `PINNED_SDK_COMMIT` above -- both changed in this range). ONE upstream
#: commit touches this table's files; every other `HAND_PORT_HASHES` source
#: re-hashed identically against the `20fec7a7` checkout, so only the
#: `gen_zephyr_board.py` literal below moves.
#:
#:   - `20fec7a7e` (alp-sdk#2036): `scripts/gen_zephyr_board.py` wires SoC
#:     I2C2 -- `e1m_i2c0`, portable `alp-i2c0` -- into the AEN board layer,
#:     because the SoM's own 24C128 manifest EEPROM sits on that bus.
#:     `_load_aen_on_module_links()` now requires an `e1m_i2c0` entry in
#:     `metadata/e1m_modules/aen/on-module-links.yaml`; the pinctrl dtsi
#:     gains a `pinctrl_i2c2` group (`I2C2_SCL_C`/`I2C2_SDA_C` on
#:     `P5_6`/`P5_7`, pinmux SCL then SDA, `input-enable;` +
#:     `bias-pull-down;`); the board `.dts` gains `&i2c2` at
#:     `I2C_BITRATE_STANDARD` plus the `alp-i2c0 = &i2c2;` alias.
#:     BEHAVIOURAL -- every AEN board tree's bytes move. Ported by applying
#:     the upstream diff (5 of 6 hunks clean; the sixth, inserting
#:     `_aen_e1m_i2c0_pinctrl_group()`, rejected only on blank-line context
#:     and went in by hand). MEASURED by extracting each function from both
#:     files: `_aen_pinctrl_dtsi`, `_aen_e1m_i2c0_pinctrl_group` and
#:     `_aen_e1m_i2c0_dts` are byte-identical to upstream's.
#:     `_load_aen_on_module_links` and `_aen_brd_i2c_dts` still differ, and
#:     their diff against upstream is line-for-line the one they already
#:     had at `15b2f32c` -- this port moved neither.
#:     KNOWN, PRE-EXISTING, NOT FIXED HERE: one of those two differences is
#:     a real gap, not a relocation shape. Upstream's
#:     `_load_aen_on_module_links` refuses a bare-string
#:     `rtc_alarm.risk` with a `ZephyrBoardEmitError` (alp-sdk#1988); tan's
#:     never got that check, so a pre-#1988-shaped `risk:` reaches
#:     `_aen_brd_i2c_dts`'s `(alarm.get("risk") or {}).get(part)` and
#:     raises `AttributeError` instead. The `eff266b6 -> 15b2f32c` paragraph
#:     above ported the reader half of #1988 and missed this half; this
#:     table hashes only the upstream side, so it could not see that.
#:     No `sdk_capability` floor for `e1m_i2c0`, deliberately: `rtc_alarm`
#:     is hard-required without one, and no released alp-sdk ships
#:     `on-module-links.yaml` at all (measured: absent at `v0.16.0`, the
#:     newest tag), so tan's AEN board emit already needs an unreleased
#:     checkout and a floor would guard nothing a real checkout can reach.
#:     One tan-only regression guard needed narrowing:
#:     `test_a_non_e8_aen_sku_includes_its_own_peripherals_overlay`
#:     (tan-cli#493) forbids any "E8" in a non-E8 AEN board tree, and the
#:     ported group comment cites its bench validation "on the E8" for every
#:     AEN part -- provenance for a family-scoped pad config (one
#:     `on-module-links.yaml` backs every AEN SKU), not an E8 silicon fact.
#:     The test scrubs exactly that citation string before scanning, and its
#:     `ensemble_e8` overlay check is untouched; the comment itself stays
#:     verbatim, since board-tree parity compares it byte-for-byte.
#:     UPSTREAM PROSE CONTRADICTION, ported verbatim and NOT reconciled here:
#:     the BRD_I2C group's comment calls `bias-pull-up` DSC=1 "a REAL
#:     pull-up", while the new `e1m_i2c0` comment says `bias-pull-up` gives a
#:     DEAD bus because `pinctrl_soc.h`'s encoding "reads inverted vs the
#:     Alif pad hardware". Each bus emits its own bench-validated value; only
#:     the explanations disagree, and reconciling them belongs to alp-sdk.
#:
#: Upstream commits in range touching this table's files:
#:   - 81a9d515 fix(gen): give the AEN memory-map overlap check the whole-device-alias exception aperture.py has (#2073) (#2089)
#:       `gen_zephyr_board.py`: `_aen_check_map_overlaps()` gains the
#:       whole-device-alias exception `classify_region()` already had -- a row
#:       whose extent equals the App MRAM window EXACTLY is excluded from the
#:       pairwise overlap comparison, and two such rows are refused outright
#:       rather than going uncompared. Ported. This ALSO retires a false claim
#:       tan carried verbatim: the old docstring said a "whole-window
#:       `mram_main` alias" was skipped, while the code only skipped a
#:       non-integer `base`. `mram_main.base` is still the literal "TBD" on
#:       E1M-AEN801/803 (alp-sdk#2053 resolved it, hit exactly this collision,
#:       and reverted), so the defect was LATENT in tan, never reached.
#:       Introduces `scripts/whole_device_alias.py`, relocated here as
#:       `tan/planner/whole_device_alias.py` and pinned in HAND_PORT_HASHES.
#:   - 80614020 fix(aen): correct the OSPI0 NOR and E1M-EVK encoder part identities (#2062, #2065) (#2087)
#:       `gen_zephyr_board.py`: the OSPI0 NOR + HyperRAM population clause is
#:       read from the SoM preset (`on_module.ospi_memories.ospi0`,
#:       `on_module.hyperram`) instead of the hardcoded Macronix/Winbond pair,
#:       via seven new helpers; `_aen_dts()` gains `sku_preset`. Ported.
#:       `alp_template.py`: one part number, `PEC12R-4222F-S0024` ->
#:       `PEC11R-4215K-S0024`, in `_derive_pin_doc_renames`'s docstring.
#:   - faefac36 feat(temperature): add portable <alp/temperature.h> for the on-module sensor (#2075)
#:       `gen_zephyr_board.py`: the aliases comment names `DT_ALIAS(alp_temp0)`
#:       instead of `DT_ALIAS(ambient_temp0)`. The alias VALUE itself comes from
#:       `on-module-links.yaml` (`alias: alp-temp0`), so only prose is ported.
#:   - a14c6c53 fix(aen): board-scope the TMP112 Kconfig collision instead of an app-level workaround (#2043) (#2070)
#:       `gen_zephyr_board.py`: `_aen_kconfig_defconfig()` emits `config TMP112`
#:       / `default n`, so upstream Zephyr's `tmp112_init()` does not collide at
#:       link time with alp-sdk's own `chips/tmp112/tmp112.c`. Ported verbatim.
#:   - 5a0f6483 fix(aen): resolve the I2C pinctrl pull-direction contradiction and scope the E8 bench citation to its own part (#2046) (#2068)
#:       `gen_zephyr_board.py`: RETRACTS the claim that `pinctrl_soc.h`'s
#:       pull-direction encoding "reads inverted vs the Alif pad hardware" (it
#:       does not -- `ALIF_PINCTRL_BIAS_CFG()` maps bias-pull-up -> DSC=1 and
#:       bias-pull-down -> DSC=2 unconditionally), and part-scopes the E8 bench
#:       citation through the new `e1m_i2c0.bench_validation` per-part map.
#:       Ported, together with the shape check that refuses a bare-string
#:       `bench_validation`. NOTE: this pin move is what closes the divergence
#:       recorded below as the BRD_I2C-vs-e1m_i2c0 contradiction -- upstream
#:       reconciled it, as that note said it must.
#:       The sibling `rtc_alarm.risk` shape check (alp-sdk#1988), missing in tan
#:       since the #1241 re-sync ported only the reader half, lands here too --
#:       that is tan-cli#1253, folded into this re-sync because it edits the
#:       same function.
#:
#: `81a9d515` -> `c81cb5db` (tan-cli#1269 flagged both sources at `0fe9958d`;
#: this pin move is the human half). TWO of the thirteen `HAND_PORT_HASHES`
#: sources changed in range, both ported:
#:
#:   - `scripts/gen_zephyr_board.py` (#2053, the same `mram_main.base ->
#:     0x80000000` commit as the mirror pin above): DOCSTRING ONLY.
#:     `_aen_check_map_overlaps` stops describing the whole-device-alias
#:     `TBD`-base skip and the App-MRAM-window exact-match exclusion as
#:     hypothetical ("once its `base` stops being `"TBD"`") and instead says
#:     #2053 already resolved it on every shipped AEN preset, while noting
#:     the skip itself stays live for any future preset that authors a
#:     `TBD` base. Ported verbatim into `zephyr_board.py::
#:     _aen_check_map_overlaps`. No emitted byte moves -- the code this
#:     docstring describes did not change upstream either.
#:   - `scripts/alp_template.py::validate()` (#2197, IMPLICIT-ENCODING
#:     drain): NO-OP PORT. `validate()` / `ValidateResult` / `_count_passed`
#:     -- the in-tree twister self-test this hunk's `env=`/`encoding=`
#:     change lives in -- explicitly did NOT relocate to `tan/planner/`
#:     (`template.py`'s own module docstring: "An SDK CI gate, not a
#:     customer path"). Confirmed by search, not assumed: no
#:     `subprocess.run` invoking `twister` exists anywhere under
#:     `tan/planner/`, `tan/core/`, or `tan/commands/` in this tree. The
#:     hash below still re-pins against the new upstream blob -- the point
#:     of a HAND_PORT_HASHES entry with no matching tan code is exactly to
#:     keep catching a FUTURE change to this source that isn't similarly
#:     inert, not to claim today's is.
#:
#: `c81cb5db` -> `79c834e65` (this change, alongside the mirror-table bump for
#: alp-sdk#2311/#2312 above). Of the ten HAND_PORT_HASHES sources, exactly two
#: changed in this range (`git diff --stat` per file, not assumed):
#:
#:   - `scripts/alp_project_loader.py` (alp-sdk#2312, `bf602754a`) -- NO PORT
#:     NEEDED: adds `vela_memory_mode`/`vela_system_config`/
#:     `vela_vendor_system_config`/`vela_vendor_config_filename` to
#:     `TargetSpec` and the matching `_soc_targets` split by
#:     `system_config_requires_vendor_config`. `tan.model.targets.TargetSpec`/
#:     `_soc_targets` (NOT a `tan/planner/` file -- this hand-port's tan
#:     counterpart lives in `tan/model/`, a wholly different subsystem from
#:     `project_loader.py`/`som_metadata.py`) already carry the identical
#:     fields and the identical fail-closed split (`_vela_profile`) -- alp-sdk's
#:     own new docstring says so verbatim ("mirrors tan-cli's `TargetSpec.
#:     vela_memory_mode`" / "vela_system_config` / `vela_vendor_system_config`
#:     split, alp-sdk#2312"): alp-sdk is catching up to tan here, not the
#:     reverse.
#:   - `scripts/gen_zephyr_board.py` (alp-sdk#2288, `b1b89a659`) -- BEHAVIOURAL,
#:     and PORTED into `tan/planner/zephyr_board.py` in this change: BRD_I2C
#:     (RIIC8) on the V2N/V2M `m33_sm` board moves to the Cortex-A55/Linux
#:     side, so the CM33's `_v2n_dts`/`_v2n_defconfig` templates now leave
#:     `&i2c8` `status = "disabled"` with no alias and no pinctrl/clock-
#:     frequency/status lines (`_v2n_dts`), and `_v2n_defconfig` asserts
#:     `brd_i2c.get("status") != "disabled"` (inverted from the old
#:     `!= "enabled"`) and drops `CONFIG_I2C=y` -- SPI-only supervisor bridge
#:     now. Applied line-for-line (only the relocation's own `is_tbd` ->
#:     `_is_tbd` rename differs). MEASURED: `tests/parity/
#:     test_planner_emit_parity.py` was 25 failed before this port (every V2N/
#:     V2M board tree + the byte-for-byte scaffold check) and 0 failed/865
#:     passed after, bound to this same `79c834e65` checkout.
#:
#: `79c834e65` -> `34c11c9de` (tan-cli#1278, alongside the mirror-table bump
#: above). Of the thirteen HAND_PORT_HASHES sources, exactly five changed in
#: range (`git diff --stat` per file, not assumed; `sentinels.py`,
#: `whole_device_alias.py`, `diagnostic_format.py` and the other four
#: `alp_project_emit/` files re-hashed byte-identical). No source was added or
#: retired, so HAND_PORT_SOURCES and `test_hand_port_tan_side.py`'s three
#: tables are unchanged -- every key above is still in exactly one of them:
#:
#:   - `scripts/alp_project_loader.py` (#2024, `29df99f9e`) -- BEHAVIOURAL,
#:     PORTED into `som_metadata.py::resolve_memory_map`: every DERIVED
#:     memory row now states `write_authority` (`customer_runtime` for SoC
#:     `memory_regions` and SRAM/TCM banks, `composite` for the whole-MRAM
#:     alias), because som-preset v2 makes the field required rather than
#:     defaulted (ADR-0034 clause 4). Reaches `system-manifest.yaml`'s memory
#:     pane -- 24 oracle goldens, see PINNED_SDK_COMMIT above.
#:     `test_derived_memory_write_authority.py`.
#:   - `scripts/gen_zephyr_board.py` -- three commits, PORTED into
#:     `zephyr_board.py`: `cc839f464` (#915) BEHAVIOURAL for emitted text --
#:     `_AEN_OSPI_XIP_GAP`, which `_aen_ospi_device_state` interpolates into
#:     the generated AEN board tree's OSPI/MRAM comments, now says
#:     `flash_ospi_alif.c`'s `flash_driver_api` exists but never calls the
#:     XIP enable, instead of "ships no flash_driver_api" (zephyr-board bytes
#:     only; the planner oracle captures no `zephyr-board` mode).
#:     `a2228e2e8` (#1948) and `29df99f9e` (#2024) are DOCSTRING ONLY: V2M101
#:     now sets `topology.m33_sm.openamp_ipc` too (the flag reader is
#:     unchanged; the board-tree delta is metadata-driven), and the schema
#:     citation moves to `som-preset-v2`. `test_zephyr_board_openamp_ipc.py`.
#:   - `scripts/alp_template.py` (#866, `423e0100d`) -- BEHAVIOURAL, PORTED:
#:     `_cmake_core_map`/`_substitute_cmake_core` and their call in
#:     `render_to_envelope` are DELETED (the CMakeLists `--core` literal they
#:     rewrote no longer exists in any example), from `template.py`/
#:     `template_rewrite.py`, plus the matching docstring edits in
#:     `template_pins.py`. `validate()`'s new `gen_example_alp_conf`
#:     pre-generation is NOT ported: `validate()` is alp-sdk's twister
#:     self-test and never relocated (same no-op reasoning as `#2197` above).
#:   - `scripts/alp_project_emit/hw_info.py` (#866) -- COMMENT ONLY, ported
#:     verbatim (no longer cites the retired zephyr-conf CMakeLists pattern).
#:   - `scripts/alp_cli/validator.py` -- `169a9be38` (#2328) switches
#:     `_load_metadata_yaml` to `fast_safe_load` and `35879bf0b` (#2615) adds
#:     camera-connector checks. NO TAN PORT: the only part of this file tan
#:     carries is `load_board_schema`/`iter_schema_errors` in `loader.py`
#:     (HAND_PORT_NO_TAN_FILE_PAIRING), which neither commit touches, and
#:     `tan validate` spawns the bound SDK's own `scripts/validate_board_yaml.py`
#:     (`validate_cmd.VALIDATOR_SCRIPT`), so it picks up #2615 from the SDK.
#:
#: `34c11c9de` -> `ac0e2a5e0` (tan-cli#1309, alongside the mirror-table bump
#: above). Of the thirteen HAND_PORT_HASHES sources tracked until now
#: (`gen_zephyr_board.py`, `sentinels.py`, `whole_device_alias.py`,
#: `alp_project_loader.py`, `alp_template.py`, the six `alp_project_emit/`
#: files, `alp_cli/diagnostic_format.py`, `alp_cli/validator.py`), exactly
#: three changed in range (`git diff --stat 34c11c9d..ac0e2a5e` per file; the
#: other ten re-hashed byte-identical). ONE source is ADDED, so the table is
#: now fourteen: `scripts/alp_project.py`, which `tan/planner_emit.py`
#: hand-ports (its `_run_v2_per_core_emit`/`main()` emit dispatch) but which
#: no table tracked -- the gap that let the `dts-overlay` M33-ownership
#: append below ship unported. It is a key in HAND_PORT_HASHES and in
#: `test_hand_port_tan_side.py`'s HAND_PORT_TAN_SIDE (paired with
#: `tan/planner_emit.py`); it is NOT in HAND_PORT_SOURCES, whose keys are
#: `tan/planner/`-relative and whose coverage walk (`tan/planner/**.py`)
#: cannot name a file outside that package. Every other key above is still in
#: exactly one of the tan-side tables, and every tan file they name still
#: holds its port:
#:
#:   - `scripts/gen_zephyr_board.py` -- three commits, all BEHAVIOURAL for the
#:     emitted V2N/V2M `m33_sm` board tree, PORTED into `zephyr_board.py`:
#:     `5a46a9ec8` (#2673) -- new `_v2n_assignable_m33`/
#:     `_v2n_assignable_pinctrl`/`_v2n_assignable_dts`: every
#:     `core-ownership.yaml` `assignable:` instance with an `m33:` block is
#:     declared `status = "disabled"` with its pinctrl group, PFC codes from
#:     the SoC JSON's `linux_dt` via the mirrored `ownership.instance_pfc`
#:     (upstream imports `alp_orchestrate.ownership`; tan imports
#:     `.ownership`). `ec4e63dad` (#2679) -- the CM33 `wdt0` node
#:     (`renesas,rzv-wdt`, disabled) and the `alp-wdt0` alias from the SoC
#:     spec's `m33_sm` `watchdog` block, refusing a spec with none; the three
#:     `_V2N_WDT0_*` prose tuples are deleted. `53eeda84d` (#2695) -- an
#:     optional `gd32-pads` node (`alp,gd32-pads`: swdio/swclk/nrst/attn) and
#:     the matching GPIO-controller enable, when the links declare
#:     `gd32_pads`. Zephyr-board bytes only; the planner oracle captures no
#:     `zephyr-board` mode, so `test_planner_emit_parity.py`'s board-tree
#:     test is what measures it. `test_zephyr_board_assignable_m33.py`,
#:     `test_zephyr_board_v2n_gd32_pads_and_wdt.py`.
#:   - `scripts/alp_project_loader.py` (`8c5e1e23f`, #2678) -- BEHAVIOURAL,
#:     PORTED into `som_metadata.py::resolve_capabilities`: `gpu2d` is now
#:     the silicon variant's `optional_features.gpu_mali_g31` (a per-die
#:     fact: four of the eight RZ/V2N dies are fused without the Mali-G31),
#:     overriding the SoC-level block. `test_capabilities_gpu2d_per_die.py`.
#:   - `scripts/alp_project_emit/__init__.py` (`ac62fdc6c`, #2653) --
#:     BEHAVIOURAL, PORTED: `"ina228": ("I2C",)` joins `_CHIP_SUBSYSTEMS`,
#:     which tan keeps in `slugs.py` (`test_hand_port_tan_side.py` pairs this
#:     source with both files for exactly that reason); tan's
#:     `project_emit/__init__.py` needs no edit.
#:   - `scripts/alp_project.py` (two commits; newly tracked) --
#:     `5a46a9ec8` (#2673) BEHAVIOURAL, PORTED into
#:     `tan/planner_emit.py::_render_dts_overlay`: `--emit dts-overlay`
#:     appends `project_m33_overlay(project, core)[0]`
#:     (the `&<label> { status = "okay"; }` + alias block enabling the nodes
#:     board.yaml `ownership:` assigns to the M33) in BOTH the `--core`-scoped
#:     and unscoped paths, and maps an `OrchestratorError` to a refusal
#:     (`PlannerEmitError`). `8d17d15b7` (#2674) adds the
#:     `linux-ownership-dts` project-wide emit mode, NOT ported here; tan's
#:     `planner_emit.py` does not serve it (its renderer is the mirrored
#:     `linux_ownership.py`, compared at library level by
#:     `test_planner_emit_parity.py`).
#:     `tests/planner/test_dts_overlay_m33_ownership.py`.
#: AUDIT `ac0e2a5e` -> `2d2a8533` (tan-cli#1216), the two hand-ports that moved:
#:   - `scripts/gen_zephyr_board.py` (alp-sdk#2747, #2685) -- PORTED into
#:     `tan/planner/zephyr_board.py` by a 3-way merge of the upstream delta
#:     (function-placement conflict resolved by hand): V2N `supported:` lists only gpio/spi, sci0 RXD
#:     `bias-pull-up`, the RAM console node + `zephyr,ram-console` chosen,
#:     OpenAMP window tokens from the SoC's `openamp_carveout`
#:     (`_openamp_subst`, `_ram_console`), the ATTN TINT-slot route, and
#:     `_v2n_defconfig(links, soc_spec)` with the RAM-console Kconfig.
#:   - `scripts/alp_project.py` (alp-sdk#2771) -- PORTED already: its
#:     `--emit dts-overlay --core` now calls `_slice_dts_overlay`, which is
#:     what `planner_emit._render_dts_overlay` does for `--core`, and the
#:     shared `_v1_shaped_project` is the one `planner_emit` now reuses.
#: AUDIT `2d2a8533` -> `030de105` (tan-cli#1401): NO hand-port source changed in
#: range (`git diff --stat 2d2a8533 030de105 -- scripts/gen_zephyr_board.py
#: scripts/alp_project.py scripts/alp_project_emit scripts/alp_template.py
#: scripts/alp_project_loader.py scripts/sentinels.py scripts/whole_device_alias.py
#: scripts/alp_cli` is empty), and every `HAND_PORT_HASHES` entry re-hashes
#: unchanged at `030de105`, so only the pin moves.
#: AUDIT `030de105` -> `6159a7b1` (tan-cli#1216): ten hand-port sources changed
#: in range, all re-hashed in `HAND_PORT_HASHES`. Ported: the E1M-NX9101 removal
#: (#2782) -- `_SKU_FAMILY` / `_sku_family` lose `NX9` in `som_metadata.py` and
#: `zephyr_board.py`'s `_sku_family_slug`, `slugs.py`'s `_CHIP_SUBSYSTEMS` loses
#: `pca9451a`, and the `imx93` west token went with `libraries.py` (above). The
#: `alp_project_emit/hw_info.py` `metadata_root` parameter was already ported
#: (alp-sdk#1964; tan's is required, not optional). `alp_project.py`'s
#: `--core` routing through `_slice_hw_info_h` / `_slice_west_libraries` is
#: ported in `planner_emit.py` (see the mirror note above). The rest
#: (`alp_cli/*`, `alp_template.py`, `native_sim.py`, `alp_project_loader.py`
#: comments) are doc-wording only.
#:
#: AUDIT `6159a7b1` -> `c4eb27645` (tan-cli#1427): no hand-port source changed in
#: range; all `HAND_PORT_HASHES` re-computed at `c4eb27645`, unchanged.
#:
#: AUDIT `0dee99fb5` -> `183b05509` (tan-cli#1393): one hand-port source changed,
#: re-hashed in `HAND_PORT_HASHES`.
#:   - `scripts/alp_cli/validator.py` (`183b05509`, #2736) -- camera connector
#:     checks. Nothing to port: tan spawns the SDK validator, and its hand-port
#:     of this file is only `load_board_schema`/`iter_schema_errors` (in
#:     `loader.py`), neither of which changed.
#: Also ported here, from the `c4eb27645` -> `0dee99fb5` range:
#:   - `scripts/alp_project.py` (`ed57bd025`, #2791) -- `--emit cmake-args`
#:     turns an `OrchestratorError` (an unbuildable `cameras:` entry) into one
#:     refusal line. `tan generate --target cmake-args` renders in-process, not
#:     through the SDK validator, so `planner_emit._render_per_core` maps it to
#:     `PlannerEmitError` rather than letting `CameraSelectError` escape.
#:   - `scripts/gen_zephyr_board.py` (#2784) -- the power-node port gains the
#:     tan-cli#591 floor: a bound checkout without `on-module-links-v2` raises
#:     `SdkTooOldError` (`aen.som_power_domains`), not the schemaVersion
#:     authoring error that blames `on-module-links.yaml`.
#:
#: AUDIT `183b05509` -> `a5a137c7b` (tan-cli#1393): two hand-port sources changed.
#: `scripts/gen_zephyr_board.py` (#2795) -- PORTED: `_aen_som_power_dts` now
#: emits the `&pinctrl { pinctrl_som_power: ... }` group (`group0` with
#: `pinmux` = every output control pad of the SKU's present domains, sorted,
#: `PIN_P<port>_<pin>__LPGPIO` for port 15 else `__GPIO`; `input-enable;`
#: `input-schmitt-enable;`) ahead of the `/ { som-power }` node, and the node
#: gains `pinctrl-0 = <&pinctrl_som_power>; pinctrl-names = "default";`.
#: `scripts/alp_cli/validator.py` -- docstring-only (`camera_connector_problems`
#: follow-up note); tan spawns the SDK validator, nothing to port. Also in range
#: and needing no port: `on-module-links.yaml` v2 `power_domains` gains
#: `dependents[].kind: phy_refclk` (schema enum) and the `deep_power_down_cmd`
#: -> `hold_reset` default_action change; tan reads that YAML through the
#: existing `power_domains` loader and the enum is validated by the SDK schema,
#: so `_aen_som_power_dts` already renders them. `alp,dependents` now lists
#: `"phy_refclk"` on the ethernet-PHY domain.
#: `5a612e24` -> `1d20103b`: no hand-port source moved; hashes unchanged.
#: AUDIT `84a6e0d21` -> `64481b8e9` (tan-cli#1525): one hand-port source moved.
#: `scripts/gen_zephyr_board.py` (alp-sdk#2831) -- PORTED: `_load_aen_wired_lpgpio_pads`
#: reads `wired_lpgpio_pads:` of `on-module-links.yaml` (refusing a pad outside
#: P15_0..P15_7) and `_aen_som_power_dts` emits `alp,wired-lpgpio-pads = <..>;`
#: (with a comment naming the nets) inside the `alp,som-power` node. The planner
#: oracle re-captured byte-identical (it does not render the Zephyr board);
#: `scaffold_byte_parity.py` 10/10 (no `templates/**`/`examples/**` change).
#: AUDIT `64481b8e9` -> `7584a3562` (tan-cli#1541): no hand-port source moved;
#: hashes unchanged. The range's new `scripts/*.py` (`bump_version.py`,
#: `check_abidiff.py`, `check_version_doc_sync.py`) are SDK-only gates nothing in
#: `tan/planner/` imports.
#: AUDIT `7584a3562` -> `84132b98a` (alp-sdk `v0.17.0`, tan-cli#1258): no hand-port
#: source moved; hashes unchanged. The range's two `scripts/*.py` edits
#: (`check_cross_platform.py`, `select_aen_twister.py`) are SDK-only gates.
#: AUDIT `84132b98a` -> `65583f78a` (tan-cli#1569): two hand-port sources moved,
#: both ported by hand into the modules the table names.
#: `scripts/gen_zephyr_board.py` -> `tan/planner/zephyr_board.py`: the AEN
#: SRAM0 bounds/overlap check for RAM-class `memory_map` rows (`sram_ipc`), the
#: CMSDK watchdog dtsi include on E4/E8, the `&gpioN` status-okay block for
#: SoM power-domain pads, and the V2N OpenAMP tail's `ipc0` (`alp,ipc-v2n-rpmsg`)
#: node replacing `mbox_consumer`. `scripts/alp_project_emit/west_libs.py` ->
#: `tan/planner/project_emit/west_libs.py`: Mender is now a standalone west
#: project (`_OTA_PROVIDER_WEST_PROJECTS`), never a `name-allowlist` entry.
#: Verified, not assumed: the planner oracle re-captured at this commit passes
#: byte-for-byte against tan's own emit under `tests/parity/`.
#: AUDIT `65583f78a` -> `a70eec741` (tan-cli#1585): two hand-port sources moved,
#: both ported by hand and each pinned by a test in
#: `tests/planner/test_resync_alp_sdk_a70eec74.py`.
#: `scripts/gen_zephyr_board.py` -> `tan/planner/zephyr_board.py`: an AEN
#: `storage` partition whose `memory_map` region excludes the core
#: (`accessible_from`) is kept but emitted `status = "disabled"`
#: (`_aen_unowned_partitions`, only on disjoint-slot0 layouts); E8 boards emit
#: `&lptimer0 { status = "disabled"; }` (per-app timer); E8 M55-HE boards
#: include `alif/ensemble_e8_he_peripherals.dtsi`; the V2N CM33 tree chooses
#: `zephyr,entropy = &gd32_trng` and declares the `alp,gd32-trng` node (#2951).
#: `scripts/alp_project_emit/dts.py` -> `tan/planner/project_emit/dts.py`:
#: `_parse_board_macros` drops `#ifdef ALP_<BOARD>_HW_REV_<REV>` ... `#endif`
#: blocks so only the un-guarded base routes are read.
#:
#: KNOWN DELIBERATE DIVERGENCE (tan-cli#1593): upstream's `_aen_routed_uart_pins`
#: in `scripts/gen_zephyr_board.py` reads `aen/uart-flow-control.yaml` for every
#: routed UART; tan's `_aen_uart_flow_control` reads it only when a route sets
#: `rts_pad`/`cts_pad`. alp-sdk v0.18.0 does not ship the file, and the stock
#: `e1m-evk` preset routes UART1, so reading it always broke that released SDK.
#: With the file present the output is byte-identical. Keep this on a re-sync.
#: AUDIT `94725ffb1` -> `0d2018149` (tan-cli#1634): one hand-port source moved.
#: `scripts/alp_cli/validator.py` -> `tan/core/board_validator.py`:
#: alp-sdk#3193 made CSI-2 lane polarity a camera-module property, so
#: `camera_connector_problems` no longer checks a connector's `lane_polarity`
#: length (the field left `camera_connectors:` in both schemas).
#: AUDIT `0d2018149` -> `023002f0b` (tan-cli#1650): no hand-port source moved
#: (every `HAND_PORT_HASHES` value is unchanged); the pin moves with
#: `PINNED_SDK_COMMIT`. `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put
#: (`scripts/strict_loaders.py` unchanged in range).
#: AUDIT `023002f0b` -> `f35b289ba` (alp-sdk `v0.19.0-rc2`, tan-cli#1688): no
#: hand-port source moved; `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#: AUDIT `f35b289ba` -> `a73f2cd12` (alp-sdk `dev`, tan-cli#1665): no hand-port
#: source moved; `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#: AUDIT `a73f2cd12` -> `10bf23b10` (alp-sdk `dev`, tan-cli#1631): one hand-port
#: source moved. `scripts/gen_zephyr_board.py` -> `tan/planner/zephyr_board.py`
#: (alp-sdk#3274): `_AEN_I2C_CLOCK_DEFAULT` puts `configdefault
#: I2C_DW_CLOCK_SPEED` / `default 100` ahead of the LOG_MODE block in every AEN
#: `Kconfig.defconfig`. Pinned by
#: `tests/planner/test_resync_alp_sdk_10bf23b1.py`.
#: `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#: AUDIT `10bf23b10` -> alp-sdk `v0.19.0-rc3` (tan-cli#1754): no hand-port source
#: moved; `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#: AUDIT alp-sdk `v0.19.0-rc3` -> `d844ebbfe` (alp-sdk `dev`, tan-cli#1791): one
#: hand-port source moved. `scripts/alp_cli/validator.py` ->
#: `tan/core/board_validator_compat.py` (alp-sdk#3308): `usb_host` and
#: `usb_device` are aliases of the SoC's `usb` entries, so `ALP-B010` accepts
#: them. Pinned by
#: `tests/commands/test_validate_inprocess_engine.py::test_soc_kind_matching_rules`.
#: `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#: AUDIT `d844ebbfe` -> `76da4ef2e` (alp-sdk `dev`, tan-cli#1812): three
#: hand-port sources moved.
#: `scripts/alp_project_loader.py` -> `tan/planner/project_loader.py`
#: (alp-sdk#3314): a board preset comes back with `populated:` as the project's
#: carrier `hw_rev:` has it, so the carrier netlist drops the parts the
#: revision does not have. A bad override is an `OrchestratorError`, not
#: `sys.exit`. `som_metadata.py` needs no change.
#: `scripts/gen_zephyr_board.py` -> `tan/planner/zephyr_board.py`
#: (alp-sdk#3315): the CAN-FD comment in the V2N CM33 board devicetree.
#: `scripts/gen_board_header.py` (alp-sdk#3314): NOT ported. The change
#: `#undef`s a removed route's `BOARD_*` alias in the generated header, and tan
#: writes no header. The functions tan hand-ports from this file into
#: `sdk_compat.py` did not change, and `project_emit/dts.py` reads the new
#: header to the same overlay as upstream.
#: `STRICT_LOADERS_PINNED_SDK_COMMIT` stays put.
#: AUTOMATED RE-SYNC (hand-port / HAND_PORT_HASHES): `76da4ef2` -> `a911e709`, proposed by
#: `python/scripts/planner_resync.py`. THIS BLOCK IS MACHINE-WRITTEN and
#: records only WHAT moved -- it makes no claim about behaviour, and no
#: claim that anything was audited. Replace it with the audited narrative
#: (which of the commits below are behavioural, what was ported, what was
#: re-measured rather than taken on a subject line) before merging. That
#: narrative is the reviewer's job and is the reason this PR does not
#: auto-merge.
#:
#:   no hand-port source moved in this range; hashes unchanged
#:
#: Upstream commits in range touching this table's files:
#:   (none)
HAND_PORT_PINNED_SDK_COMMIT = "a911e7095034d2141d8a490ceca53af577bf05f5"  # alp-sdk dev -- tan-cli#1812

#: sha256 of every alp-sdk source file a `tan/planner/**` module was
#: hand-ported from OUTSIDE `scripts/alp_orchestrate/`, keyed by its
#: alp-sdk-relative path -- NOT by filename: `project_loader.py` and
#: `som_metadata.py` are both ported out of the SAME
#: `scripts/alp_project_loader.py`, so a filename-keyed table (like
#: PINNED_HASHES above, where the relocation is 1:1) cannot hold this.
#:
#: `scripts/sentinels.py` is in THIS table but deliberately NOT in
#: HAND_PORT_SOURCES: it has no `tan/planner/` file of its own to name. Its
#: one function is hand-copied INTO another module --
#: `zephyr_board.py::_is_tbd`, the relocated spelling of `sentinels.is_tbd`
#: (alp-sdk #1048), which upstream imports from both `scripts/` and
#: `alp_orchestrate/` and which would otherwise cost a whole tracked module
#: for three lines. `slugs.py:42` sets the same precedent with its own
#: `_is_tbd`. Tracking the SDK-side hash anyway is the point: without it, an
#: upstream change to what counts as the `TBD` sentinel (the normalisation is
#: currently case- and surrounding-whitespace-insensitive, exact-match only)
#: would drift both copies silently, and neither this table nor
#: `test_every_planner_module_is_tracked_or_declared_exempt` -- which only
#: walks files that exist under `tan/planner/` -- would say a word. Verified
#: byte-identical between `ccd34f06` and `7d58ef32` (1186 bytes,
#: `54c0b5c4...`), so pinning it here at HAND_PORT_PINNED_SDK_COMMIT re-freezes
#: nothing unaudited.
#:
#: `scripts/alp_cli/faultdecode.py`, `.../validate.py`, `.../new_som.py`,
#: `.../doctor.py`, `.../explain.py`, `.../monitor.py`, `.../model.py` --
#: the seven sources this paragraph used to track alongside
#: `diagnostic_format.py`/`validator.py` (tan-cli#560 review, blocker 2 /
#: minor 2) -- are RETIRED as of `722320a1` (tan-cli#996, see the pin's own
#: comment above): alp-sdk `210e9fed` (#1367/#1368, "finish the alp_cli
#: retirement") deletes all seven outright, each superseded by a released,
#: native tan-cli v0.6.0 port with no in-repo caller left upstream. Their
#: tan-side counterparts are unaffected and keep working
#: (`validate_cmd.py`, `new_som_cmd.py`, `doctor_cmd.py`/
#: `doctor_libraries.py`, `error_catalog.py`, `monitor_cmd.py`,
#: `model_cmd.py`, `faultdecode.py`/`faultdecode_cmd.py`) -- what is retired
#: is only the AUDIT, because there is no longer an alp-sdk source on the
#: other end of it. `test_hand_port_tan_side.py`'s
#: `HAND_PORT_TAN_SIDE`/`HAND_PORT_NO_TAN_FILE_PAIRING`/
#: `_PAIRING_MAY_ONLY_CONTAIN` drop the matching entries in this same
#: change, per that file's own "drop them in the same change that dropped
#: the pin" rule. `scripts/alp_cli/model.py` genuinely retires this time --
#: contrast the `88318e75` paragraph above, where the SAME retirement was
#: attempted prematurely (tan-cli#791) against `eb96112b`, where the file
#: was still live; `722320a1` is past `210e9fed` landing for real, measured
#: by `git diff --stat 88318e75..722320a1 -- scripts/alp_cli/model.py`
#: reporting a pure deletion, not a rename.
#:
#: `scripts/alp_cli/diagnostic_format.py` and `scripts/alp_cli/validator.py`
#: remain (see the `88318e75 -> 722320a1` paragraph above for what changed
#: in each): `diagnostic_format.py`'s hand-port is the ~150-line region
#: inside `tan/commands/validate_cmd.py` named in
#: `HAND_PORT_NO_TAN_FILE_PAIRING`; `validator.py`'s is
#: `load_board_schema`/`iter_schema_errors`, hand-ported into
#: `tan/planner/loader.py` (that file's own docstring: "RELOCATED from
#: alp-sdk's scripts/alp_cli/validator.py, the last module-scope import this
#: file made across the repo boundary") -- `loader.py` itself is already
#: tracked in `PINNED_HASHES` above (its main body relocated from
#: `scripts/alp_orchestrate/loader.py`), the same split-heritage shape
#: `sentinels.py` set the precedent for -- AND, since tan-cli#270, the whole
#: file in `tan/core/board_validator*.py` (the in-process `tan validate`
#: engine, with `diagnostic.py`, `yaml_pos.py` and `validate_board_yaml.py`
#: pinned beside it). None of these lives under `tan/planner/` itself, so none
#: is in `HAND_PORT_SOURCES` below; `test_hand_port_tan_side.py`'s
#: `HAND_PORT_TAN_SIDE` is where their tan files are named.
HAND_PORT_HASHES: dict[str, str] = {
    "scripts/gen_zephyr_board.py": "10f97e2405002ac71d84ae67d55355ad1cd35bdb5f8e02130ca5c3f5c7e35e30",
    "scripts/sentinels.py": "54c0b5c4211a638f1a6141340e76b2bc7e32935b8c61ba5e8948e2da1ab81d9c",
    "scripts/whole_device_alias.py": "a38abb18da876dfcb95edf7332a2a057bcf16da524f2fa9b7b367a00222756f5",
    "scripts/alp_project_loader.py": "9c404e4153bcff653ec9f148734a14ebc1d384bc9196d7a62d9529b7b9f7173a",
    "scripts/alp_template.py": "d700c9a7a0039f3fa3b2f0a7d2ce410a647301d3261ee6140118f416b6ea2b35",
    "scripts/alp_project_emit/__init__.py": "e8d8d4ed3ecc3f2fa1b74d4f8f7dd517f2dda3b6739a1c379ed0dfe63a15e16a",
    "scripts/alp_project_emit/bom_netlist.py": "bf9082ae8255b68ace7aaaeb8af9bf7960a1af378fc54e6a0e0deae0fad697b6",
    "scripts/alp_project_emit/dts.py": "bd0bf5c273ded44f91e5bd3937334f17b23455c4e8600fc64792681f6c00e1ab",
    "scripts/alp_project_emit/hw_info.py": "32704dc96f2e07f1dd4e5d409c14340eb6a8169dbb52f6110cfa6501e1ba6b4f",
    "scripts/alp_project_emit/native_sim.py": "e722349beee38bdf90156edf537e2a3bd93a7865bb1a42a18a03e32d84ae42ca",
    "scripts/alp_project_emit/west_libs.py": "3f23a5f3149c823f246a63117eb4912f05060fad958b231b578b8b73dcb1cbff",
    "scripts/alp_cli/diagnostic_format.py": "4008a7e362c0e3260653c78de377e686387ccdd91618d7cecbc859e21990c45c",
    "scripts/alp_cli/validator.py": "d4b91cce842e95d32b73d6912913df84182be3adbd301b19ec5311cea6310b70",
    "scripts/alp_cli/diagnostic.py": "6a96eb120d73640196cefbd30d13e40a515d00d11368e440123594189cd16d96",
    "scripts/alp_cli/yaml_pos.py": "c83580d86a8f2bc575e20b44f4893847a6a08f765774861f2d29a8bd61ae5b74",
    "scripts/validate_board_yaml.py": "91e06880f068447f98a2c68f1ffb4b6da29c18d2fcadfa0232d982e6612557d4",
    "scripts/alp_project.py": "556900352273fa4e60f076bdfedc94ffe305f7a1d704d87df00f97621f6d5f67",
    "scripts/board_designator.py": "139c673653f7e332776069855999cc9ae7346f7c9316e0e48ecfeb69b8bdd813",
    "scripts/gen_board_header.py": "277fe3a8fd4fb448b038b407747c3ff223e803f83fd1c54299f83ec1d81706b8",
}

#: `tan/planner/`-relative path -> the alp-sdk-relative source path it was
#: hand-ported from (a key into HAND_PORT_HASHES). Doubles as the coverage
#: list `test_every_planner_module_is_tracked_or_declared_exempt` checks
#: every on-disk `tan/planner/**.py` file against.
HAND_PORT_SOURCES: dict[str, str] = {
    "zephyr_board.py": "scripts/gen_zephyr_board.py",
    "project_loader.py": "scripts/alp_project_loader.py",
    "som_metadata.py": "scripts/alp_project_loader.py",
    "template.py": "scripts/alp_template.py",
    # tan-cli#1142: template.py was 2206 lines against MODULE_CAP=800 and was
    # split into two sibling modules -- both are this SAME hand-port, not a
    # second one, the same many-to-one shape alp_project_loader.py already
    # has two rows below.
    "template_pins.py": "scripts/alp_template.py",
    "template_rewrite.py": "scripts/alp_template.py",
    "project_emit/__init__.py": "scripts/alp_project_emit/__init__.py",
    "project_emit/bom_netlist.py": "scripts/alp_project_emit/bom_netlist.py",
    "project_emit/dts.py": "scripts/alp_project_emit/dts.py",
    "project_emit/hw_info.py": "scripts/alp_project_emit/hw_info.py",
    "project_emit/native_sim.py": "scripts/alp_project_emit/native_sim.py",
    "project_emit/west_libs.py": "scripts/alp_project_emit/west_libs.py",
    # tan-cli#1265: upstream's source is the FLAT `scripts/whole_device_alias.py`
    # (alp-sdk#2073), not a `scripts/alp_orchestrate/` module, so it belongs in
    # this table rather than PINNED_HASHES even though its tan counterpart sits
    # beside the relocated mirror. Unlike `sentinels.py` -- which is in
    # HAND_PORT_HASHES with NO row here, because its one function is inlined as
    # `zephyr_board.py::_is_tbd` -- this one keeps a file of its own: two
    # modules need the predicate (`aperture.py` twice, `zephyr_board.py` once),
    # and keeping a single spelling is the whole point of alp-sdk#2073.
    "whole_device_alias.py": "scripts/whole_device_alias.py",
    # strict_loaders.py is intentionally NOT in HAND_PORT_HASHES -- see the
    # STRICT_LOADERS_* block below for why it needs its own pin/root/test
    # rather than joining this bundle.
    "strict_loaders.py": "scripts/strict_loaders.py",
}

#: Hand-port sources ported AHEAD of HAND_PORT_PINNED_SDK_COMMIT: alp-sdk-
#: relative path -> (the alp-sdk commit the port was audited against, the
#: file's sha256 there). A file only goes in HAND_PORT_HASHES once the pin
#: reaches a commit that has it -- before that, the pinned checkout has no such
#: file, so a HAND_PORT_HASHES row would red the hand-port test and make
#: `planner_resync.py` refuse the whole run ("absent" at the pin).
#:
#: Currently empty: `scripts/board_designator.py` (alp-sdk#3155, tan-cli#1600)
#: and `scripts/gen_board_header.py` (alp-sdk#3163, tan-cli#1601 / #1609) both
#: graduated into HAND_PORT_HASHES when the pin reached `3dd74f6e0`. Both are
#: hand-ported INTO `tan/planner/sdk_compat.py` (no tan file of their own, so
#: no HAND_PORT_SOURCES row).
#:
#: `test_hand_ports_ahead_of_the_pin_graduate_when_the_pin_reaches_them` reds
#: as soon as the bound HAND_PORT checkout carries one of these files (or, for
#: a file in HAND_PORT_AHEAD_OF_PIN_BASE, a version other than the pinned
#: one), so the pin move cannot leave it untracked.
HAND_PORT_AHEAD_OF_PIN: dict[str, tuple[str, str]] = {
}

#: HAND_PORT_AHEAD_OF_PIN sources that ALREADY exist at
#: HAND_PORT_PINNED_SDK_COMMIT: path -> (the pin the hash was taken at, the
#: file's sha256 there). While HAND_PORT_PINNED_SDK_COMMIT is still that pin
#: and the bound checkout carries exactly this version, the pin has not
#: reached the port and the graduation test passes; any other version means
#: the pin moved. The skip is keyed on the pin too, so an upstream that later
#: restores the old bytes cannot hide a moved pin. Delete the row when its
#: source graduates.
HAND_PORT_AHEAD_OF_PIN_BASE: dict[str, tuple[str, str]] = {
}


def test_ahead_of_pin_base_rows_are_ahead_of_pin_sources():
    stray = set(HAND_PORT_AHEAD_OF_PIN_BASE) - set(HAND_PORT_AHEAD_OF_PIN)
    assert not stray, (
        f"{sorted(stray)} in HAND_PORT_AHEAD_OF_PIN_BASE but not in "
        "HAND_PORT_AHEAD_OF_PIN; drop the stale row."
    )


def test_hand_ports_ahead_of_the_pin_are_not_also_pinned():
    """A source is either ahead of the pin or pinned, never both."""
    both = set(HAND_PORT_AHEAD_OF_PIN) & set(HAND_PORT_HASHES)
    assert not both, (
        f"{sorted(both)} is in HAND_PORT_HASHES and HAND_PORT_AHEAD_OF_PIN. "
        "Drop it from HAND_PORT_AHEAD_OF_PIN once the pin reaches it."
    )


def test_hand_ports_ahead_of_the_pin_graduate_when_the_pin_reaches_them():
    """Once HAND_PORT_PINNED_SDK_COMMIT reaches a commit that has a source in
    HAND_PORT_AHEAD_OF_PIN, the source must move into HAND_PORT_HASHES -- and
    if it changed since the recorded audit, the delta must be ported first.
    Reads the same root as the hand-port test; skips without it."""
    root = _hand_port_sdk_root()
    reached: list[str] = []
    for rel_path, (audited_at, audited_hash) in HAND_PORT_AHEAD_OF_PIN.items():
        upstream = root / rel_path
        if not upstream.is_file():
            continue
        current_hash = hashlib.sha256(upstream.read_bytes()).hexdigest()
        if HAND_PORT_AHEAD_OF_PIN_BASE.get(rel_path) == (
                HAND_PORT_PINNED_SDK_COMMIT, current_hash):
            continue  # same pin, same pinned bytes: the pin has not moved
        if current_hash == audited_hash:
            reached.append(
                f"{rel_path}: unchanged since {audited_at[:9]} -- move it into "
                f"HAND_PORT_HASHES as {audited_hash} and drop it from "
                "HAND_PORT_AHEAD_OF_PIN"
            )
        else:
            reached.append(
                f"{rel_path}: sha256 {current_hash} != {audited_hash} audited at "
                f"{audited_at[:9]} -- port the delta, then move it into "
                "HAND_PORT_HASHES with the new hash"
            )
    assert not reached, (
        "the bound HAND_PORT checkout (HAND_PORT_PINNED_SDK_COMMIT "
        f"{HAND_PORT_PINNED_SDK_COMMIT}) now carries hand-port source(s) "
        "tracked only as ahead of the pin:\n  " + "\n  ".join(reached)
    )


def test_hand_port_sources_declares_its_one_strict_loaders_exception():
    """Every `HAND_PORT_SOURCES` value is a key into `HAND_PORT_HASHES` --
    EXCEPT `scripts/strict_loaders.py`, deliberately (see the STRICT_LOADERS_*
    block below). Without this assertion, deleting
    `test_strict_loaders_matches_its_pinned_sdk_source` (or its
    `STRICT_LOADERS_*` pin) would leave `strict_loaders.py` in
    `HAND_PORT_SOURCES` -- satisfying `test_every_planner_module_is_tracked_
    or_declared_exempt`'s coverage check -- with NO staleness hash anywhere
    checking it, and neither coverage gate would notice: this is the one
    assertion that catches that specific silent regression."""
    unhashed = set(HAND_PORT_SOURCES.values()) - set(HAND_PORT_HASHES)
    assert unhashed == {"scripts/strict_loaders.py"}, (
        "HAND_PORT_SOURCES names a hand-port source with no staleness hash "
        f"anywhere: {sorted(unhashed)}. Every HAND_PORT_SOURCES value must be "
        "a key in HAND_PORT_HASHES, except scripts/strict_loaders.py (which "
        "has its own STRICT_LOADERS_HASH instead -- see that block's own "
        "comment for why). If this assertion fails because the set is EMPTY, "
        "scripts/strict_loaders.py's own STRICT_LOADERS_* pin was deleted or "
        "renamed -- restore it, don't just widen this assertion."
    )


#: tan-cli#485: `tan/planner/strict_loaders.py` (the alp-sdk #1127
#: duplicate-key-rejecting YAML/JSON loaders, wired into `loader.py`'s
#: `_load_yaml`/`_load_json` to close the silent-sku-retarget hazard) was
#: hand-ported from `scripts/strict_loaders.py`. It has its OWN pin/root/test
#: rather than a HAND_PORT_HASHES row, and that split is HISTORY now, kept
#: because `parity.yml` clones a third checkout for it and
#: `test_hand_port_sources_declares_its_one_strict_loaders_exception` pins
#: the shape -- not because any audit gap still needs it.
#:
#: WHY IT WAS SPLIT. When this block was written, auditing the rest of the
#: hand-port bundle turned up a REAL gap the strict-loaders port did not
#: close: alp-sdk #1125/#1126 had given `scripts/alp_template.py` a
#: `_safe_join`/`PathEscapeError` guard on its catalog-driven READS
#: (`_rendered_bytes`, `render_to_envelope`), and `tan/planner/template.py`
#: had no equivalent -- a traversal `rel` in a hostile catalog returned the
#: escaped file's bytes through `emit_scaffold`'s envelope instead of raising.
#: Folding `strict_loaders.py` into HAND_PORT_HASHES then would have meant
#: re-freezing that bundle past an unaudited gap, so it got its own pin at
#: the commit that introduced the file (`26b0040e`, #1127), and the pin was
#: documented as never moving.
#:
#: THAT GAP IS CLOSED, re-verified against the code at the `34c11c9de` bump
#: rather than taken from a commit message: `707927ff` (tan-cli#582) ported
#: `_safe_join` + `PathEscapeError` into `tan/planner/template.py`
#: (resolve-then-contain, so traversal, absolute `rel` and symlink escape all
#: fail closed) and applied it at all three catalog-driven read joins --
#: `_rendered_bytes`'s example dir and per-file join, and
#: `render_to_envelope`'s example dir. MEASURED: `_rendered_bytes` with
#: `rel = "../../../../secret.txt"` and with an absolute `rel` both raise
#: `PathEscapeError` ("template source file ... escapes root ...") instead of
#: returning bytes.
#:
#: `26b0040e` -> `34c11c9de` (tan-cli#1278): so the pin moves with the other
#: two, and it has to -- the file DID change. Exactly one upstream commit
#: touches `scripts/strict_loaders.py` in that range (`git log 26b0040e..
#: 34c11c9d -- scripts/strict_loaders.py`), `169a9be38` (#2328):
#: `_StrictLoader` now subclasses `CSafeLoader` when PyYAML has libyaml
#: (`_SAFE_LOADER`), the constructor annotation widens to
#: `yaml.constructor.SafeConstructor`, and a new lenient `fast_safe_load()`
#: is added for hot readers. Same values, same duplicate-key rejection,
#: ~10x faster parse. PORTED verbatim, and `tan/planner/sdk_compat.py::
#: load_family_table` now calls `fast_safe_load` exactly as upstream's does.
#: `python/tests/planner/test_strict_loaders_libyaml.py` pins both the
#: libyaml selection and the unchanged duplicate-key rejection.
#:
#: NOT moved at the `34c11c9de` -> `ac0e2a5e0` re-sync (tan-cli#1309):
#: `git log 34c11c9d..ac0e2a5e -- scripts/strict_loaders.py` is empty and the
#: file re-hashes to STRICT_LOADERS_HASH at `ac0e2a5e0`, so there is nothing
#: to audit and the pin keeps naming the commit it was audited at.
#:
#: NOT moved at the `ac0e2a5e0` -> `2d2a85333` re-sync (tan-cli#1216) either:
#: `git log ac0e2a5e..2d2a8533 -- scripts/strict_loaders.py` is empty and the
#: file still re-hashes to STRICT_LOADERS_HASH at `2d2a85333`.
STRICT_LOADERS_PINNED_SDK_COMMIT = "34c11c9de04e264fdcab2bc0d58b328d9d117ca8"  # alp-sdk origin/dev -- #2328 audit (tan-cli#1278, this change)

#: sha256 of `scripts/strict_loaders.py` at STRICT_LOADERS_PINNED_SDK_COMMIT.
STRICT_LOADERS_HASH = "6c33ab4c16c0b7321f7dd4cfd6bbec3f8e35312e72cffcd43be6a90f60511fc1"

#: The env var carrying a checkout pinned at STRICT_LOADERS_PINNED_SDK_COMMIT.
#: Its own name for the same tan-cli#296 reason HAND_PORT_SDK_ROOT_ENV is not
#: reused: three different pins now exist in this file (PINNED_SDK_COMMIT,
#: HAND_PORT_PINNED_SDK_COMMIT, STRICT_LOADERS_PINNED_SDK_COMMIT), and
#: sharing a root between any two of them silently measures one against the
#: wrong oracle.
STRICT_LOADERS_SDK_ROOT_ENV = "ALP_SDK_STRICT_LOADERS_ROOT"


def _resolve_strict_loaders_sdk_root() -> pathlib.Path | None:
    raw = os.environ.get(STRICT_LOADERS_SDK_ROOT_ENV)
    if raw and (pathlib.Path(raw) / "scripts" / "alp_project.py").is_file():
        return pathlib.Path(raw).resolve()
    return None


#: Resolved at import time, same reasoning as `SDK` / `HAND_PORT_SDK` above.
STRICT_LOADERS_SDK: pathlib.Path | None = _resolve_strict_loaders_sdk_root()


def test_strict_loaders_matches_its_pinned_sdk_source():
    """The `strict_loaders.py` half of tan-cli#279's hand-port staleness gate.

    Same shape as `test_hand_ported_planner_modules_match_their_pinned_sdk_source`,
    scaled down to the one file that needs its own pin -- see the
    STRICT_LOADERS_PINNED_SDK_COMMIT block above for why. Skips (rather than
    fails) without STRICT_LOADERS_SDK_ROOT_ENV bound, same posture as the
    other two freshness tests: a run not set up to do this audit is not
    broken for not doing it.
    """
    if STRICT_LOADERS_SDK is None:
        pytest.skip(
            f"{STRICT_LOADERS_SDK_ROOT_ENV} is not set (or does not point "
            "at a real alp-sdk checkout) -- no bound alp-sdk checkout to "
            "compare tan/planner/strict_loaders.py against, so this "
            "staleness gate cannot run. This is a SKIP about the missing "
            f"root, not a pass: set {STRICT_LOADERS_SDK_ROOT_ENV} to an "
            f"alp-sdk checkout at STRICT_LOADERS_PINNED_SDK_COMMIT "
            f"({STRICT_LOADERS_PINNED_SDK_COMMIT}) to actually exercise "
            "the gate."
        )
    upstream = STRICT_LOADERS_SDK / "scripts" / "strict_loaders.py"
    assert upstream.is_file(), (
        f"scripts/strict_loaders.py: gone from the bound SDK checkout"
    )
    current_hash = hashlib.sha256(upstream.read_bytes()).hexdigest()
    assert current_hash == STRICT_LOADERS_HASH, (
        "scripts/strict_loaders.py moved past the alp-sdk commit "
        f"({STRICT_LOADERS_PINNED_SDK_COMMIT}) tan/planner/strict_loaders.py "
        f"was last audited against: sha256 {current_hash} != pinned "
        f"{STRICT_LOADERS_HASH}. Diff it in the bound alp-sdk checkout, port "
        "the behavioural delta into tan/planner/strict_loaders.py, then "
        "update STRICT_LOADERS_HASH (and STRICT_LOADERS_PINNED_SDK_COMMIT) "
        "in this file to re-pin the audit."
    )


#: `tan/planner/`-relative paths with no alp-sdk source at all -- original tan
#: code, not a port. A file belongs here only if it genuinely has no alp-sdk
#: counterpart; a real hand-port belongs in HAND_PORT_SOURCES instead.
EXEMPT_FROM_RELOCATION_TRACKING: frozenset[str] = frozenset({
    # tan-cli#591: the general "does the bound alp-sdk checkout carry
    # capability X" floor `zephyr_board.py` calls into. Tan-native --
    # alp-sdk has no such module to drift against; the thing this file
    # tracks is a REGISTRY of alp-sdk facts (a schema property, a
    # metadata/quality-tasks-v1.json task id), not a port of alp-sdk code.
    "sdk_capability.py",
    # tan-cli#1350: `diagnostics.link: itcm` -- the AEN Flow C ITCM retarget
    # (refusals + the conf/overlay bytes). Tan-native by ADR-0026 (the planner
    # is tan's; alp-sdk's `alp_orchestrate` does not implement the knob), so
    # there is no alp-sdk source to drift against.
    "link_target.py",
    # tan-cli#1370: the one-slice system-manifest a `board.yaml`-less
    # `tan build --board` writes. Tan-native -- it composes the planner's own
    # loader helpers and `_slice_flash_recipe`; alp-sdk has no such module.
    "plain_slice.py",
    # `aperture.py` RETIRED from this set at the eff266b6 -> 15b2f32c bump
    # (tan-cli#1239/#1223): PINNED_SDK_COMMIT now advances past alp-sdk#1365
    # split B, the commit that added `scripts/alp_orchestrate/aperture.py`,
    # so it moved into PINNED_HASHES instead -- see that pin's own comment.
})


#: Resolved at import time -- see the module docstring on why that matters.
SDK: pathlib.Path | None = sdk_root()


def _sdk_root() -> pathlib.Path:
    if SDK is None:
        pytest.skip(
            "ALP_SDK_ROOT is not set -- no bound alp-sdk checkout to compare "
            "tan/planner/ against, so this staleness gate cannot run. This is "
            "a SKIP about the missing root, not a pass: set ALP_SDK_ROOT to a "
            "real alp-sdk checkout to actually exercise the gate."
        )
    return SDK


#: The env var carrying a checkout pinned at HAND_PORT_PINNED_SDK_COMMIT.
#: Deliberately its OWN name -- NOT ALP_SDK_ROOT/ALP_SDK_PARITY_ROOT, which
#: `sdk_root()` above reads and which stay pinned to the DIFFERENT
#: PINNED_SDK_COMMIT. Reusing either here is the tan-cli#296 bug: two audits
#: of two different alp-sdk states sharing one checkout.
HAND_PORT_SDK_ROOT_ENV = "ALP_SDK_HAND_PORT_ROOT"


def _resolve_hand_port_sdk_root() -> pathlib.Path | None:
    """Same check `tests.conftest.sdk_root()` makes, for HAND_PORT_SDK_ROOT_ENV
    alone -- see the module docstring's tan-cli#296 note for why this cannot
    just be a second name added to that function's own env-var list."""
    raw = os.environ.get(HAND_PORT_SDK_ROOT_ENV)
    if raw and (pathlib.Path(raw) / "scripts" / "alp_project.py").is_file():
        return pathlib.Path(raw).resolve()
    return None


#: Resolved at import time, same reasoning as `SDK` above.
HAND_PORT_SDK: pathlib.Path | None = _resolve_hand_port_sdk_root()


def _hand_port_sdk_root() -> pathlib.Path:
    if HAND_PORT_SDK is None:
        # Skip, not fail -- same shape as `_sdk_root()` above, same reason: a
        # run that never bound this root (ci.yml's `python` job, a local
        # `pytest tests/`) is not "set up to do this audit", not broken.
        # tan-cli#308 made this branch `pytest.fail` instead, on the theory
        # that a skip here is how #275 drifted silently -- and that took
        # ci.yml's unbound `python` job down with it. The enforcement #308
        # wanted belongs where the root IS bound: `parity.yml`'s seam1 job
        # asserts BY NODE ID that this test did not skip there (see that
        # job's `python/tests/gates` step), so THIS branch can go back to
        # skipping without reopening #275 -- the one job meant to run the
        # audit can no longer silently no-op it.
        #
        # Still deliberately NOT a fallback to `_sdk_root()`
        # (ALP_SDK_ROOT/ALP_SDK_PARITY_ROOT, the relocated-planner root,
        # pinned at the DIFFERENT PINNED_SDK_COMMIT) -- that is the
        # tan-cli#296 bug: two audits, two pins, sharing one checkout.
        pytest.skip(
            f"{HAND_PORT_SDK_ROOT_ENV} is not set (or does not point at a "
            "real alp-sdk checkout) -- no bound alp-sdk checkout to compare "
            "the HAND-PORTED tan/planner/ modules against, so this "
            "staleness gate cannot run. This is a SKIP about the missing "
            f"root, not a pass: set {HAND_PORT_SDK_ROOT_ENV} to an alp-sdk "
            f"checkout at HAND_PORT_PINNED_SDK_COMMIT "
            f"({HAND_PORT_PINNED_SDK_COMMIT}) to actually exercise the gate."
        )
    return HAND_PORT_SDK


def test_relocated_planner_modules_match_the_pinned_sdk_audit():
    orchestrate = _sdk_root() / "scripts" / "alp_orchestrate"
    drifted: list[str] = []
    for name, pinned_hash in PINNED_HASHES.items():
        upstream = orchestrate / name
        if not upstream.is_file():
            drifted.append(f"{name}: gone from the bound SDK checkout")
            continue
        current_hash = hashlib.sha256(upstream.read_bytes()).hexdigest()
        if current_hash != pinned_hash:
            drifted.append(
                f"{name}: sha256 {current_hash} != pinned {pinned_hash}"
            )
    # The hash loop above only sees files it already knows about, so a BRAND-NEW
    # upstream module is invisible to it -- and that is precisely the drift that
    # caused this incident: `sdk_compat.py` arrived upstream and tan simply did
    # not have it. Pin the SET as well as the contents.
    upstream_names = sorted(q.name for q in orchestrate.glob("*.py"))
    if upstream_names != sorted(PINNED_HASHES):
        added = sorted(set(upstream_names) - set(PINNED_HASHES))
        removed = sorted(set(PINNED_HASHES) - set(upstream_names))
        if added:
            drifted.append(
                "NEW upstream module(s) with no counterpart audited here: "
                + ", ".join(added)
            )
        if removed:
            drifted.append(
                "module(s) removed upstream but still pinned here: " + ", ".join(removed)
            )

    assert not drifted, (
        "scripts/alp_orchestrate/ moved past the alp-sdk commit "
        f"({PINNED_SDK_COMMIT}) this port was last audited against. Diff each "
        "file below in the bound alp-sdk checkout, port the behavioural delta "
        "into the matching tan/planner/ module, then update PINNED_HASHES "
        "(and PINNED_SDK_COMMIT) in this file to re-pin the audit:\n  "
        + "\n  ".join(drifted)
    )


def test_hand_ported_planner_modules_match_their_pinned_sdk_source():
    """tan-cli#279: the HAND-PORT half of the staleness gate.

    Same shape as `test_relocated_planner_modules_match_the_pinned_sdk_audit`
    above, but keyed by the alp-sdk-relative source path rather than a
    `scripts/alp_orchestrate/`-relative name -- these (twelve, as of
    tan-cli#996's retirement of seven now-deleted-upstream entries) files
    live all over alp-sdk's `scripts/` tree, not in one directory. Reads its
    OWN root
    (`_hand_port_sdk_root()`, ALP_SDK_HAND_PORT_ROOT) rather than `_sdk_root()`
    -- see the module docstring's tan-cli#296 note.
    """
    root = _hand_port_sdk_root()
    drifted: list[str] = []
    for rel_path, pinned_hash in HAND_PORT_HASHES.items():
        upstream = root / rel_path
        if not upstream.is_file():
            drifted.append(f"{rel_path}: gone from the bound SDK checkout")
            continue
        current_hash = hashlib.sha256(upstream.read_bytes()).hexdigest()
        if current_hash != pinned_hash:
            drifted.append(
                f"{rel_path}: sha256 {current_hash} != pinned {pinned_hash}"
            )
    assert not drifted, (
        "a tan/planner/ hand-port's alp-sdk source moved past the commit "
        f"({HAND_PORT_PINNED_SDK_COMMIT}) it was last audited against. Diff "
        "each file below in the bound alp-sdk checkout, port the behavioural "
        "delta into the tan/planner/ module(s) HAND_PORT_SOURCES names for it, "
        "then update HAND_PORT_HASHES (and HAND_PORT_PINNED_SDK_COMMIT) in "
        "this file to re-pin the audit:\n  "
        + "\n  ".join(drifted)
    )


def test_every_planner_module_is_tracked_or_declared_exempt():
    """tan-cli#279: the COVERAGE half -- no bound alp-sdk checkout needed.

    The two tests above only ever check files that are already keys in
    PINNED_HASHES / HAND_PORT_HASHES, so a brand-new hand-port added to
    `tan/planner/` from yet another alp-sdk source is invisible to both --
    which is exactly how `zephyr_board.py` and `project_loader.py` escaped
    for as long as they did. This asserts the SET instead: every `.py` file
    that exists on disk under `tan/planner/` must be named in one of
    PINNED_HASHES (relocated from `scripts/alp_orchestrate/`),
    HAND_PORT_SOURCES (hand-ported from elsewhere), or
    EXEMPT_FROM_RELOCATION_TRACKING (no alp-sdk source at all) -- so a future
    hand-port with none of the three has nowhere to hide.
    """
    planner = pathlib.Path(__file__).resolve().parents[2] / "tan" / "planner"
    tracked = set(PINNED_HASHES) | set(HAND_PORT_SOURCES) | EXEMPT_FROM_RELOCATION_TRACKING
    untracked = sorted(
        rel
        for p in planner.rglob("*.py")
        for rel in [str(p.relative_to(planner)).replace("\\", "/")]
        if rel not in tracked
    )
    assert not untracked, (
        "tan/planner/ has file(s) with no recorded alp-sdk origin: "
        + ", ".join(untracked)
        + ". If it is a hand-port of an alp-sdk file OUTSIDE "
        "scripts/alp_orchestrate/, add it to HAND_PORT_HASHES + "
        "HAND_PORT_SOURCES above (tan-cli#279). If it relocated FROM "
        "scripts/alp_orchestrate/, its basename belongs in PINNED_HASHES "
        "instead. If it has no alp-sdk source at all, declare it in "
        "EXEMPT_FROM_RELOCATION_TRACKING with a one-line reason."
    )
