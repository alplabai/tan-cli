<!-- SPDX-License-Identifier: Apache-2.0 -->
# Vendored scaffold provenance (alp-sdk#864)

This tree is `alp-sdk --emit scaffold` output, captured byte-for-byte (LF, no
retouching) and checked in so `tan init`/`tan scaffold` can read it without
ever shelling the SDK. `tests/parity/scaffold_byte_parity.py` re-runs the live
emit against a reachable alp-sdk checkout and fails loudly if this tree drifts
from an un-revendored SDK change.

## Source

- **tan-cli#501: `sensor` and `diagnostics` gained `boards/native_sim_native_64.{overlay,conf}`.**
  Neither template's vendored tree carried the `boards/` overlay+conf pair
  their canonical example (`examples/peripheral-io/i2c-master` for `sensor`,
  `examples/bringup/board-selftest` for `diagnostics`) ships, even though
  Zephyr auto-discovers that path with no CMakeLists wiring at all. Without
  it, `west build -b native_sim/native/64` on a scaffolded project has no
  `alp-i2c0` DT alias and no `CONFIG_EMUL`/`CONFIG_I2C_EMUL`, so the run does
  not match either README's own "Expected output" block (measured: an
  unaliased I2C open fails with `alp_last_error=-2` instead of the documented
  NACK probe). `edge-ai` ships the same gap but is unaffected -- read from
  `examples/ai/cold-chain-monitor/src/main.c`, whose `bus != NULL &&
  bme280_init(...)` short-circuit lands on the same synthetic-data `LOG_WRN`
  branch whether the I2C alias resolves or not, not independently re-measured
  with a real Zephyr build -- and is deliberately left unvendored (declared in
  `scaffold_byte_parity.py`'s `DELIBERATELY_MISSING_EXTRAS`, see below). Fixed
  by vendoring the pair (byte-identical, from the pinned commit below) into
  all four `sensor`/`diagnostics` × SKU trees and adding both paths to
  `tests/parity/scaffold_byte_parity.py`'s `NON_ENVELOPE_EXTRAS` (the same
  mechanism `native_sim.conf`/tan-cli#379 use).

  Landed alongside two follow-on fixes the first cut of this change was
  missing (both re-measured against the pinned SDK tag below):
  1. `native-sim-overlay`'s destination colliding with this vendored file
     used to make a freshly scaffolded project's bare `tan generate` refuse
     outright (`generate.would-overwrite`, exit 3, nothing written), and
     `--all --force` — the refusal's own recommended remedy — silently
     replaced the vendored `alp-i2c0` overlay with tan's GPIO-only emit.
     `generate_cmd.py` now leaves `native-sim-overlay` alone (dropped from
     the run, `generate.overlay-not-owned` warning, exit 0) whenever it
     rides along in the bare/`--all` default set rather than being named by
     an explicit `--target`; an explicit `--target native-sim-overlay`
     still refuses without `--force` and still overwrites with it, exactly
     as before. `python/tests/commands/test_generate_command.py` pins both
     directions.
  2. `scaffold_byte_parity.py` could not have failed on a MISSING vendored
     extra at all: `augment_with_example_extras` only ever reached for a
     `NON_ENVELOPE_EXTRAS` name the vendored tree already carried, so
     `--sdk <1a9f753c>` was **9/9 PASS with this whole change reverted**
     (measured both ways). `missing_extras` closes that: any
     `NON_ENVELOPE_EXTRAS` file the live example ships that the vendored
     tree does not is now a hard failure unless declared in
     `DELIBERATELY_MISSING_EXTRAS` (`edge-ai`'s pair is the one entry).
     `python/tests/core/test_scaffold.py::
     test_sensor_and_diagnostics_scaffolds_ship_the_native_sim_board_pair`
     is the SDK-free pin of the same gap.

  A first cut of this change also gave all four `sensor`/`diagnostics`
  `CMakeLists.txt` files `list(PREPEND EXTRA_CONF_FILE ...)`, on the theory
  that appending the generated `alp.conf` let it win over the vendored board
  conf's `CONFIG_EMUL`/`CONFIG_I2C_EMUL`. MEASURED false with a real CMake
  configure against Zephyr v4.4.1: `boards/native_sim_native_64.conf` joins
  `CONF_FILE`, not `EXTRA_CONF_FILE` (Zephyr's board-dir auto-discovery), and
  `CONF_FILE_AS_LIST` is merged strictly before `EXTRA_CONF_FILE_AS_LIST`
  regardless of PREPEND/APPEND order within the latter -- PREPEND and APPEND
  produced the identical merge order and identical `.config` either way.
  Reverted to plain `list(APPEND ...)`, which is what `--emit scaffold`
  produces unedited, so these four files carry no "Deliberate edit" anymore
  (see below; this is unrelated to the real `iot`/tan-cli#379 PREPEND, whose
  scenario is a caller's own `-DEXTRA_CONF_FILE=` build line, which neither
  `sensor` nor `diagnostics` documents).

  Verified against `PINNED_SDK_TAG` (`1a9f753c`) after the fixes above:
  `scaffold_byte_parity.py --sdk <1a9f753c>` is rc 0, **9/9** PASS, `sensor`
  and `diagnostics` reporting 8 files each (was 6) — and rc 1, **4 FAIL**
  (the two vendored `boards/` files missing on each of the four trees) with
  the vendoring reverted, so the gate now actually covers this change.

- **`PINNED_SDK_TAG` has since moved past this vendor point, deliberately.**
  The tan-cli#552…#563 planner re-sync bumped `parity.yml`'s `PINNED_SDK_TAG`
  (and `ci.yml`'s `sdk_parity` checkout `ref:`) from `f30f4d4b` to `ccd34f06`,
  and **no re-vendoring was needed**: nothing under `examples/`, the scaffold
  catalog or the templates themselves changed in that range — the whole
  alp-sdk diff is `scripts/`, `metadata/schemas|socs`, `docs/`, `tests/` and
  `CHANGELOG.md`. Verified, not assumed: `scaffold_byte_parity.py --sdk
  <ccd34f06>` is rc 0, **9/9** (template, sku) pairs PASS against this tree
  unchanged. So the vendor point below stays where it is, and the two refs are
  allowed to differ for exactly this reason.

  The tan-cli#493/#591 re-sync moved both refs again, `ccd34f06` →
  `7d58ef32`, and again needed **no re-vendoring**. Six `examples/**` files
  did move in this range (five `board.yaml`s and
  `power-timing/littlefs-keyvalue/src/main.c`), but none is a scaffold
  template or a catalog entry. Verified, not assumed: `scaffold_byte_parity.py
  --sdk <7d58ef32>` is rc 0, **9/9** (template, sku) pairs PASS against this
  tree unchanged.

- **Current vendor point (all templates):** **`a911e7095`**
  (`a911e7095034d2141d8a490ceca53af577bf05f5`, alp-sdk `dev`, alp-sdk#3327's merge) — the tan-cli#1820
  planner re-sync. No vendored byte changed. Verified, not assumed: `scaffold_byte_parity.py
  --sdk <a911e7095>` is rc 0, **10/10** against this tree unchanged. The pin moved in the same change as
  every other pin site.
- **Prior vendor point (all templates):** **`76da4ef2e`**
  (`76da4ef2e1f787face59492bb17fb03d5c51c1df`, alp-sdk `dev`, alp-sdk#3315's merge) — the tan-cli#1812
  planner re-sync. No vendored byte changed. Verified, not assumed: `scaffold_byte_parity.py
  --sdk <76da4ef2e>` is rc 0, **10/10** against this tree unchanged. The pin moved in the same change as
  every other pin site.
- **Prior vendor point (all templates):** **`d844ebbfe`**
  (`d844ebbfe7c65e0f46972c9e17c35feaef57eaca`, alp-sdk `dev`, alp-sdk#3308's merge) — the tan-cli#1791
  planner re-sync. No vendored byte changed: `usb-host-storage` and `edgeai-vision-aen`, the examples that
  moved in this range, belong to no scaffold template. Verified, not assumed: `scaffold_byte_parity.py
  --sdk <d844ebbfe>` is rc 0, **10/10** against this tree unchanged. The pin moved in the same change as
  every other pin site.
- **Prior vendor point (all templates):** **`2885248c6`**
  (`2885248c6b428949192f33e723af839f0970d14d`, alp-sdk `v0.19.0-rc3`) — the tan-cli#1754 pin move.
  Re-vendored by a 3-way merge per file (base = the old emit, theirs = the new emit, ours = the vendored
  bytes with their deliberate edits): in all 19 changed files the emit differs only in the doc-link ref,
  `v0.19.0-rc2` -> `v0.19.0-rc3`. The two `minimal` READMEs' `example_pointers` edit follows the same ref.
  `scaffold_byte_parity.py --sdk <2885248c6>` is rc 0, **10/10**, in a checkout that has the tag
  `v0.19.0-rc3`; without it the emit links to `main`. The pin moved in the same change as every other pin
  site.
- **Prior vendor point (all templates):** **`10bf23b10`**
  (`10bf23b10445e7be70c0f78f7e638887ae5b05f6`, alp-sdk `dev`, alp-sdk#3283's merge) — the tan-cli#1631
  planner re-sync. No vendored byte changed: the three examples that moved in this range
  (`aen-core-microbench`, `aen-wdt-feed`, `minimp3-decode`) belong to no scaffold template or catalog entry.
  Verified, not assumed: `scaffold_byte_parity.py --sdk <10bf23b10>` is rc 0, **10/10** against this tree
  unchanged. The pin moved in the same change as every other pin site.
- **Prior vendor point (all templates):** **`a73f2cd12`**
  (`a73f2cd1283d08a87d4311b05e3b528b3d480b1a`, alp-sdk `dev`, alp-sdk#3278's merge) — the tan-cli#1665
  planner re-sync. Six files re-vendored: `testcase.yaml` of `minimal`, `sensor` and `diagnostics` for both
  SKUs, each gaining the build-only AEN scenario alp-sdk#3272 added to its example. No other vendored byte
  changed. `scaffold_byte_parity.py --sdk <a73f2cd12>` is rc 0, **10/10**. The pin moved in the same change
  as every other pin site.
- **Prior vendor point (all templates):** **`f35b289ba`**
  (`f35b289ba8fcf359f6da9d6fa8b0a6a0e32cbcf0`, alp-sdk `v0.19.0-rc2`) — the tan-cli#1688 pin move.
  Re-vendored by a 3-way merge per file (base = the old emit, theirs = the new emit, ours = the vendored
  bytes with their deliberate edits): in all 19 changed files the emit differs only in the doc-link ref,
  `v0.19.0-rc1` -> `v0.19.0-rc2`. The two `minimal` READMEs' `example_pointers` edit follows the same ref.
  `scaffold_byte_parity.py --sdk <f35b289ba>` is rc 0, **10/10**. The pin moved in the same change as every
  other pin site.
- **Prior vendor point (all templates):** **`023002f0b`**
  (`023002f0b598abf42b06930542cc3dd4ba719a5b`, alp-sdk `dev`, alp-sdk#3226's merge) — the tan-cli#1650
  planner re-sync. No vendored byte changed: what moved in this range (`metadata/templates/board.yaml`'s
  build and PSA comments, `examples/connectivity/production-deployment`, `-Os` pins in a few AEN example
  `prj.conf` files) is not a scaffold template or catalog entry.
  Verified, not assumed: `scaffold_byte_parity.py --sdk <023002f0b>` is rc 0, **10/10** against this tree
  unchanged. The pin moved in the same change as every other pin site.
- **Prior vendor point (all templates):** **`0d2018149`**
  (`0d2018149b03cc96016770b4120512ce5728ab0a`, alp-sdk `dev`, alp-sdk#3216's merge) — the tan-cli#1634
  planner re-sync. No vendored byte changed: what moved in this range (`metadata/templates/board.yaml`'s
  new commented build-choice keys, the new `examples/aen/aen-core-microbench`, a few AEN/V2N example
  sources and READMEs) is not a scaffold template or catalog entry.
  Verified, not assumed: `scaffold_byte_parity.py --sdk <0d2018149>` is rc 0, **10/10** against this tree
  unchanged. The pin moved in the same change as every other pin site.
- **Prior vendor point (all templates):** **`94725ffb1`**
  (`94725ffb19db99d643918b2d1d6d8126783bc577`, alp-sdk `v0.19.0-rc1`) — the tan-cli#1593 planner re-sync.
  Scaffold inputs moved (alp-sdk#3157's `hw_rev: r2` pin in every example, #3146's V2M101..V2M106 DEEPX text,
  #3142/#3139-era `testcase.yaml` and `iot/E1M-AEN801/src/cc3501e_bridge.c` edits), so the tree was re-vendored
  by a 3-way merge per file (base = the old emit, theirs = the new emit, ours = the vendored bytes with their
  deliberate edits); the ten `hw_rev_pin` DELIBERATE_EDITS retired. `scaffold_byte_parity.py --sdk <94725ffb1>`
  is rc 0, **10/10**. The pin moved in the same change as every other pin site.
- **Prior vendor point (all templates):** **`3dd74f6e0`** -- the tan-cli#1593 re-sync's first pin; no scaffold input moved
  between it and `v0.19.0-rc1` except the version-string bump.
- **Prior vendor point (all templates):** **`a70eec741`**
  (`a70eec7411d3e92bc9a60ef8bacf3cdcb8e2f2f7`, alp-sdk `dev`) — the tan-cli#1585 planner re-sync. No
  scaffold input moved between `65583f78a` and this commit (`templates/**` is untouched and the 12
  `examples/**` files that changed -- `aen-evk-demo`, `aen-lptimer-regcheck`, `aen-power-stop`,
  `microros-ros2-v2n`, `uart-rx-ringbuf` -- are not scaffold templates or catalog entries), so no vendored byte changed; `scaffold_byte_parity.py --sdk <a70eec741>` is rc 0,
  **10/10**. The pin moved in the same change as every other pin site.

- **Prior vendor point (all templates):** **`65583f78a`**
  (`65583f78a6f93743235b56f0723cb36df7cc0df0`, alp-sdk `dev`, 42 commits past tag `v0.18.0`) — the
  tan-cli#1569 planner re-sync (the alp-sdk#3033 signing-key fix needed a pin that carries it). Unlike the
  last several re-syncs this one DID move scaffold inputs, so the tree was re-vendored by a 3-way merge
  per file (base = the old emit, theirs = the new emit, ours = the vendored bytes with its deliberate edits):
  doc links `v0.17.0` -> `v0.18.0`; `edge-ai` and `sensor` `src/main.c` / `board.yaml` link comments;
  `iot` `src/cc3501e_bridge.c`, `src/main.c`, `board.yaml`, README; the `multicore-mailbox` AEN801 tree
  (README, `board.yaml`, both `main.c`, `testcase.yaml`, and twelve new per-board `boards/*.conf|overlay`
  files the emit now ships). Two deliberate-edit changes: the `edge-ai`/`E1M-AEN801` `README.md`
  `deepx_v2m_note` entry is RETIRED (alp-sdk's emit now says a DEEPX path needs a new project with a V2M
  `som.sku`, which is what the correction said), and `multicore-mailbox`'s `board.yaml`
  `e1m_modules_pointer` entry was RE-ANCHORED on the new SRAM0 `sram_ipc` sentence (same dead-pointer
  defect, new words). `scaffold_byte_parity.py --sdk <65583f78a>` is rc 0, **10/10**. The pin moved in the
  same change as every other pin site.

- **Earlier vendor point (all templates):** **`84132b98a`**
  (`84132b98a53a9f0e5ef9e7622a38c6d637439873`, alp-sdk tag `v0.17.0`) — the stable release
  merge, for tan `0.7.0` (tan-cli#1258). Re-vendored links only: the emit's doc-link renderer
  now renders `blob|tree/v0.17.0/`, so every vendored `v0.17.0-rc2` link (19 files) plus the
  matching `DELIBERATE_EDITS` strings in `scaffold_byte_parity.py` moved to `v0.17.0`. No other
  byte changed. `scaffold_byte_parity.py --sdk <v0.17.0>` is rc 0, **10/10**; before the swap,
  10/10 FAIL. The pin moved in the same change as every other pin site.

- **Prior vendor point (all templates):** **`84a6e0d21`**
  (`84a6e0d211d6cc7898e1c3827cfff9b43ed309c7`, alp-sdk tag `v0.17.0-rc2`) — the release merge of `dev` at
  `1d20103ba` (tree-identical to it except the release bump). See the note below.

  The `84a6e0d21` -> `64481b8e9` planner re-sync (tan-cli#1525) moves ONE scaffold input:
  alp-sdk#2826 (`b874b1334`, warm-aware CC3501E bring-up in every `cc3501e_bridge` copy, #2797)
  rewrote `examples/aen/aen-cc3501e-*/src/cc3501e_bridge.c`, which the `iot` scaffold ships as
  `iot/E1M-AEN801/src/cc3501e_bridge.c`. That one file was re-vendored byte-for-byte from the emit
  (the bytes are the only change; the vendor-point label above is unchanged because the rest of the
  tree is identical at both commits), and
  `scaffold_byte_parity.py --sdk <64481b8e9 + local v0.17.0-rc2 tag>` is rc 0, **10/10**.

  The `64481b8e9` -> `7584a3562` planner re-sync (tan-cli#1541) moves no scaffold input. Its
  `examples/**` edits (`aen-power-stop`, `aen-trace-runner`, `aen-hp-core-smoke`) are not templates
  or catalog entries, so nothing was re-vendored and the label above is unchanged.
  `scaffold_byte_parity.py --sdk <7584a3562 + local v0.17.0-rc2 tag>` is rc 0, **10/10**.

- **Prior vendor point (all templates):** **`1d20103ba`**
  (`1d20103ba367668ab4ed9b139dc69c246198d2f1`, alp-sdk `dev`) — the
  `5a612e24a` -> `1d20103ba` planner re-sync (alp-sdk#2822: carveout.py
  `_resolve_mailbox_channel`, kconfig.py RAM console size). The range moves no scaffold input, so nothing was re-vendored and `scaffold_byte_parity.py --sdk
  <1d20103ba>` is rc 0, **10/10** (template, sku) pairs PASS against the tree
  unchanged. The pin moves in the same change as `parity.yml`'s
  `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s `sdk_parity`
  `ref:` and `test_planner_relocation_freshness.py`'s
  `PINNED_SDK_COMMIT`/`HAND_PORT_PINNED_SDK_COMMIT`.

  Re-vendored links only, for tan `v0.7.0-rc1` (tan-cli#1258): alp-sdk
  `v0.17.0-rc2` (tag commit `84a6e0d211d6cc7898e1c3827cfff9b43ed309c7`,
  tree-identical to this point plus the release bump) is cut from this commit, so the emit's doc-link renderer renders
  `blob|tree/v0.17.0-rc2/`, and every vendored `v0.17.0-rc1` link (20 files)
  plus the matching `DELIBERATE_EDITS` strings in `scaffold_byte_parity.py`
  moved to `v0.17.0-rc2`. No other byte changed. Verified against a checkout
  carrying a local `v0.17.0-rc2` tag (what `release-sdk-parity`'s
  `fetch-tags: true` checkout sees): `scaffold_byte_parity.py` rc 0, **10/10**
  pairs PASS; before the swap, 10/10 FAIL.

- **Prior vendor point (all templates):** **`5a612e24a`**
  (`5a612e24ad895f35a1365792f9e52ee929926d2d`) — the
  `a5a137c7b` -> `5a612e24a` planner re-sync (alp-sdk#2820); nothing re-vendored.

- **Prior vendor point (all templates):** **`a5a137c7b`**
  (`a5a137c7b594ebb5d451177803c0eb324069e86b`) — the
  `0dee99fb5` -> `a5a137c7b` planner re-sync (alp-sdk#2795, #2736); nothing re-vendored.

- **Prior vendor point (all templates):** **`183b05509`**
  (`183b05509b37b44c25d3b8ae64c1aa1a10523ffd`, alp-sdk `dev`) — the
  `0dee99fb5` -> `183b05509` planner re-sync (tan-cli#1393; alp-sdk#2736). The
  range changes no `examples/**` or `templates/**` file, so nothing was
  re-vendored and `scaffold_byte_parity.py --sdk <183b05509>` is rc 0,
  **10/10** (template, sku) pairs PASS against the tree unchanged.

- **Prior vendor point (all templates):** **`0dee99fb5`**
  (`0dee99fb519b511e0a7fe4da63b333b9246040b4`, alp-sdk `dev`) — the
  `c4eb27645` -> `0dee99fb5` planner re-sync (alp-sdk#2791 `cameras:`, with
  #2784 in range). The range moves no scaffold input, so nothing was re-vendored and `scaffold_byte_parity.py --sdk
  <0dee99fb5>` is rc 0, **10/10** (template, sku) pairs PASS against the tree
  unchanged. The pin moves in the same change as `parity.yml`'s
  `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s `sdk_parity`
  `ref:` and `test_planner_relocation_freshness.py`'s
  `PINNED_SDK_COMMIT`/`HAND_PORT_PINNED_SDK_COMMIT`.

- **Earlier vendor point (all templates):** **`6159a7b1a`**
  (`6159a7b1a50c3267b98fed17c0e17d084143d22b`, alp-sdk `dev`) — the
  `030de105d` -> `6159a7b1a` planner re-sync (tan-cli#1216; alp-sdk#2778, with
  the E1M-NX9101 removal #2782 in range), the same change that moves
  `parity.yml`'s `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s
  `sdk_parity` `ref:` and `test_planner_relocation_freshness.py`'s
  `PINNED_SDK_COMMIT`/`HAND_PORT_PINNED_SDK_COMMIT`. **Re-vendored, one
  file:** `examples/ai/cold-chain-monitor/src/cold_chain.c` (two comment edits)
  into `edge-ai/E1M-AEN801/src/cold_chain.c` and
  `edge-ai/E1M-V2N101/src/cold_chain.c`. `scaffold_byte_parity.py --sdk
  <6159a7b1a>` was 8/10 against the old tree and is rc 0, **10/10** (template,
  sku) pairs PASS after.

- **Earlier vendor point (all templates):** **`030de105d`**
  (`030de105d3a106b3c10202854cf57d4e81e78c0f`, alp-sdk `dev`) — the
  `2d2a85333` -> `030de105d` planner re-sync (tan-cli#1401; alp-sdk#2774, with
  the v0.17.0 release merge #2763 in range), the same change that moves
  `parity.yml`'s `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s
  `sdk_parity` `ref:` and `test_planner_relocation_freshness.py`'s
  `PINNED_SDK_COMMIT`/`HAND_PORT_PINNED_SDK_COMMIT`. **Re-vendored, two
  files:** `edge-ai/E1M-AEN801/src/cold_chain.c` and
  `edge-ai/E1M-V2N101/src/cold_chain.c` — alp-sdk reworded two comments that
  named a training script the example does not ship; nothing else in the emit
  moved. `scaffold_byte_parity.py --sdk <c4eb27645>` is rc 0, **10/10**
  (template, sku) pairs PASS.

- **Prior vendor point (all templates):** **`030de105d`**
  (`030de105d3a106b3c10202854cf57d4e81e78c0f`, tan-cli#1401): the `2d2a85333` ->
  `030de105d` planner re-sync (alp-sdk#2774, with the v0.17.0 release merge
  #2763 in range). Re-vendored links only: alp-sdk cut `v0.17.0-rc1` inside the
  range, so the emit's doc-link renderer now rendered `blob|tree/v0.17.0-rc1/`
  instead of `v0.16.0` — 20 files, every difference a
  `github.com/alplabai/alp-sdk/(blob|tree)/<ref>/` ref. `- Ref:` is
  `v0.17.0-rc1` since this point.

- **Earlier vendor point (all templates):** **`2d2a85333`**
  (`2d2a85333ed32d1bf4f2131aefd563f9a1a91cd0`), tan-cli#1216, no re-vendoring.

- **Earlier vendor point (all templates):** **`ac0e2a5e0`**
  (`ac0e2a5e096a1c8c102818650a688d0f7e709066`, alp-sdk `dev`) — the
  `34c11c9de` -> `ac0e2a5e0` planner re-sync (tan-cli#1309), no re-vendoring.

- **Prior vendor point (all templates):** **`34c11c9de`**
  (`34c11c9de04e264fdcab2bc0d58b328d9d117ca8`, alp-sdk `dev`) — the
  `79c834e65` -> `34c11c9de` planner re-sync (alp-sdk#866/#2469/#2024/#2316),
  the same change that moves `parity.yml`'s `PINNED_SDK_TAG`/
  `PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s `sdk_parity` `ref:` and
  `test_planner_relocation_freshness.py`'s `PINNED_SDK_COMMIT`/
  `HAND_PORT_PINNED_SDK_COMMIT`. Still untagged (alp-sdk's newest tag is
  `v0.16.0`), so `- Ref:` below stays `v0.16.0` for the same
  `_tag_resolves()` reason as the `722320a1` bullet.

  **All ten (template, sku) pairs moved, 49 files.** Re-vendored by running
  `scaffold_byte_parity.py`'s own `emit_live_scaffold`/
  `augment_with_example_extras`, then re-applying each file's surviving
  `DELIBERATE_EDITS` with a three-way merge (base = the old emit recovered
  by `undo_declared_edits`, ours = the old vendored file, theirs = the new
  emit), so the bytes are by construction what the gate compares. Causes,
  each read off the emit diff and matched to the upstream commit that
  changed the catalog example:

  - alp-sdk#866 (`423e0100d`), every pair: the `--emit zephyr-conf --core
    <id>` CMakeLists bridge is GONE from all eleven vendored
    `CMakeLists.txt` files (both `edge-ai` variants and `multicore-mailbox`'s
    `peer/` included) — checked by search, no `zephyr-conf`/`alp_project.py`
    string survives anywhere under this tree outside this file. This is the
    change that has to land with the planner port: `tan build` now passes
    `-D<image>_EXTRA_CONF_FILE` on a sysbuild slice and `-DEXTRA_CONF_FILE`
    otherwise, so a scaffold still carrying the bridge would get the
    per-core `alp.conf` twice. The same commit rewrites the `board.yaml`/
    `prj.conf` "CMakeLists.txt invokes scripts/alp_project.py" comments,
    adds `extra_args: EXTRA_CONF_FILE=generated/alp.conf` to every
    `testcase.yaml` scenario, and adds a `gen_example_alp_conf.py` step plus
    `-DEXTRA_CONF_FILE=generated/alp.conf` to every README `west build`
    line.
  - alp-sdk#2556 (`42b837a2a`/`31ae71570`), `multicore-mailbox` only:
    `src/main.c`/`peer/main.c` drop the `.cacheable = false` field and the
    README/comment prose says the carve-out is non-cacheable by design.
  - alp-sdk#2192 (`34a128d09`), `iot` only: the README entropy paragraph and
    `testcase.yaml` drop `CONFIG_ALP_SDK_ALLOW_TEST_ENTROPY=y` from the AEN
    scenario (the SE TRNG now seeds every AEN board).
  - alp-sdk#2173 (`01c347539`), `iot` only: `src/cc3501e_bridge.c`'s LP-pad
    mux also runs on M55-HP, and `testcase.yaml` gains the
    `alp_e1m_aen803_m55_hp` platform.

  **Fourteen `DELIBERATE_EDITS` entries retired, forty-one down to
  twenty-seven** — every `workflow_pointer` entry: `sensor` `board.yaml` x2
  and `prj.conf` x2 (tan-cli#977), `minimal`/`diagnostics` `board.yaml` x4
  and `prj.conf` x4, `iot` `prj.conf` and `multicore-mailbox` `prj.conf`
  (tan-cli#1009). Each qualified the bare `scripts/alp_project.py` in the
  bridge prose #866 deleted, so the three-way merge conflicted on exactly
  those hunks (resolved to the new emit) and the gate's strict half then
  named all fourteen "no longer there". Their `un_edit_*` functions and
  constants are deleted with them (nothing reuses them); `self_check()`'s
  mechanism demo moved to `multicore-mailbox`'s native_sim overlay
  `orchestrator_pointer`, the one remaining entry that is alone on its path.

  **Twenty-four `alp_conf_pregeneration` entries added, twenty-seven up to
  fifty-one** — the new prose's replacement for the bridge. The emit tells
  the reader to write `generated/alp.conf` with `python3
  scripts/gen_example_alp_conf.py <dir>` (every README, ten files) and
  points at that script from `board.yaml` (six) and `prj.conf` (eight). In a
  scaffolded project that step does not work, measured on a fresh
  `tan init --template zephyr-app --som E1M-AEN801` against `34c11c9de`: the
  bare form fails (a scaffold has no `scripts/`), and
  `$ALP_SDK_ROOT/scripts/gen_example_alp_conf.py .` exits 0 having written
  nothing ("matches no Zephyr example core") because it only walks alp-sdk's
  own `examples/`. Without `generated/alp.conf`, every vendored
  `testcase.yaml` scenario (`EXTRA_CONF_FILE=generated/alp.conf`) and every
  documented bare `west build` line names a missing overlay, which Zephyr
  refuses. The README line is therefore re-anchored on
  `tan generate --target zephyr-conf --core <id> --sdk-root "$ALP_SDK_ROOT"
  --output [<dir>/]generated/alp.conf` (`m55_hp`/`m33_sm` for the project
  root, `m55_he` for `multicore-mailbox`'s `./peer`), and the `board.yaml`/
  `prj.conf` pointers name that README step. Measured on fresh scaffolds of
  all ten (template, sku) pairs, each README command run as written: it
  writes `generated/alp.conf` (and `peer/generated/alp.conf` for the
  mailbox), byte-identical to the `build/<core>-zephyr/alp.conf` that
  `tan build --materialise` writes from the plan. `--sdk-root` is spelled
  out because `tan` has no `ALP_SDK_ROOT` env tier. `tan build` itself never
  needed the file. `tests/core/test_template_integrity.py` accepts a
  `generated/` `EXTRA_CONF_FILE` name only where a planned file carries the
  `tan generate ... --output` command for that exact path. The upstream
  prose stays wrong for anyone copying an example out of alp-sdk without
  `tan`; that is alp-sdk's to fix, and these entries retire the moment it is.

  Verified at `34c11c9de`, against a checkout with tags fetched:
  `scaffold_byte_parity.py` **10/10 PASS** (rc 0).

- **Prior vendor point (all templates):** **`79c834e65`**
  (`79c834e654f150816d09c7c92832a2104e76e309`, alp-sdk `dev`) — review of
  tan-cli#1291 (the alp-sdk#2311/#2312/#2288 planner resync), the same
  change that moves `parity.yml`'s `PINNED_SDK_TAG`/
  `PINNED_PLANNER_ORACLE_SDK_REF`, `ci.yml`'s `sdk_parity` `ref:` and
  `test_planner_relocation_freshness.py`'s `PINNED_SDK_COMMIT`/
  `HAND_PORT_PINNED_SDK_COMMIT`. Still untagged (alp-sdk's newest tag is
  `v0.16.0`), so `- Ref:` below stays `v0.16.0` for the same
  `_tag_resolves()` reason as the `722320a1` bullet.

  **Two files changed, one (template, sku) pair each** —
  `edge-ai`/E1M-AEN801's `README.md` and `edge-ai`/E1M-V2N101's
  `README.md`. Every other (template, sku) pair is untouched —
  `scaffold_byte_parity.py` reported 0 diffs for the other eight before
  this re-vendor and still does after.

  **One upstream cause:** alp-sdk#2281 adds `E1M-V2M103`/`E1M-V2N103` to
  the SKU catalogue, and `edge-ai`'s SKU-neutral DEEPX-population sentence
  now names all three SKUs per family ("...`E1M-V2M101`/`E1M-V2M102`/
  `E1M-V2M103` -- not on `E1M-V2N101`/`E1M-V2N102`/`E1M-V2N103`..."), where
  it previously named two. `E1M-V2N101`'s `README.md` is a straight
  re-vendor of the new sentence (no `DELIBERATE_EDITS` entry covers it —
  that transform retired at the `722320a1` re-vendor, see
  `scaffold_byte_parity.py`'s own `un_edit_edge_ai_v2n101_readme_deepx_note`
  docstring). `E1M-AEN801`'s active `deepx_v2m_note` `DELIBERATE_EDITS`
  entry needed its `_EDGE_AI_AEN801_README_DEEPX_NOTE_EMITTED` anchor moved
  to the new three-SKU sentence — the DELIBERATE correction text itself
  (the re-scaffold-not-edit advice) is unchanged, since `E1M-AEN801` still
  cannot flip `som.sku` to any DEEPX SKU without re-scaffolding, three
  siblings or two.

  Verified at `79c834e65`, against a checkout with tags fetched:
  `scaffold_byte_parity.py` **10/10 PASS** (rc 0).

- **Prior vendor point (all templates):** **`c81cb5db`**
  (`c81cb5db9945c8f448a7bb952d374f874e2f42c0`, alp-sdk `dev`) — tan-cli#1275's
  re-pin (the #1269 planner re-sync's hand-finish), the same change that
  moves `parity.yml`'s `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF`,
  `ci.yml`'s `sdk_parity` `ref:` and
  `test_planner_relocation_freshness.py`'s `PINNED_SDK_COMMIT`/
  `HAND_PORT_PINNED_SDK_COMMIT`. Still untagged (alp-sdk's newest tag is
  `v0.16.0`), so `- Ref:` below stays `v0.16.0` for the same
  `_tag_resolves()` reason as the `722320a1` bullet.

  **Six files moved / one file removed / two files added, across two
  (template, sku) pairs** — `iot`/E1M-AEN801 (`CMakeLists.txt`, `README.md`,
  `board.yaml`, `prj.conf`, `src/main.c`, `testcase.yaml`; `native_sim.conf`
  REMOVED, not moved; `src/cc3501e_bridge.c` + `src/cc3501e_bridge.h` ADDED
  -- see the KNOWN UPSTREAM GAP note below for why an addition was needed
  at all) and `multicore-mailbox`/E1M-AEN801 (`board.yaml` only). Every
  other (template, sku) pair is untouched — `scaffold_byte_parity.py`
  reported 0 diffs for all eight before this re-vendor and still does
  after.

  **Two upstream causes, both AEN-only:**
  - **alp-sdk#2112/#2172** (`4e68133b3`) attaches the CC3501E bridge
    (`cc3501e_bridge_bringup()`) before `alp_wifi_open()` on
    `examples/connectivity/mqtt-telemetry` (the `iot` template's canonical
    example) — the app never called it, so `alp_wifi_open()` returned
    `NULL` on real E1M-AEN801 silicon and never reached
    `alp_wifi_connect()`. `CMakeLists.txt` gains
    `target_sources(app PRIVATE src/cc3501e_bridge.c)`.
  - **alp-sdk#2173** (`c81cb5db9`, this pin's own tip commit) fixes the
    mbedtls `ssl_misc.h`/PSA-crypto break at its root
    (`ALP_SDK_MBEDTLS_PSA_CRYPTO` in `zephyr/Kconfig.alp-libraries`), so
    `mqtt-telemetry` no longer needs a `native_sim.conf` to force mbedtls
    off for the native_sim scenario — every target now builds the same
    TLS-enabled configuration the SoM does. This is also what flips
    `CMakeLists.txt`'s `EXTRA_CONF_FILE` ordering from `list(PREPEND ...)`
    back to a plain `list(APPEND ...)` with no preceding rationale
    comment: the caller-override problem `PREPEND` (tan-cli#379) existed
    to solve was specific to the now-deleted `native_sim.conf` overlay.
  - `multicore-mailbox`'s `board.yaml` change is unrelated to either: it is
    alp-sdk#2053's `mram_main.base` resolution (`0x80000000`, not `"TBD"`)
    reaching this template's own carve-out-blocked explanation, the exact
    downstream effect `test_planner_relocation_freshness.py`'s
    `PINNED_SDK_COMMIT` paragraph documents for the planner side.

  **Four of `DELIBERATE_EDITS`' prior forty-five entries retired**, taking
  0 `un_edit_*` functions with them (each retired transform's mechanics-only
  round-trip proof is kept, matching the `un_edit_doc_link_ref` precedent
  this file's `scaffold_byte_parity.py` companion already set) and 41
  entries remain: `iot`/E1M-AEN801's `extra_conf_order` (`CMakeLists.txt`),
  `native_sim_conf_link` and `native_sim_conf_copy_comment` (`README.md`,
  both `native_sim.conf`-referencing), and `fleet_ota_pointer` (`prj.conf`
  — the whole migration-note paragraph it qualified was replaced by
  alp-sdk#2173's new PSA-crypto paragraph). All four existed only to
  qualify or reorder `native_sim.conf`-related content that alp-sdk#2173
  deleted outright, so — like the alp-sdk#1855 retirement above — upstream
  did not merely reword around them, it removed the mechanism entirely.
  `iot`/E1M-AEN801's `workflow_pointer` (`prj.conf`) and
  `multicore-mailbox`/E1M-AEN801's `e1m_modules_pointer` /
  `zephyr_drv_pointer` (`board.yaml`) all survive unchanged, re-applied on
  top of the new emit exactly as written.

  **KNOWN UPSTREAM GAP, worked around here, not fixed at its source:**
  alp-sdk's own `metadata/templates/catalog-v1.json` `iot` entry's
  `files.user_owned` list was never updated for alp-sdk#2112 — it still
  names only `board.yaml`/`prj.conf`/`CMakeLists.txt`/`src/main.c`/
  `README.md`, so `alp_project.py --emit scaffold --template iot --sku
  E1M-AEN801` never returns `src/cc3501e_bridge.{c,h}` even though the
  live `CMakeLists.txt` now references `src/cc3501e_bridge.c`. Confirmed
  by inspection: `rg cc3501e_bridge metadata/templates/catalog-v1.json
  scripts/alp_template.py` returns zero hits in the bound `c81cb5db`
  checkout. Measured, not theoretical: without this workaround,
  `tan/core/scaffold.py`'s own `TemplateDataError` cross-check (every
  `target_sources()` token in a vendored `CMakeLists.txt` must name a file
  the tree actually carries) refuses this exact scaffold outright rather
  than shipping one that fails to link. Both files are declared in
  `scaffold_byte_parity.py`'s `NON_ENVELOPE_EXTRAS` (the same mechanism
  `native_sim.conf`/tan-cli#379 uses) and vendored from the catalog
  example's real, on-disk copy — real upstream bytes, not invented
  content, so byte-parity holds. This is an alp-sdk CATALOG defect, not a
  tan-side one; `scaffold_byte_parity.py`'s job is byte-parity with what
  the live emit + declared extras produce, not correctness of alp-sdk's
  own `user_owned` list. Filed as **alplabai/alp-sdk#2241** (this repo has
  no standing to edit `metadata/templates/catalog-v1.json` itself); treat
  this workaround as temporary, not the permanent shape, and drop it once
  #2241 lands and re-vendoring picks the files up from the envelope
  directly.

  Verified at `c81cb5db`, against a checkout with tags fetched:
  `scaffold_byte_parity.py` **10/10 PASS** (rc 0).

- **Prior vendor point (all templates):** **`ff27f179`**
  (`ff27f179c3baa9e04e8b6a536a4e0b8cee7be7b2`, alp-sdk `dev`) —
  tan-cli#1151's re-pin (the #1118 planner re-sync), the same change that
  moves `parity.yml`'s `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF`,
  `ci.yml`'s `sdk_parity` `ref:` and
  `test_planner_relocation_freshness.py`'s `PINNED_SDK_COMMIT`/
  `HAND_PORT_PINNED_SDK_COMMIT`. Still untagged at the time (alp-sdk's
  newest tag was `v0.16.0`), so `- Ref:` below stays `v0.16.0` for the same
  `_tag_resolves()` reason as the `722320a1` bullet.

  **Nine files moved across six (template, sku) pairs** —
  `edge-ai`/E1M-AEN801 (`src/main.c`), `edge-ai`/E1M-V2N101 (`src/main.c`),
  `iot`/E1M-AEN801 (`board.yaml`, `src/main.c`),
  `multicore-mailbox`/E1M-AEN801 (`src/main.c`), `sensor`/E1M-AEN801
  (`board.yaml`, `src/main.c`) and `sensor`/E1M-V2N101 (`board.yaml`,
  `src/main.c`). `diagnostics` and `minimal` are untouched at both SKUs.

  **One upstream cause: alp-sdk#1855** (`5c33ef04`, alp-sdk#1906). Its
  `scripts/alp_template.py` change makes the emit itself rewrite a bare
  `docs/*.md` or `examples/<category>/<name>[/<subpath>]` mention in PROSE
  — a `board.yaml` or `src/*.c` comment with no `[...](...)` around it —
  into the same absolute GitHub URL a markdown link already got, and keeps a
  trailing `/<subpath>` when collapsing a template's own example path to
  `.`. Every byte that moved in these nine files is that one substitution.

  **Seventeen of `DELIBERATE_EDITS`' prior sixty-two entries retired as a
  direct result**, taking 11 `un_edit_*` functions and 22 constants with
  them (45 entries remain). This is the cleanest retirement reason the table
  has had: these entries exist *only* to qualify the bare referents the emit
  now rewrites on its own, so upstream did not merely reword around them —
  it took over their job. `multicore-mailbox`'s `peer_build_path`
  (tan-cli#1009) is the proof: tan's hand-fix and alp-sdk#1855's fix produce
  **byte-identical** output (`./peer`), so that file needed no re-vendor at
  all, only the now-redundant entry dropped.

  Retired: `edge-ai` `model_readme_pointer_1`/`_2` (x2 SKUs), `iot`
  `cc3501e_bridge_pointer` (`board.yaml` + `src/main.c`) and
  `sensor_template_pointer`, `multicore-mailbox` `peer_build_path` and
  `peer_main_pointer`, `sensor` `historical_note_v2n_pointer`
  (`board.yaml` + `src/main.c`, x2 SKUs), `init_fail_scanner_pointer` (x2
  SKUs) and `pattern_paragraph` (x2 SKUs). That last one was tan-cli#924's
  final live entry, so tan-cli#924 now has no entry in the table.

  **NOT retired, and this is the entry that had to be walked rather than
  batched:** `sensor`'s `historical_note_boards_pointer` (both SKUs). It
  sits in the SAME re-flowed `NOTE (#1269):` paragraph as the retired
  `historical_note_v2n_pointer`, so a `--theirs` merge of that hunk dropped
  it silently — but it qualifies bare `metadata/boards/e1m-evk.yaml` /
  `e1m-x-evk.yaml` mentions, and alp-sdk#1855 deliberately leaves
  `metadata/` and `scripts/` alone (its own `_BARE_REPO_PATH_RE` comment
  says so). Upstream did NOT take over this one's job, so it was re-applied
  on top of the new emit rather than retired. `scaffold_byte_parity.py`'s
  own "declares an edit that is no longer there" self-check is what caught
  the drop; the 19 entries it flagged were 17 genuinely superseded plus
  these 2 pieces of collateral, and the difference had to be read per entry.

  Verified at `ff27f179`, against a checkout with tags fetched:
  `scaffold_byte_parity.py` **10/10 PASS** (rc 0).

- **Prior vendor point (all templates):** **`722320a1`**
  (`722320a1abe3cea675e99e97300b8a484b4e8464`, alp-sdk `dev`, 63 commits past
  `v0.16.0`/`eb96112b`) — tan-cli#996/#1001's re-pin, the same change that
  moves `parity.yml`'s `PINNED_SDK_TAG`/`PINNED_PLANNER_ORACLE_SDK_REF` and
  `test_planner_relocation_freshness.py`'s `PINNED_SDK_COMMIT`/
  `HAND_PORT_PINNED_SDK_COMMIT`. Not tagged (alp-sdk's newest tag is still
  `v0.16.0`) — `- Ref:` below stays `v0.16.0` because `_docs_ref()`'s
  `_tag_resolves()` guard still degrades to the last RESOLVING tag, not to
  this untagged commit.

  **Twenty files moved across seven (template, sku) pairs** —
  `diagnostics`/E1M-AEN801 (`README.md`), `diagnostics`/E1M-V2N101
  (`README.md`), `edge-ai`/E1M-AEN801 (`README.md`, `src/main.c`),
  `edge-ai`/E1M-V2N101 (`README.md`, `src/main.c`), `iot`/E1M-AEN801
  (`README.md`, `board.yaml`), `sensor`/E1M-AEN801 (`README.md`,
  `board.yaml`, `boards/native_sim_native_64.conf`,
  `boards/native_sim_native_64.overlay`, `src/main.c`, `testcase.yaml`) and
  `sensor`/E1M-V2N101 (the same six paths as its sibling SKU). `minimal` and
  `multicore-mailbox` are untouched at both SKUs (`scaffold_byte_parity.py`
  reported 0 diffs for both before this re-vendor and still does after).

  Unlike every prior vendor-point move recorded here, this one is NOT just a
  doc-link ref bump — real `examples/**` content changed inside the
  `eb96112b..722320a1` window and the vendored bytes follow it:
  `examples/peripheral-io/i2c-master`'s underlying chip swapped TMP112 ->
  BMP581 (alp-sdk#1269, `sensor`'s own catalog entry), which is why `sensor`
  moved all six of its files rather than just `README.md`;
  `examples/ai/cold-chain-monitor`'s README/`src/main.c` gained real
  doc-link/units-test pointers on their own (superseding entry 4's
  `DELIBERATE_EDITS`, see "Deliberate edits on top of the emit" below); and
  `examples/connectivity/mqtt-telemetry`'s README gained a `tan init`/
  `tan build` customer-workflow rewrite plus a TMP112 -> BMP581 sensor-link
  swap of its own (`iot`). Twenty of `DELIBERATE_EDITS`' prior thirty-one
  entries retired as a direct result — their declared anchors stopped
  matching this reworded prose verbatim; see "Deliberate edits on top of the
  emit" below for the full retirement accounting, and
  `scaffold_byte_parity.py`'s own `DELIBERATE_EDITS` block comment for the
  per-entry reasoning.

  Verified at `722320a1`, against a checkout with tags fetched:
  `scaffold_byte_parity.py` **10/10 PASS** (rc 0; `multicore-mailbox` is a
  10th (template, sku) pair not present at the `eb96112b` vendor point's own
  9/9 count above — tan-cli#996/#1001 adds it, unrelated to this re-vendor).

- **Prior vendor point:** **`eb96112b`**
  (`eb96112ba7d1cc3b4084c985962ea31772177d74`, alp-sdk — the
  `release/v0.16.0-merge` merge, tagged `v0.16.0` the same day, 2026-08-23) —
  tan-cli#891's pin bump. NOT a planner audit: the vendored fixtures and the
  checkout `parity.yml`'s seam1 job compares against have to name the same
  commit, and `contract/fixtures/toolchains/toolchains.json` was re-vendored
  from `v0.16.0` first (tan-cli#888), which left `PINNED_SDK_TAG` behind it.
  **Seven** files moved, all `README.md`: `diagnostics`/E1M-AEN801,
  `diagnostics`/E1M-V2N101, `iot`/E1M-AEN801, `minimal`/E1M-AEN801,
  `minimal`/E1M-V2N101, `sensor`/E1M-AEN801 and `sensor`/E1M-V2N101. The only
  change in each is the doc-link ref: `blob/main/` → `blob/v0.16.0/` (file
  links) and `tree/main/` → `tree/v0.16.0/` (directory links) — 10 of the 40
  changed links across these seven files are `tree/`, not `blob/`.

  **This is exactly the move the `94378a05` entry below predicted, arriving
  the day it said it would.** `eb96112b` is itself tagged `v0.16.0`, so
  alp-sdk#1535's `_tag_resolves()` guard in `_docs_ref()` now finds the tag
  and renders the version link instead of degrading to `main` — the first
  vendor point where that guard actually fires with a resolving tag. `tan/
  planner/template.py` carries the same guard (ported at tan-cli#846), so
  tan's own emit agrees and no code moved, only the vendored bytes.

  `iot`/E1M-AEN801's `CMakeLists.txt` still carries the standing
  `DELIBERATE_EDITS` entry (tan-cli#379's `list(PREPEND EXTRA_CONF_FILE
  ...)`) and was NOT re-vendored. Verified at `eb96112b`, against a checkout
  with tags fetched: `scaffold_byte_parity.py` **9/9 PASS** (rc 0). The same
  commit without tags reproduces 7 FAIL / 2 PASS every time — `_docs_ref()`'s
  `_tag_resolves()` guard reads only the checkout's local refs, never the
  network — which is what this table's own 9/9 claims depend on: `parity.yml`
  and `ci.yml` now clone alp-sdk with `fetch-tags: true` (tan-cli#891), so a
  tagged clone is what CI actually measures, not a hand-run artefact.

- **Prior vendor point:** **`94378a05`**
  (`94378a056549c7377d714a7f2b68878aca8fea01`, alp-sdk `dev`) — tan-cli#846's
  pin bump, which moves `parity.yml`'s `PINNED_SDK_TAG`, `ci.yml`'s
  `sdk_parity` `ref:` and `PINNED_SDK_COMMIT` past alp-sdk#1535. **Seven**
  files moved, all `README.md`: `diagnostics`/E1M-AEN801,
  `diagnostics`/E1M-V2N101, `iot`/E1M-AEN801, `minimal`/E1M-AEN801,
  `minimal`/E1M-V2N101, `sensor`/E1M-AEN801 and `sensor`/E1M-V2N101. The only
  change in each is the doc-link ref: `blob/v0.15.0/` → `blob/main/`.

  **This is a re-vendor ONTO `main`, deliberately, and it is not drift.**
  `94378a05` sits past alp-sdk's `v0.16.0` version bump
  (`metadata/sdk_version.yaml`: `version: 0.16.0`, `status: released`) while
  alp-sdk's tag list holds `v0.14.0`, `v0.15.0`, `v0.15.0-rc1` and
  `v0.16.0-rc1` — no `v0.16.0`. Before alp-sdk#1535 that combination made
  `_docs_ref()` pin every scaffolded README to
  `https://github.com/alplabai/alp-sdk/blob/v0.16.0/docs/...`, which 404s;
  #1535 adds `_tag_resolves()` so a declared-but-unresolvable tag degrades to
  `main` instead. tan-cli#846 ports the same guard into
  `tan/planner/template.py`, so tan's own emit agrees. The vendored bytes here
  follow the emit, not the other way round.

  This DID move again — back to `v0.16.0` — the day alp-sdk cut that tag; see
  the `eb96112b` entry above.

  `iot`/E1M-AEN801's `CMakeLists.txt` still carries the standing
  `DELIBERATE_EDITS` entry (tan-cli#379's `list(PREPEND EXTRA_CONF_FILE
  ...)`) and was NOT re-vendored. Verified at `94378a05`:
  `scaffold_byte_parity.py` **9/9 PASS** (rc 0); 7 FAIL / 2 PASS before the
  re-vendor.

- **Vendor point before `94378a05`:** **`d00dbdc1`**
  (`d00dbdc124491c89f68f404cd7ac9d26127f038f`, alp-sdk `dev`) — tan-cli#560's
  re-sync, which moves `PINNED_SDK_COMMIT`/`HAND_PORT_PINNED_SDK_COMMIT` past
  alp-sdk#1394/#1399 (`c07254b2`) and #1400 (`739e998b`), both landed in the
  `HAND_PORT_HASHES` file `scripts/alp_template.py`. #1400 added
  `_rewrite_stale_sdk_root_comment()`, which rewrites the `ALP_SDK_ROOT`
  comment paragraph in every emitted `CMakeLists.txt` that carries the
  in-tree `../../..` guess block. **Four** files moved, all `CMakeLists.txt`:
  `edge-ai`/E1M-AEN801, `edge-ai`/E1M-V2N101, `minimal`/E1M-AEN801 and
  `minimal`/E1M-V2N101; `edge-ai`'s pair also gains #1390's
  `OUTPUT_VARIABLE`/`ERROR_VARIABLE` capture on `execute_process`, folded
  into the same alp-sdk range.

  **Re-vendoring was necessary but not sufficient.** `scripts/alp_template.py`
  is a `HAND_PORT_HASHES` file, so this re-sync also ports
  `_rewrite_stale_sdk_root_comment()` and the loop-based
  `_scaffold_cmakelists` into `tan/planner/template.py` itself (kept in step
  with `_derive_pin_doc_renames`'s alp-sdk#1394 collision guard, the other
  behavioural delta in this same file across the range) — see that module's
  own history. `scaffold_byte_parity.py` (vendored bytes vs. the SDK emit)
  alone would have gone green on the re-vendor without the emitter port;
  `test_planner_emit_parity.py` (tan's OWN emit vs. the SDK emit) is what
  actually exercises the ported code.

  `iot`/E1M-AEN801's `CMakeLists.txt` still carries the standing
  `DELIBERATE_EDITS` entry (tan-cli#379's `list(PREPEND EXTRA_CONF_FILE
  ...)`) and was NOT re-vendored — re-vendoring it would silently revert that
  fix. Verified at `d00dbdc1`: `scaffold_byte_parity.py` **9/9 PASS** (rc 0).

- **Vendor point before `d00dbdc1`:** **`f30f4d4b`** (alp-sdk `dev`,
  the commit `parity.yml`'s `PINNED_SDK_TAG` named when that was captured) —
  re-vendored by the tan-cli#543/#544/#545 planner re-sync. **Eleven** files
  moved:
  - The **seven** `README.md` doc-link files (`diagnostics`, `minimal` and
    `sensor` for both SKUs, plus `iot`/E1M-AEN801) change only
    `blob|tree/v0.15.0-rc1/` → `blob|tree/v0.15.0/`. Those bytes are now the
    EMIT'S OWN: alp-sdk has since cut the real `v0.15.0` tag (`e2928b9f`), so
    tan-cli#384's seven `DELIBERATE_EDITS` entries in
    `tests/parity/scaffold_byte_parity.py` are **RETIRED** rather than
    re-pointed — that module's doctrine makes an `un_edit` with nothing left
    to undo a hard failure, so a healed divergence must force its entry out.
    The `un_edit_doc_link_ref` transform is kept for the next pre-release
    vendor point.
  - `edge-ai`'s **two** `README.md` files gain the alp-sdk#1266 board-target
    rewrite, and its **two** `testcase.yaml` files follow their example's
    current content. `edge-ai/*/testcase.yaml` is RETAINED, not dropped: the
    catalog record still carries
    `testcase_yaml: ["examples/ai/cold-chain-monitor/testcase.yaml"]` and the
    file exists on disk, so `augment_with_example_extras` diffs it like any
    other file (both `edge-ai` pairs report 8 files, not 6).
  - `iot`/E1M-AEN801's `CMakeLists.txt` keeps its tan-cli#379 deliberate edit
    and was NOT rewritten.

  Re-vendored by re-running the live emit through
  `tests/parity/scaffold_byte_parity.py`'s OWN `discover_vendored_matrix` +
  `emit_live_scaffold` + `augment_with_example_extras`, writing each changed
  path with `newline="\n"` and never touching a `DELIBERATE_EDITS` path — the
  same throwaway-driver shape as the bumps below, run on Linux (Python
  3.12.3). Verified after: `scaffold_byte_parity.py --sdk <f30f4d4b>` rc 0,
  **9/9** (template, sku) pairs PASS.

  This bump lands in the SAME commit as the `PINNED_SDK_TAG` move and the
  `tan/planner/` port it depends on, because either half alone reds a seam.

- **Previous vendor point:** **`v0.15.0-rc1`** (`996937ac`) —
  the release tag, re-vendored to match `parity.yml`'s `PINNED_SDK_TAG` move
  off `v0.14.0`. Same seven `README.md` files as the v0.14.0 bump below and
  NOTHING else: every changed line differs only by the doc-version link
  `blob/v0.14.0/` → `blob/v0.15.0/` (the SDK's own doc-link renderer drops the
  `-rc1` suffix; verified line-for-line, `git diff | grep -vc
  "v0\.1[45]\.0"` returns 0). No schema, core, peripheral or `board.yaml`
  content changed — in particular alp-sdk#1068 (`CONFIG_USE_DT_CODE_PARTITION`
  in the AEN board `_defconfig`) touches none of `--emit scaffold`'s output;
  `edge-ai` (whose README carried no version-pinned links at this vendor
  point — since superseded, see the v0.14.0 bullet below and entry 4 under
  "Deliberate edits on top of the emit") diffed clean at 0/8 files, confirming
  it. No `PINNED_SDK_COMMIT`/`PINNED_HASHES` re-audit was
  needed either: `scripts/alp_orchestrate/` is byte-identical between
  `0f3cefbe` (the planner's last audit point) and this tag.
  - Re-vendored by re-running the live emit through
    `tests/parity/scaffold_byte_parity.py`'s OWN `discover_vendored_matrix` +
    `emit_live_scaffold`, writing each changed path with `newline="\n"` — the
    same throwaway-driver shape as the v0.14.0 bump below, run on Windows
    (Python 3.12.10; the "needs WSL" note two bumps below was already
    superseded — see that entry).
  - **Diverged from `crates/tan-core/src/wizard/vendored/` on purpose.**
    That tree was frozen at `v0.14.0` (`ef79eab0`) and never re-vendored; this
    one is what a Python `tan` actually reads, so it tracks `PINNED_SDK_TAG`.
    tan-cli#269 has since deleted `crates/` outright, which makes this the only
    vendored scaffold tree in the repo. The obsolete
    Python-vs-Rust byte-identity test was retired; the shipping tree is guarded
    by its LF-only unit test and by `tests/parity/scaffold_byte_parity.py`
    against the live pinned SDK instead.
  - **The vendor ref and `parity.yml`'s `PINNED_SDK_TAG` are NOT the same ref,
    and that is deliberate.** The pin is `f4d87a1f` (tan-cli#320, a commit past
    `v0.15.0-rc1` — see that variable's own comment for why), while this tree
    stays captured at the `v0.15.0-rc1` TAG, because the links below have to
    name a ref a customer can open in a browser and `v0.15.0` does not exist
    (tan-cli#384). Re-measured at `f4d87a1f`: `--emit scaffold` is
    byte-identical to this tree across all 9 (template, sku) pairs except the
    two deliberate edits below — no `board.yaml`, `prj.conf`, `src/` or
    `CMakeLists.txt` content moved in that range. That is what makes the split
    safe; it is not a licence to let the two drift unchecked, and
    `scaffold_byte_parity.py` is what re-checks it.
  - Bumping that pin drives all FOUR parity gates — it re-vendors this tree,
    the bootstrap manifest fixture, the toolchain lock and the kconfig golden
    together, or the gates go red. They are one atomic unit, not four
    independent bumps. (The toolchain lock and kconfig fixture needed no byte
    change this round — see each gate's own re-run notes; only this tree and
    the bootstrap manifest fixture had real drift.)
  - Re-vendored by re-running the emit, not by editing these files. A
    hand-edit that happens to match today is a copy that drifts tomorrow;
    the point of this tree is that it is generated.
- Repo: `alplabai/alp-sdk`
- Ref: `v0.19.0-rc3` — the ref every shipped doc link in this tree pins, and the
  one `tests/core/test_template_integrity.py` reads off THIS line to check
  them against. It is the emit's OWN rendered ref rather than a hand-edit:
  the emit renders the link ref from the SDK's `VERSION` (dropping any
  pre-release suffix), so **tan-cli#384's hand-edit is retired and the seven
  `DELIBERATE_EDITS` entries with it.** Links resolve as emitted.

  It moved off `main` (tan-cli#846's pin bump) to `v0.16.0` (tan-cli#891) the
  day alp-sdk actually cut that tag — the emit doing its job, not a lost pin.
  alp-sdk#1535 added `_tag_resolves()` to `_docs_ref()`: the declared
  `v<version>` has to RESOLVE before a scaffold pins to it. `eb96112b` is
  itself tagged `v0.16.0`, so the guard finds it and renders the version link
  instead of degrading to `main`. See the `eb96112b` bullet above for the
  full re-vendor.
- Commit: **`a911e7095`** (alp-sdk `dev`, full sha
  `a911e7095034d2141d8a490ceca53af577bf05f5`) — the checkout the emit was RUN
  against, matching the "Current vendor point" bullet above, asserted equal
  to it by
  `python/tests/core/test_template_integrity.py::
  test_the_manifest_states_one_vendor_point_not_two`.

  This line used to say `76da4ef2e` (tan-cli#1812), and before that `d844ebbfe` (tan-cli#1791), and before that `2885248c6` (tan-cli#1754), and before that `10bf23b10` (tan-cli#1631), and before that `a73f2cd12` (tan-cli#1665), and before that `f35b289ba` (tan-cli#1688), and before that `023002f0b` (tan-cli#1650), and before that `0d2018149` (tan-cli#1634), and before that `94725ffb1` (tan-cli#1593), and before that `84132b98a` (tan-cli#1258), and before that `1d20103ba` (tan-cli#1487), and before that
  `5a612e24a` (tan-cli#1216), and before that
  `a5a137c7b` (tan-cli#1393), and before that
  `0dee99fb5` (tan-cli#1440), and before that
  `c4eb27645` (tan-cli#1427), and before that
  `030de105d` (tan-cli#1401), and before that
  `2d2a85333` (tan-cli#1216), and before that
  `ac0e2a5e0` (tan-cli#1309), and before that
  `34c11c9de` (tan-cli#1278), and before that
  `79c834e65` (the alp-sdk#2311/#2312 re-sync), and
  before that `c81cb5db` (review of tan-cli#1291, this pin's own
  prior value), and before that `ff27f179` (tan-cli#1275), and before that
  `eb96112b` (tan-cli#996/#1001), and before that
  `94378a05` (tan-cli#846) and, before that, `f30f4d4b`
  and assert it was "the same commit `parity.yml`'s `PINNED_SDK_TAG` now
  names". Both halves went stale, and in that order. tan-cli#582 wrote it on
  2026-08-09, setting the vendor point, this line and the pin all to
  `f30f4d4b`. The IDENTITY broke the same day — tan-cli#593 moved the pin to
  `ccd34f06` 21h44m later — and the COMMIT went stale on 2026-08-13, when
  tan-cli#714 moved the tree to `d00dbdc1` and left this line behind.
  tan-cli#851 then re-vendored onto `94378a05` and demoted `d00dbdc1` to
  history, without this line moving either time. Nothing read it, so nothing
  could say.

  The two refs are not independent by design: #714 and #851 each set the
  vendor point and the pin together, so they are equal at capture and diverge
  only as the pin keeps moving afterwards — which is what "PINNED_SDK_TAG has
  since moved past this vendor point, deliberately" above describes.

  Distinct from `Ref:` on purpose, and the distinction is NOT tag-vs-commit:
  `Ref:` is `main` today, for the reason the `Ref:` bullet gives. `Ref:` is
  what the rendered LINKS name; `Commit:` is where the BYTES came from.
- Previous: `v0.15.0-rc1` (release tag) / **`996937ac`** — the seven READMEs
  described in the entry below. History below.
- Previous: **v0.14.0 (`ef79eab0`)** — the release tag, re-vendored for tan
  v0.4.1. Seven `README.md` files moved (`diagnostics`, `minimal` and `sensor`
  for both SKUs, plus `iot`/E1M-AEN801), and NOTHING else: all 40 changed
  lines differ only by the doc-version link `blob/v0.13.0/` → `blob/v0.14.0/`,
  verified line-for-line. No schema, core, peripheral or `board.yaml` content
  changed. `edge-ai` was untouched for both SKUs at this vendor point because
  its README carried no version-pinned links at all — no longer true: the
  current vendor point's `## Model`/`## Tests` rewrite (entry 4 under
  "Deliberate edits on top of the emit") adds four, pinned at `v0.16.0`.
  - Re-vendored by re-running the live emit through
    `tests/parity/scaffold_byte_parity.py`'s OWN `emit_live_scaffold`, so the
    bytes written are by construction the bytes that gate compares against —
    not a hand-substitution that happens to match. Run from WSL: the emit needs
    a Linux host, and the gate cannot be checked on Windows at all.
  - Prior vendor point: `cdfe13684e362c75f6df2b190ec1c3e736c48731` —
    alp-sdk#1016, which rewrote the `Customer workflow:` header from "copy this
    directory … and `west build`" to "`tan init --from-example
    <category>/<name>` … and `tan build`" (ADR-0020: tan is the whole command
    surface) in the example `board.yaml` files it touched. Six VENDORED
    `board.yaml` files moved here as a result; comment-only. (Upstream #1016
    touched 33 example files — the six is this tree's count, not its.)

    NOT every example: #1016 left four `Customer workflow:` headers untouched
    upstream, and one of them is vendored here —
    `examples/connectivity/mqtt-telemetry/board.yaml`, whose copy at
    `iot/E1M-AEN801/board.yaml:21-23` still says `west build`, byte-faithful
    to a file still un-rewritten on alp-sdk `origin/dev` and `origin/main`.
    It is the only one of the four that is a Zephyr `west build` flow.

    It is NOT the only vendored text routing a customer around `tan`: all NINE
    vendored `README.md` files document `west build`/`west flash` and none
    mentions `tan` (measured). The `board.yaml` comment is the smaller half.
    Fixing either is an alp-sdk change plus a re-vendor — a hand-edit here is
    possible via `scaffold_byte_parity.py`'s `DELIBERATE_EDITS`, but it books
    a standing divergence somebody unwinds when upstream lands. This is (c2)
    of tan-cli#821, which closes without fixing it (the PR fixes (a) only);
    filed upstream as alp-sdk#1689 (not yet landed — no
    `DELIBERATE_EDITS` entry here for it, per the same reasoning entry 4 in
    "Deliberate edits on top of the emit" gives for `edge-ai`'s pointers: this
    is the smaller half of a wider `west`-vs-`tan` gap every README already
    shares, not a defect isolated enough to book a standing divergence for
    on its own).
- Previous: **v0.13.0 (`93ef5726`)** — `minimal` was re-vendored at this commit
  (only its `README.md` doc-version link changed, `v0.11.1` -> `v0.13.0`; the
  scaffold content itself is unchanged since the `a0849e10` vendor point
  below). `sensor` and `edge-ai` were vendored fresh at this same commit --
  `edge-ai` supersedes the `edge-ai-starter` flag this manifest carried
  before v0.13.0 (see "Template-id mapping" below).
  - Prior vendor point: `a0849e10` (`feat(build-plan): --emit scaffold
    derives cores per SKU + adapts scaffold content (#864) (#877)`) —
    re-vendored from this commit (tan-cli#25 had vendored `75ef3b02`, before
    #877 fixed `--emit scaffold` deriving the wrong, non-buildable Alif
    `m55_hp` core for every SKU including `E1M-V2N101`; see "App-core
    disagreement" below).
- **`diagnostics`/`iot` vendor point:** commit
  `0ed078a6d04f4072ab00d8ce92cb2ac82f7adcbc` — an `alp-sdk` `dev` commit, 31
  commits past `v0.13.0`, pinned as `tan-cli`'s own
  `.github/workflows/parity.yml` `PINNED_SDK_TAG` at vendor time. alp-sdk#903
  (closed) added both catalog entries; vendored at this exact SHA (rather
  than a later `dev` tip) so the checked-in bytes match what `parity.yml`'s
  own `scaffold_byte_parity.py` step already re-verifies on every PR.
- Command: `PYTHONPATH=$SDK/scripts python3 scripts/alp_project.py --emit
  scaffold --template <id> --sku <SKU>`

### Deliberate edits on top of the emit

The rule above ("re-vendored by re-running the emit, not by editing these
files") has standing exceptions, each because the emit's own output is wrong
for a customer and the fix lives in alp-sdk, not here. Each is a real diff
`tests/parity/scaffold_byte_parity.py` would otherwise report, and each
disappears on its own the moment alp-sdk fixes it and this tree is
re-vendored — nothing here needs unwinding by hand.

The `DELIBERATE_EDITS` table below currently carries **fifty** live entries
(counted from `scaffold_byte_parity.py`'s own `DELIBERATE_EDITS`
dict, not by hand). The tan-cli#1593 re-vendor past `65b7c5a64` brings the `som.hw_rev: r2` line
from the emit and retires the ten `hw_rev_pin` entries tan-cli#1600 had added.
The `34c11c9de` re-vendor retired fourteen of the
forty-one below — every `workflow_pointer` entry — and added twenty-four
`alp_conf_pregeneration` entries (see the "Current vendor point" bullet
above), so the itemised walk that follows is the HISTORY of how the table
reached sixty-two and then forty-one, not today's contents:
one `multicore-mailbox`/`E1M-AEN801` entry for the
leading "blocked ahead" caveat (tan-cli#864 Q5, see entry 9 below), the
`iot` CMakeLists edit (entry 2), two `iot`/`E1M-AEN801` `README.md` entries
for the `native_sim.conf` link and "copy it in first" comment (tan-cli#1001
review, see entries 13/14 below), one `edge-ai`/`E1M-AEN801` `board.yaml`
entry and one `edge-ai`/`E1M-AEN801` `README.md` entry for the DEEPX
retarget comment/sentence pair (tan-cli#814, re-anchored tan-cli#1001
review, see entries 5/6 below), two `sensor`/`src/main.c` entries (one per
SKU) for the header-comment `Contrasts with... i2c-scanner` paragraph
(tan-cli#924, see entry 11 below), six more for
`diagnostics`/`E1M-V2N101`'s Alif/AEN801-shaped `src/main.c`/`README.md`
bytes (tan-cli#932, see entry 8 below), twenty-four more for the
remaining bare cross-repo referents PR #975's review round scoped out of
that PR, **re-derived against this same tan-cli#996/#1001 re-vendor**
(tan-cli#977, see entry 15 below) — two SKUs each across `sensor`'s
`src/main.c` (five substitutions: the `Hardware:` paragraph, the `#1269`
historical note, the `BMP581_ADDR_7BIT` doc-comment's two referents, and
the `bmp581_init` failure doc-comment), `sensor`'s `board.yaml` (five
substitutions: the Customer-workflow paragraph, the chip-classification
paragraph's two referents, and the `#1269` historical NOTE's two
referents), `sensor`'s `prj.conf` (one substitution), and `minimal`'s
`README.md` (one substitution, the template's first `DELIBERATE_EDITS`
entry), twenty-one more for the sibling sites entry 15's own sweep
stopped one template short of (tan-cli#1009, PR #1009's round-two review,
see entry 16 below) across `minimal`/`diagnostics` `board.yaml` (four),
`minimal` `prj.conf` (two), `diagnostics` `prj.conf` (two), `iot`
`board.yaml` (one), `iot` `prj.conf` (two), `iot` `src/main.c` (two),
`edge-ai` `src/main.c` (four), and `multicore-mailbox` `board.yaml` (one),
native_sim overlay (one), `prj.conf` (one), and `src/main.c` (one), and
three more the round-two sweep itself missed (tan-cli#1009, PR #1009's
round-three review, see entry 17 below): `multicore-mailbox`'s
`board.yaml` (a second bare referent, three lines from the one entry 16
already qualified), and two `README.md` sites (a link-label mislabel
byte-for-byte matching entry 16's `src/main.c` fix, and a `west build`
command that names a path that does not exist in a scaffolded project).
That is `1 + 1 + 2 + 2 + 2 + 6 + 24 + 21 + 3 = 62` -- the table as it stood
at tan-cli#1009, which is what the derivation above walks. tan-cli#1151's
`ff27f179` re-vendor then retired **seventeen** of those (enumerated under
"Current vendor point" above), leaving the **forty-five** this section opens
with. `test_the_manifest_deliberate_edit_count_matches_the_table` pins that
forty-five -- not the sixty-two derived here -- against
`len(DELIBERATE_EDITS)` itself, the drift this paragraph shipped with nothing
catching before tan-cli#932. tan-cli#384's
seven `README.md` doc-link entries
are NOT among them — they were RETIRED when alp-sdk cut the real `v0.15.0`
tag (see "Current vendor point" above); listed here only as history, not as
a current exception. tan-cli#501's four `sensor`/`diagnostics` CMakeLists
edits were REVERTED (see entry 3 below) — the theory behind them measured
false, so those four files carry no deliberate edit at all now.

**tan-cli#1275 (the `c81cb5db` re-vendor) retired four more entries**,
forty-five down to forty-one, taking 0 `un_edit_*` functions with it (each
retired transform's mechanics-only round-trip proof is kept in
`scaffold_byte_parity.py`'s `self_check()`, the same treatment
`un_edit_doc_link_ref` already got when ITS own registration retired).
Retired: `iot`/`E1M-AEN801`'s `extra_conf_order` (`CMakeLists.txt`, entry 2
above) and its `README.md` `native_sim_conf_link`/`native_sim_conf_copy_
comment` pair (entries 13/14 above) — all three qualified or reordered
`native_sim.conf`-referencing content that alp-sdk#2173 deleted outright
when it fixed the mbedtls PSA-crypto break at its root, so `mqtt-telemetry`
no longer ships (or needs) a `native_sim.conf` at all; and `iot`/
`E1M-AEN801`'s `prj.conf` `fleet_ota_pointer` (the migration-note paragraph
it qualified was replaced wholesale by alp-sdk#2173's new paragraph). See
the "Current vendor point" bullet above for the full re-vendor accounting,
including a KNOWN UPSTREAM GAP flagged there (not fixed by this change):
alp-sdk's own `metadata/templates/catalog-v1.json` `iot` entry was never
updated for the `cc3501e_bridge.{c,h}` dependency alp-sdk#2112 added.

**tan-cli#1151 (the `ff27f179` re-vendor) retired seventeen entries in one
change**, sixty-two down to forty-five, taking 11 `un_edit_*` functions and
22 constants with them. Unlike the `722320a1` round below, these did not go
stale from alp-sdk rewording the surrounding prose: alp-sdk#1855 makes the
EMIT ITSELF do what each of these entries was doing by hand — rewrite a bare
`docs/*.md` / `examples/<category>/<name>[/<subpath>]` referent in a
`board.yaml` or `src/*.c` comment into an absolute GitHub URL. Upstream took
over their job. `multicore-mailbox`'s `peer_build_path` (tan-cli#1009) is
the clearest case: tan's hand-fix and alp-sdk's produce **byte-identical**
output (`./peer`), so that file needed no re-vendor at all — only the
now-redundant entry dropped.

Retired: `edge-ai` `model_readme_pointer_1`/`_2` (both SKUs), `iot`
`cc3501e_bridge_pointer` (`board.yaml` + `src/main.c`) and
`sensor_template_pointer`, `multicore-mailbox` `peer_build_path` and
`peer_main_pointer`, `sensor` `historical_note_v2n_pointer` (`board.yaml` +
`src/main.c`, both SKUs), `init_fail_scanner_pointer` (both SKUs) and
`pattern_paragraph` (both SKUs) — that last being tan-cli#924's final live
entry, so tan-cli#924 now has none.

**Two entries were flagged by the same self-check and deliberately NOT
retired**, which is why this round was walked per entry instead of
batch-dropped. `sensor`'s `historical_note_boards_pointer` (both SKUs) lives
in the same re-flowed `NOTE (#1269):` paragraph as the retired
`historical_note_v2n_pointer`, so taking upstream's whole hunk dropped it
silently — but what it qualifies is a bare `metadata/boards/e1m-evk.yaml` /
`e1m-x-evk.yaml` mention, and alp-sdk#1855 leaves `metadata/` and `scripts/`
alone on purpose (its own `_BARE_REPO_PATH_RE` comment says why). Upstream
did not take over that job, so the edit was RE-ANCHORED and re-applied on top
of the new emit. Nineteen flagged, seventeen retired, two re-anchored.

Re-anchoring was not optional, and the first attempt at it shipped a real
defect worth recording: the entry's old span ran to `# ... (0x47) on each --`
and handed the rest of the paragraph to `historical_note_v2n_pointer`, the
sibling this round retires. Re-applied unchanged, its `--\n` tail landed in
front of the emit's own ` see\n# https://...` continuation and orphaned a
bare `see` line with no `# ` prefix — making the vendored `board.yaml`
**invalid YAML** (`yaml.safe_load` → `ScannerError: could not find expected
':'`, line 52). `tests/commands/test_validate_command.py::
test_offline_accepts_every_board_yaml_the_templates_ship` caught it. The
entry is now narrowed to just the two `metadata/boards/*.yaml` mentions it
exists to qualify, ending mid-sentence so the tail stays passthrough.

**tan-cli#996/#1001 (the `722320a1` re-vendor) retired nineteen entries in
one change** — entries 4, 7, 10, 11 and 12 below (`## Model`/`## Tests`
pointers x6, the eeprom/
i2c-scanner README bullets x4, the `E1M-V2N101` DEEPX-scope sentence x1,
`sensor`'s four-more-`i2c-scanner` substitutions x8, and the `Hardware:`
paragraph x2 — thirty-one minus twelve is nineteen; the dict landed at
twelve, not eleven, because the tan-cli#1001 review round below re-anchored
one of the twenty originally-retired entries rather than leaving it retired,
and then added two more). Each entry's declared `EDITED` anchor stopped
matching a fresh `--emit scaffold` at `722320a1` verbatim: alp-sdk reworded
the surrounding prose in every case, most from
`examples/peripheral-io/i2c-master`'s own alp-sdk#1269 fix (the `sensor`
template's underlying example swapped its target chip, TMP112 -> BMP581) or
from real doc-link/units-test-pointer improvements alp-sdk made to
`examples/ai/cold-chain-monitor` and the `diagnostics`/`sensor` README
Troubleshooting sections on its own. Per this section's own strict-in-both-
directions rule below, an anchor that no longer matches is a hard failure,
not a quiet pass, so each entry was individually re-examined against the new
bytes rather than blanket-dropped: `pattern_paragraph` (part of entry 11)
still matched byte-for-byte and was kept, reapplied forward, and re-numbered
into entry 11's own remaining half; every other entry's anchor was gone
(the underlying prose reworded past it, or in one case -- entry 5/6's README
half -- reworded to state the SAME defect in different words, not healed at
all) and was either retired or, for that one, RE-ANCHORED on the new wording
rather than hand-reconstructed against a paraphrase. Retiring the other
nineteen is not asserting every one is fully healed -- some (`hardware_
paragraph` x2, `init_fail_comment` x2) are anchor-gone, not healed: their
specific matched string is simply gone, replaced by a new string with the
identical underlying defect, and reconstructing a correction against it is
out of scope for a pin-bump alone (see `scaffold_byte_parity.py`'s
`DELIBERATE_EDITS` block comment, which now names these four explicitly as
a separate "anchor-gone, not healed" category rather than folding them into
either/or language — tan-cli#1001 review). The rest (`bringup_instruction`
x2, `failure_modes_instruction` x2, `i2c_scanner_bullet` x2,
`eeprom_script_pointer` x2, `model_tests_pointers` x2,
`model_comment_1`/`model_comment_2` x4, `deepx_v2m102_scope`) genuinely are
healed: the customer-facing gap the retired edit closed is now closed by
alp-sdk's own 722320a1 prose, verified per entry against the upstream diff.
The full per-entry reasoning lives in `scaffold_byte_parity.py`'s
`DELIBERATE_EDITS` dict, in the block comment directly above the surviving
entries.

**Each is DECLARED to that gate, in `scaffold_byte_parity.py`'s
`DELIBERATE_EDITS`, and the declaration is strict in both directions.** An
entry is not a path-level allow-list: it carries an `un_edit` that maps these
bytes back onto what the emit is expected to say, and the byte-diff runs
against THAT — so an unrelated change in the same file still fails the gate,
and a declared edit that finds nothing to undo (this tree re-vendored, or
alp-sdk fixing its emit) ALSO fails, forcing the entry out instead of leaving
a dead excuse behind. That is the same `xfail(strict=True)` discipline
`python/tests/parity/test_scaffold_content_oracle_parity.py` used on the
port-vs-oracle axis, before tan-cli#269 deleted that axis with the oracle.
Editing this section without editing that table (or the reverse) is what the
strictness exists to catch.

1. **(RETIRED, history only) Doc-link ref, all seven `README.md` files (tan-cli#384).** The emit
   renders cross-directory links as `github.com/alplabai/alp-sdk/blob/v<SDK
   VERSION>/…`, and this tree is vendored from a PRE-RELEASE
   (`v0.15.0-rc1`) — so it emitted 40 links to `v0.15.0`, a tag alp-sdk has
   never cut. Every one 404s in a scaffolded project. Rewritten to
   `v0.15.0-rc1`, the exact ref these bytes come from; all 14 distinct link
   targets verified present at that ref (`git cat-file -e v0.15.0-rc1:<path>`
   for each, 14/14 OK).
   `python/tests/core/test_template_integrity.py` holds both halves: one test
   keeps the links and the `- Ref:` line above in step, and
   `test_the_vendored_ref_is_a_tag_alp_sdk_actually_has` asks GitHub whether
   that ref EXISTS — consistency is not existence, and the two agreed on
   `v0.15.0` while all 40 links were dead. It queries the EXACT-ref endpoint
   (`/git/ref/tags/`, singular) and carries a permanent negative control,
   because the plural `/git/refs/tags/` prefix-matches and answers 200 for
   `v0.15.0` with `refs/tags/v0.15.0-rc1` — a gate built on it calls every
   dead link healthy.
2. **`iot`'s `CMakeLists.txt`: `list(PREPEND …)`, not `APPEND` (tan-cli#379).**
   Zephyr merges `EXTRA_CONF_FILE` in list order, last assignment wins.
   Appending the generated `alp.conf` put it AFTER a caller's own
   `-DEXTRA_CONF_FILE=native_sim.conf` (measured: `native_sim.conf;<build-dir>/
   generated/alp.conf`), so the emitted `CONFIG_MBEDTLS=y` overrode the very
   overlay that exists to turn it off — the README's documented native_sim
   build and `testcase.yaml`'s `extra_args` were both no-ops. Prepending keeps
   `alp.conf` winning over `prj.conf` (the whole list merges after it) and
   lets an explicit caller overlay win. alp-sdk's own
   `examples/connectivity/mqtt-telemetry/CMakeLists.txt` still appends;
   the other two templates without any vendored native_sim conf (`minimal`,
   `edge-ai`) are left as emitted (neither ships an overlay or documents a
   `-DEXTRA_CONF_FILE=` build).
3. **(REVERTED, history only) `sensor`/`diagnostics` `CMakeLists.txt`, both
   SKUs: `list(PREPEND …)` (tan-cli#501), on the theory that it was the same
   defect class as #2.** It is not: `boards/native_sim_native_64.conf` (the
   pair these four trees gained in the same change) joins Zephyr's
   `CONF_FILE`, not `EXTRA_CONF_FILE` -- Zephyr auto-discovers a board's own
   `boards/<board>.conf` regardless of `EXTRA_CONF_FILE` order, and
   `CONF_FILE_AS_LIST` merges strictly before `EXTRA_CONF_FILE_AS_LIST`
   either way. MEASURED with a real CMake configure against Zephyr v4.4.1:
   PREPEND and APPEND produced the identical merge order and identical
   `.config` (`CONFIG_EMUL=y`, `CONFIG_I2C_EMUL=y` both ways). Reverted to
   plain `list(APPEND …)`, which is what `--emit scaffold` produces unedited
   for these four files, so they carry no deliberate edit anymore and this
   entry is not live.
4. **(RETIRED at tan-cli#996/#1001, history only) `edge-ai`'s `## Model`/`## Tests` README sections and matching
   `src/main.c` comments, both SKUs (tan-cli#821(a)).** The emit points a
   customer at `models/README.md` and `twister ... -T tests/unit/cold_chain`
   — real paths only in the alp-sdk checkout the text was captured from,
   never emitted into any scaffolded project (`_vendored_files` in
   `tan/core/scaffold.py` reads nothing outside `vendored/edge-ai/<sku>/`).
   Both referents are a bare inline code span / bare twister argument rather
   than a markdown link, so the emit's own doc-link rewriter (which only
   rewrites `[text](https://github.com/alplabai/alp-sdk/blob/<ref>/...)`
   links) never touches them, same as most cross-repo references this tree
   carries, which ARE real markdown links the rewriter already covers. Not
   the only bare ones, though: `diagnostics`'s `README.md` names a bare
   `scripts/program_eeprom.py` and `sensor`'s a bare
   `examples/peripheral-io/i2c-scanner`, the same defect class, on both
   SKUs, shipping to every `tan init` of those two templates. Tracked
   separately as tan-cli#912 and fixed there — see entry 7 below, not here
   (this entry is (a) of tan-cli#821 only). Rewritten to a
   real link (`README.md`, pinned at `v0.16.0` per the current vendor point's
   `- Ref:`) or a named alp-sdk path (`src/main.c`, a C comment — no markdown
   rewriter applies there either way), each noting the referent is not part
   of this scaffolded project. The new `README.md` link is version-pinned
   like every other cross-repo link this tree carries, so `edge-ai` now
   COUPLES to the tree's own `- Ref:` where before it carried zero
   version-pinned links at all (see `MANIFEST.md`'s v0.14.0 vendor-point
   bullet above, now corrected). MEASURED: bumping `- Ref:` alone to
   `v0.17.0` (leaving the vendored bytes at `v0.16.0`) reds
   `test_every_alp_sdk_link_pins_the_ref_the_tree_is_vendored_from[edge-ai-starter::E1M-AEN801]`
   and `[::E1M-V2N101]` in `python/tests/core/test_template_integrity.py`
   (9 failed, 2 passed, where a clean tree is 11/11) exactly like the seven
   READMEs that already carried links — so a re-vendor that updates one half
   and not the other is caught, not silent. This is the same class of
   standing exception as entry 2 above, not a new mechanism: the emit's own
   output is wrong for a customer, and the real fix — turning the two bare
   referents into real alp-sdk markdown links so the rewriter and
   `test_template_integrity.py`'s ref-consistency check cover them going
   forward — lives in alp-sdk's `examples/ai/cold-chain-monitor/README.md`
   and `src/main.c`, not here. Filed upstream as alp-sdk#1688; this entry
   retires the moment that lands and this tree is re-vendored.
5. **(RETIRED at tan-cli#1569, history only) `edge-ai`/`E1M-AEN801`'s `README.md`: the DEEPX DX-M1 retarget sentence
   (tan-cli#814, re-anchored tan-cli#1001 review after a false retirement).** The `65583f78a` re-vendor's emit says it: "a new project with a V2M `som.sku` ... not a one-line `som.sku` edit here". Entry 6 below (the `board.yaml` half) is still live.
   The original tan-cli#814 emit said "Flip `som.sku` in `board.yaml` to
   `E1M-V2M101` for the DEEPX DX-M1 path" — correct on the `E1M-V2N101`
   sibling (V2N101/V2M101 share one PCB, so every other field the flip
   leaves untouched already matches), but wrong here: `E1M-AEN801`'s
   `board.yaml` pins `preset: e1m-evk` (which `metadata/boards/e1m-evk.yaml`
   hosts only `alif-ensemble`, not V2M101's
   `renesas-rzv2n-deepx`), plus Alif-shaped `cores:`/`pins:`. MEASURED against
   `v0.16.0-rc1` and re-measured against the GA `v0.16.0` tag (identical
   result): performing exactly the documented edit and nothing else,
   `tan validate` refuses on ALP-B007 (board/family mismatch) -- and keeps
   refusing as each message is fixed forward, through unknown `cores:` ids,
   a `libraries:` entry scoped to a core the flip left undeclared, a `pins:`
   route absent from the resolved board, and a pad macro that does not match
   the resolved pad. No count is pinned here on purpose: an earlier revision
   of this entry said "three times in a row" and a re-measurement found five,
   because the cascade depends on how far the customer patches forward. The
   load-bearing fact is that it does not terminate in a working project, not
   how many messages it takes.

   **tan-cli#996/#1001's `722320a1` re-vendor retired this entry on the
   theory that alp-sdk's rewording healed it — that was wrong.** The new
   emit's sentence, "The DEEPX DX-M1 NPU is populated on `E1M-V2M101`/
   `E1M-V2M102` ... Pick either via `som.sku` in `board.yaml`", makes no
   mention of a target SKU at all, but the underlying defect is unchanged:
   `tan init --template edge-ai-starter --som E1M-AEN801`, flip `som.sku` to
   `E1M-V2M101`, `tan validate` still refuses with the identical ALP-B007
   (`board preset 'e1m-evk' hosts SoM families ['alif-ensemble'],
   but E1M-V2M101 is family 'renesas-rzv2n-deepx'`) -- re-measured at
   `722320a1` in the tan-cli#1001 review round. Worse, retiring only the
   README half left `board.yaml`'s own comment (entry 6 below, untouched by
   the re-vendor) contradicting it in the same scaffold. Re-anchored on the
   new sentence rather than retired: rewritten, same as before, to tell the
   customer to re-scaffold (`tan init --template edge-ai-starter --som
   E1M-V2M101`) instead of flipping `som.sku` in place. Fix belongs
   upstream, in alp-sdk's `examples/ai/cold-chain-monitor/README.md`;
   declared here pending that fix and a re-vendor.
6. **`edge-ai`/`E1M-AEN801`'s `board.yaml`: the comment reinforcing the same
   sentence (tan-cli#814).** "Same source targets the V2N DEEPX path when
   som.sku is flipped" is the comment-form of entry 5's defect, one file
   over. Reworded to point at the re-scaffold instead.
7. **(RETIRED at tan-cli#996/#1001, history only) `diagnostics`'s README `program_eeprom.py` bullet and `sensor`'s README
   `i2c-scanner` bullet, both SKUs (tan-cli#912).** Entry 4 above named these
   two as the same defect class as `edge-ai`'s bare pointers, tracked
   separately (same `- Ref:` coupling as entry 4 — no new coupling created;
   both trees already carried v0.16.0-pinned links): `diagnostics`'s
   Troubleshooting section names a bare `scripts/program_eeprom.py`, and
   `sensor`'s names a bare `examples/peripheral-io/i2c-scanner` in one bullet
   (the SAME README already carries two real markdown links to that identical
   referent elsewhere — this is the only bare instance in this README, not a
   novel shape; at the time this entry was written the wider `sensor`
   scaffold still shipped several more bare `i2c-scanner` referents outside
   this README — `src/main.c`'s four are now covered by entry 11 below
   (tan-cli#924); `board.yaml` and `testcase.yaml` carry one bare mention
   each, descriptive/contrastive prose rather than run-this instructions,
   and remain untracked here). Both scripts/examples are real in the alp-sdk
   checkout the text was captured from, never emitted into any scaffolded
   project (`_vendored_files` in `tan/core/scaffold.py` reaches nothing
   outside `vendored/<template>/<sku>/`). Each is a bare inline code span, so
   the emit's own doc-link rewriter never touches it, same as entry 4's
   `edge-ai` pair. Byte-identical between the two SKUs for `sensor` (only the
   `west build`/`west flash` block elsewhere in the README differs by SKU);
   for `diagnostics` the two SKUs also differ in the "Real hardware" heading
   and the `[selftest] SoM identity` line elsewhere in the README, in
   addition to the build/flash block — none of that touches the matched
   region here, so each template's two SKU entries still share one
   `un_edit`. Rewritten to a real link, pinned at `v0.16.0` per the current
   vendor point's `- Ref:`, each noting the referent is not part of this
   scaffolded project; verified the replacement text holds with no alp-sdk
   checkout present at all (`alplabai/alp-sdk` is public, `isPrivate: false`,
   and both blob/tree URLs return HTTP 200 at this ref — checked directly,
   not assumed, after a prior PR in this same series asserted the opposite of
   a link and was corrected in review). Fix belongs upstream, in alp-sdk's
   `examples/bringup/board-selftest/README.md` and
   `examples/peripheral-io/i2c-master/README.md`; filed as alp-sdk#1705, and
   this entry retires the moment that lands and this tree is re-vendored.
   (Status as of tan-cli#924: alp-sdk#1705's `i2c-master/README.md` half
   landed upstream 2026-08-28 via alp-sdk#1792 — this entry stays live only
   because the vendored tree is still pinned at `v0.16.0`, pre-fix; the next
   re-vendor retires it. A comment on #1705 also extended it to
   `i2c-master`'s `src/main.c`/`board.yaml`/`testcase.yaml`, but #1792's
   `Closes #1705` auto-closed the issue without covering that extension —
   re-filed as alp-sdk#1795, see entry 11 below for the `src/main.c` half.)
8. **`diagnostics`/`E1M-V2N101`'s `src/main.c` and `README.md`: Alif SoC
   identity + an AEN801-shaped SoM SKU/serial on a Renesas RZ/V2N scaffold
   (tan-cli#932).** The emit's per-SKU substitution never reaches
   `src/main.c` at all — it is byte-identical to `E1M-AEN801`'s, still
   naming that Alif module in its own "what success looks like" comment —
   and reaches `README.md` only on the SoM SKU line, leaving the serial
   beside it and both `SoC identity:` lines at their AEN801/Alif values. A
   customer running the selftest on real V2N101 hardware sees output that
   contradicts what the scaffold told them to expect, and the natural
   reading of that mismatch is "my board failed", not "the README is
   wrong". Six entries, not one: the SoM SKU fix in `src/main.c` (its own
   entry per occurrence — the header comment and the sample-output line are
   independent locations), a placeholder-serial fix shared by both files
   (one entry per file, since `edit_id` keys on `path`), and a SoC-identity
   fix shared by both files (`README.md`'s carries two occurrences of the
   same wrong token, undone by one `.replace()` call same as entry 1's
   `un_edit_doc_link_ref`). The SoC identity string is not hand-written to
   match the Alif shape: it is `renesas:rzv2n:n44`,
   `metadata/socs/renesas/rzv2n/n44.json`'s own `ref` field (what
   `scripts/gen_soc_caps.py` bakes into `ALP_SOC_REF_STR`) and the same
   value `metadata/e1m_modules/E1M-V2N101.yaml`'s `silicon:` key names for
   this SKU — `n44`, not the `n48gbg` this same README's own (correct,
   untouched) `west build -b alp_e1m_v2n101_m33_sm/r9a09g056n48gbg/cm33`
   line names two lines below it, because that is only the
   `zephyr_soc_variant` Zephyr's own Kconfig/DT layer references in place of
   the SoC json's `ref` (the SoC json documents the n44/n48 delta as
   GPU/ISP/crypto fusing only, devicetree-identical for the peripherals this
   SDK targets) — not a contradiction, two different identifiers for the
   same silicon. The serial is not a plausible-looking invented value in
   AEN801's shape either (e.g. `V2N0000123`, which would just repeat the
   same mistake with a different prefix): alp-sdk's own
   `scripts/program_eeprom.py --serial` help text uses a completely
   different shape (`2026W19-0001`), proving `AEN0000123` was never a
   schema-driven format, just this one example's flavour text — so the fix
   reuses `<factory-serial>`, the README's own angle-bracket placeholder
   convention already sitting two lines above it (`west flash --host
   <board-ip>`), obviously a placeholder rather than a serial a customer
   might mistake for real. Fix belongs upstream, in alp-sdk's
   `examples/bringup/board-selftest/src/main.c` and `README.md`, whose
   per-SKU substitution machinery is what needs to reach these tokens;
   declared here pending that fix and a re-vendor.
9. **`multicore-mailbox`/`E1M-AEN801`'s `README.md`: a leading caveat that
   the scaffold's own IPC carve-out resolves `blocked` (tan-cli#864 Q5).**
   Measured: `alp_shmem0`'s `memory_map.base` comes back `TBD` for region
   `mram_main` on this SKU, so the mailbox roundtrip the scaffold teaches
   compiles and does nothing — a customer's first run is silent, and the
   emit's own text says nothing about it. Rewritten with a leading "## Before
   you run this: the channel is not allocated yet" section explaining the
   `blocked` status up front rather than letting the customer discover it by
   running a no-op. `un_edit_mailbox_blocked_caveat` strips that whole
   section (plus the blank line it opens with, appended after the emit's own
   trailing newline) to recover the emit's own bytes. This is the one entry
   in the table with no matching alp-sdk issue filed pending a re-vendor —
   the carve-out `blocked`/`TBD` state is a hardware fact about this SKU's
   memory map, not something alp-sdk's own emit is wrong to omit generically;
   the caveat stays a standing tan-side edit rather than an upstream fix to
   wait on.
10. **(RETIRED at tan-cli#996/#1001, history only) `edge-ai`/`E1M-V2N101`'s `README.md`: the same DEEPX retarget
    sentence as entries 5/6, but its OWN, narrower defect (tan-cli#946,
    review round on #932/#942).** `E1M-V2N101`/`E1M-V2N102`/`E1M-V2M101`/
    `E1M-V2M102` all render this one tree, and unlike the `E1M-AEN801`
    tree's problem (a target family the `e1m-x-evk` preset does not host
    at all), "Flip `som.sku` in `board.yaml` to `E1M-V2M101` for the DEEPX
    DX-M1 path" IS legal here: `E1M-V2N101` is family `renesas-rzv2n` and
    `E1M-V2M101` is family `renesas-rzv2n-deepx` -- two DIFFERENT
    families, not one -- but `e1m-x-evk`'s `hosts_som_families` lists both,
    so the flip is a legal cross-family swap on THIS preset, correct in
    shape for a V2N101/V2N102 customer ("intra-family" is not the right
    word for it -- neither alp-sdk board.yaml nor this repo uses that
    vocabulary; the preset simply hosts more than one family). It is still
    wrong for a V2M102 one: `metadata/socs/deepx/dx/m1.json`'s
    `alp_module_skus` lists BOTH `E1M-V2M101` and `E1M-V2M102` (confirmed:
    `E1M-V2M102.yaml`'s own `on_module.npu: deepx_dxm1`), so a V2M102
    customer reading this line is told to abandon their own DEEPX-equipped
    module for a sibling SKU no more DEEPX-equipped than the one they
    already have. Discovered widening
    `test_no_planned_file_names_a_different_skus_exact_token`'s foreign-SKU
    list off the full SDK catalogue instead of the two vendored trees'
    representative SKUs alone (tan-cli#946): the widened guard flagged this
    sentence for every non-source SKU sharing the tree, and unlike the
    other (deliberate) `edge-ai-starter` cross-references, declared in
    `test_template_integrity.py`'s `_ALLOWED_CROSS_SKU_MENTIONS`, this one
    was a real substitution gap one SKU over -- not allowlisted. Rewritten
    SKU-neutral ("`E1M-V2M101` and `E1M-V2M102` both carry the DEEPX DX-M1
    NPU; pick either via `som.sku` in `board.yaml` for the DEEPX DX-M1
    path"), true regardless of which of the four SKUs the customer actually
    scaffolded -- and naming only the two DEEPX-equipped siblings, not all
    four, keeps the number of (now legitimate) cross-SKU mentions this one
    sentence adds to the allowlist as small as the fact it states allows.
    Fix belongs upstream, in alp-sdk's
    `examples/ai/cold-chain-monitor/README.md`; filed as alp-sdk#1749, and
    this entry retires the moment that lands and this tree is re-vendored.
11. **`sensor`'s `src/main.c`: four more bare `i2c-scanner`/
    `examples/peripheral-io/i2c-scanner` mentions entry 7 above deliberately
    left uncovered (tan-cli#924, the review-flagged follow-up to
    tan-cli#912/#918).** Entry 7's scope was the `README.md` bullet only;
    a `tan init --template sensor-starter --som E1M-AEN801` scaffold's
    `src/main.c` also named the same referent bare four more times, at what
    were then lines 10, 18, 103 and 114 of the emitted file: the header
    comment's "Contrasts with `examples/peripheral-io/i2c-scanner`..."
    paragraph (line 10, descriptive), "On a brand-new bring-up you may want
    to run `examples/peripheral-io/i2c-scanner` first..." (line 18, a
    run-this instruction), the `tmp112_init` doc-comment's "`i2c-scanner`
    can confirm which devices ACK" (line 103, descriptive), and "Use
    `i2c-scanner` to enumerate what IS on this bus before chasing a
    TMP112..." (line 114, a run-this instruction). Same defect class as
    entry 7: real only in the alp-sdk checkout the text was captured from,
    never emitted into any scaffolded project, and a C comment rather than
    a markdown link so the emit's own doc-link rewriter never touches it.
    Byte-identical between the two SKUs (`sensor`'s `src/main.c` carried no
    SKU substitution at all), so each of the four substitutions shared one
    `un_edit` across both SKUs -- eight entries total, originally.
    **tan-cli#996/#1001 (the `722320a1` re-vendor) retired three of the
    four substitutions** -- the line-18 bring-up instruction, the line-103
    `tmp112_init`-doc-comment mention, and the line-114 "Use i2c-scanner to
    enumerate" instruction. `examples/peripheral-io/i2c-master`'s own
    alp-sdk#1269 fix swapped the example's target chip (TMP112 -> BMP581)
    and reworded all three surrounding comments past this entry's declared
    anchors in the process; see `scaffold_byte_parity.py`'s
    `DELIBERATE_EDITS` block comment for the retirement rationale, and this
    file's "Deliberate edits" intro paragraph above for why they were not
    hand-reconstructed against the new wording. **The line-10 "Contrasts
    with" paragraph survives, unchanged and still live** (`pattern_paragraph`,
    the two entries in the table below) -- alp-sdk#1269's rewrite left this
    specific paragraph (generic, names no chip) byte-identical, so the
    original tan-cli#924 fix still applies verbatim. Fix for the surviving
    entry belongs upstream, in alp-sdk's
    `examples/peripheral-io/i2c-master/src/main.c`; it retires the moment
    that lands and this tree is re-vendored.
    `board.yaml`/`testcase.yaml` carry one more bare mention each (line 6
    and line 10 respectively) but are descriptive/contrastive prose, not
    run-this instructions, and stay untracked here -- tan-cli#924's own
    scope note.

    **Re-examined at tan-cli#1009's round-three review**, since entries
    15-17 went on to sweep twenty-four-plus purely descriptive bare
    mentions (no run-this instructions among them) across `sensor`,
    `minimal`, `diagnostics`, `iot`, `edge-ai` and `multicore-mailbox` --
    "descriptive, not run-this" no longer distinguishes THIS exception from
    everything since fixed under the identical ground. The exception still
    holds, but now on precedent rather than principle: tan-cli#924 itself
    scoped its OWN fix to the `i2c-scanner` referents it was filed against
    and explicitly left `board.yaml`/`testcase.yaml` for later (a
    deliberate, reviewed scope decision, not an oversight), and nothing
    since has re-opened that specific scope decision to widen it. Left
    exactly as tan-cli#924 left it; a future sweep that reaches `sensor`'s
    `board.yaml`/`testcase.yaml` again should fold these in rather than
    treat the "descriptive" wording above as still doing any distinguishing
    work on its own.
12. **(RETIRED at tan-cli#996/#1001, history only) `sensor`'s `src/main.c`: the header comment's `Hardware:` paragraph
    bare `metadata/chips/tmp112.yaml` mention, three lines above entry 11's
    `pattern_paragraph` substitution in the same comment block (PR #975
    review round).** A different specific referent than entry 11's (which
    tracks only the `i2c-scanner` mentions #924 itself named), but the
    identical defect class: real only in the alp-sdk checkout the text was
    captured from, never emitted into any scaffolded project, and a C
    comment so the emit's own doc-link rewriter never touches it. Rewritten
    to name the real alp-sdk path in prose, noting the referent is not part
    of this scaffolded project, matching entry 7's/entry 11's phrasing.
    Byte-identical between the two SKUs (same as entry 11) -- one `un_edit`
    shared across both, two entries total. `src/main.c:51,53`'s
    `metadata/chips/tmp112.yaml`/`include/alp/chips/tmp112.h` referents in
    the separate `TMP112_ADDR_7BIT` doc-comment below (outside this rewritten
    block), plus `board.yaml:12,34,36`, `prj.conf:4`, and the `minimal`
    template's `README.md:19` are the same defect class again but were left
    for a follow-up (tan-cli#977) rather than folded in here -- this entry
    covers only the in-paragraph sibling entry 11 itself sat three lines
    above. Fix belongs upstream, in alp-sdk's
    `examples/peripheral-io/i2c-master/src/main.c`, alongside entry 11's; it
    retires the same way, the moment alp-sdk#1795 lands and this tree is
    re-vendored.
13. **`iot`/`E1M-AEN801`'s `README.md`: the `native_sim.conf` link
    (tan-cli#1001 review).** alp-sdk's own `examples/connectivity/
    mqtt-telemetry/README.md` links `native_sim.conf` via a self-referential
    `../mqtt-telemetry/native_sim.conf` detour (its own README pointing back
    at its own directory), which IS `../`-prefixed, so the doc-link rewriter
    (the same one entry 4's `- Ref:`-pinned links go through) treats it as
    cross-directory and renders a `github.com/.../blob/<ref>/...` link --
    wrong here, since `tan init --template iot-starter` vendors and writes
    `native_sim.conf` as a sibling of this very `README.md` (tan-cli#379,
    `NON_ENVELOPE_EXTRAS`; confirmed present in a live scaffolded tree).
    Rewritten to the plain sibling link, `[native_sim.conf](native_sim.conf)`.
    Fix belongs upstream, in alp-sdk's
    `examples/connectivity/mqtt-telemetry/README.md`; declared here pending
    that fix and a re-vendor.
14. **`iot`/`E1M-AEN801`'s `README.md`: the "copy it in first" build comment
    (tan-cli#1001 review).** The re-vendor imported a comment reading
    "native_sim.conf ships only in the alp-sdk tree, not in this scaffold --
    copy it in first" ahead of the `west build -b native_sim/native/64`
    command block. True in an alp-sdk checkout, where this text was
    captured from; false in a tan scaffold, where entry 13's own file
    already vendors and writes `native_sim.conf` next to this README --
    confirmed by running `tan init --template iot-starter` and finding the
    file written. A customer following this instruction would go looking
    for an alp-sdk checkout to copy from, for a file already sitting in
    their own project. Own entry, separate from entry 13, per this file's
    own two-independent-substitutions-get-two-entries discipline (see entry
    11's `model_comment_1`/`_2` split under `scaffold_byte_parity.py`).
    Removed outright -- no replacement text needed once the file is known
    to already be present. Fix belongs upstream, in alp-sdk's
    `examples/connectivity/mqtt-telemetry/README.md`; declared here pending
    that fix and a re-vendor.
15. **The remaining bare cross-repo referents entry 12 scoped out (tan-cli#977,
    the follow-up filed off PR #975's own review round), re-derived against
    THIS SAME tan-cli#996/#1001 re-vendor rather than the tree #977 was
    originally filed against.** alp-sdk#1269 (part of #1001's re-vendor)
    swapped `sensor`'s chip from TMP112 to BMP581 -- TMP112 lives on
    `BRD_I2C`, a bus this example never opens, and on the E1M-AEN family
    `BRD_I2C` is additionally the slave-only Alif LPI2C0 (ADR 0017), so the
    SoC cannot master it at all -- and #1001 retired entry 12 (and entry
    11's `bringup_instruction`/`init_fail_comment`/`failure_modes_
    instruction` trio, folded into entry 11's own history above) as
    "anchor-gone" rather than leaving them live, since the specific TMP112
    bytes those entries matched no longer exist. That retirement was
    correct for the exact bytes retired -- but the underlying BARE-REFERENT
    DEFECT recurred almost one-for-one in the rewritten BMP581 paragraphs,
    which is exactly the trap this manifest's own doctrine two sections up
    warns against ("retire only when upstream healed the underlying
    problem, not when the anchor stopped matching"): an anchor going stale
    is not evidence the customer-facing defect it was tracking is gone.
    Swept the whole of `sensor`'s `src/main.c` and `board.yaml` rather than
    only re-deriving the two lines #977 originally named (`src/main.c:51,53`
    in the pre-re-vendor tree), and found the defect at eleven distinct
    sites, not the seven #977 was filed against:
    - `sensor`'s `src/main.c`, the `Hardware:` paragraph -- a bare
      `metadata/boards/e1m-evk.yaml`/`e1m-x-evk.yaml` mention. New: this
      paragraph carried no bare referent in the pre-re-vendor tree (its
      `i2c-scanner` mention was already qualified); the re-vendor's
      rewrite introduced this one.
    - `sensor`'s `src/main.c`, the `#1269` historical note -- a bare
      `examples/v2n/v2n-temp-sensor` mention. New text this re-vendor
      added outright; no predecessor entry ever covered it.
    - `sensor`'s `src/main.c`, the `BMP581_ADDR_7BIT` doc-comment -- bare
      `metadata/boards/e1m-evk.yaml`/`e1m-x-evk.yaml` and
      `include/alp/chips/bmp581.h` mentions (two substitutions). The direct
      BMP581-era descendant of #977's original `src/main.c:51,53` sites
      (then `TMP112_ADDR_7BIT`, then naming `metadata/chips/tmp112.yaml`/
      `include/alp/chips/tmp112.h`).
    - `sensor`'s `src/main.c`, the `bmp581_init` failure doc-comment -- a
      bare `examples/peripheral-io/i2c-scanner` mention. The BMP581-era
      recurrence of entry 11's retired `init_fail_comment` anchor
      ("`i2c-scanner` can confirm which devices ACK", now "`examples/
      peripheral-io/i2c-scanner` can confirm which devices ACK").
    - `sensor`'s `board.yaml:12` -- the "Customer workflow" paragraph's bare
      `scripts/alp_project.py` mention, unchanged by the re-vendor. Unlike
      entries 4/7/11/12's purely descriptive pointers, this one names real
      build machinery a scaffolded project's own `CMakeLists.txt` genuinely
      invokes, resolved via `ALP_SDK_ROOT` -- but the physical file still
      lives only in the alp-sdk checkout `ALP_SDK_ROOT` points at, never in
      this scaffolded tree, so worded "resolved via `ALP_SDK_ROOT`, not
      part of this scaffolded project" rather than the plain "not part of
      this scaffolded project" the purely-descriptive entries use.
    - `sensor`'s `board.yaml:34,36` -- the chip-classification paragraph's
      bare `metadata/chips/bmp581.yaml` (the chip-renamed descendant of
      #977's original `tmp112.yaml` site) and `scripts/check_example_
      portability.py` (unchanged) mentions, purely descriptive, same defect
      class as entry 11/12. Two substitutions.
    - `sensor`'s `board.yaml`, the `#1269` historical NOTE -- bare
      `metadata/boards/e1m-evk.yaml`/`e1m-x-evk.yaml` `i2c_devices:` and
      `examples/v2n/v2n-temp-sensor` mentions (two substitutions), the
      board.yaml-side siblings of `src/main.c`'s equivalents above. New
      text this re-vendor added, same as its `src/main.c` counterpart.
    - `sensor`'s `prj.conf:4` -- the same bare `scripts/alp_project.py`
      mention as `board.yaml`'s Customer-workflow paragraph, unchanged, a
      different file, same "resolved via `ALP_SDK_ROOT`" wording.
    - `minimal`'s `README.md:19` -- "before moving on to `gpio-button-led`
      or `i2c-scanner`", unaffected by the re-vendor (`minimal` was not one
      of the seven `README.md` files it re-vendored). Entry 7's shape (a
      markdown file, so turned into real links -- both real alp-sdk
      directories, pinned at `v0.16.0` per the current vendor point's
      `- Ref:`) rather than this entry's own prose naming, since no
      existing `DELIBERATE_EDITS` entry touched the `minimal` template at
      all before this one.

    Byte-identical between the two SKUs at every substitution above
    (`sensor`'s `src/main.c`, `board.yaml` at these lines, and `prj.conf`
    carry no SKU substitution; `minimal`'s `README.md` differs only in the
    `west build`/`west flash` block further down, untouched here) -- each
    `un_edit` is shared across both SKUs. Eleven distinct substitutions x 2
    SKUs = twenty-two entries for `sensor`, plus one substitution x 2 SKUs =
    two entries for `minimal` -- twenty-four entries total. Fix belongs
    upstream: the `sensor`-side sites are alp-sdk's `examples/peripheral-io/
    i2c-master/{src/main.c,board.yaml,prj.conf}` -- distinct tokens from
    entry 11/12's `i2c-scanner`/`tmp112.yaml`/`tmp112.h` mentions (this
    entry's own `metadata/boards/*.yaml`, `examples/v2n/v2n-temp-sensor`,
    `metadata/chips/bmp581.yaml`, `include/alp/chips/bmp581.h`,
    `scripts/alp_project.py`, `scripts/check_example_portability.py`), so
    NOT covered by alp-sdk#1795, though several sites share entry 11/12's
    files; the `minimal` site is alp-sdk's `examples/peripheral-io/
    hello-world/README.md`, a template no prior entry has touched. Filed
    upstream as **alp-sdk#1855** (PR #1009 review finding 4 -- unlike
    entries 4/5/6/7/10/11/12 this entry carried no issue number at all
    before then); all twenty-four retire the moment alp-sdk#1855 lands and
    this tree is re-vendored.

16. **The sibling sites entry 15's own sweep stopped one template short of
    (tan-cli#1009, PR #1009's review round): `minimal`/`diagnostics`
    board.yaml/prj.conf, `iot` board.yaml/prj.conf/src/main.c, `edge-ai`
    src/main.c, and `multicore-mailbox` board.yaml/native_sim overlay/
    prj.conf/src/main.c.** PR #1009 (the direct follow-up to #977, closing
    it) swept only `sensor` and `minimal`'s `README.md` -- the same
    byte-identical `scripts/alp_project.py` "Customer workflow" paragraph
    entry 15 fixed in `sensor`'s `board.yaml` survived, unqualified, in
    `minimal`'s own `board.yaml` (a template that PR had already edited,
    two files over) and in `diagnostics` (named in tan-cli#977's own
    title). The review round that found this (PR #1009's own review, not a
    new issue) also swept every other vendored template for the same
    defect class rather than stopping at the two sites it happened to name
    first, per this manifest's own repeated lesson that a sweep bounded to
    only the sites an issue named leaves siblings unswept indefinitely
    (entries 11, 12, 15 above all restate variants of this same lesson).
    Twenty-one entries:
    - `minimal`/`diagnostics` `board.yaml` (four entries, one shared
      `un_edit` -- byte-identical substitution, the same "Customer
      workflow" `scripts/alp_project.py` mention entry 15 fixed in
      `sensor`'s `board.yaml`).
    - `minimal`'s `prj.conf` (two entries, one per SKU, byte-identical) --
      the same bare `scripts/alp_project.py` mention, a different file, plus
      a trailing "Add app-specific tuning knobs" sentence `diagnostics`'s
      shorter `prj.conf` does not carry.
    - `diagnostics`'s `prj.conf` (two entries, one per SKU, byte-identical)
      -- same mention, four lines total, no trailing sentence.
    - `iot`'s `board.yaml` (one entry, one SKU only -- `iot` ships
      `E1M-AEN801` only) -- a bare `docs/cc3501e-bridge.md` mention.
    - `iot`'s `prj.conf` (two entries, two independent paragraphs) -- a bare
      `scripts/alp_project.py` mention in the opening comment (one of
      finding 1's two named "different wording" instances), and a bare
      `examples/connectivity/iot-fleet-ota/prj.conf` mention in the mbedtls
      migration note.
    - `iot`'s `src/main.c` (two entries, two independent doc-comments) -- a
      bare `docs/cc3501e-bridge.md` mention (the src/main.c-side sibling of
      `board.yaml`'s), and a bare `examples/peripheral-io/i2c-master`
      mention in the "sensor reading" paragraph. **Widened in the PR #1009
      round-three review** to also correct that same paragraph's stale
      "TMP112 over `<alp/chips/tmp112.h>`" -- alp-sdk#1269 swapped
      `sensor`'s underlying chip to BMP581 and this template's own
      `README.md:52` already said BMP581, but this `src/main.c` copy was
      never updated; kept as one entry since both fixes sit in the same
      matched paragraph.
    - `edge-ai`'s `src/main.c` (four entries, two independent doc-comments x
      two SKUs, byte-identical between SKUs) -- a bare `examples/ai/
      cold-chain-monitor/models/README.md` mention, twice (the "Honest
      scope" paragraph and the model-stub comment).
    - `multicore-mailbox`'s `board.yaml` (one entry, one SKU only --
      `multicore-mailbox` ships `E1M-AEN801` only) -- a bare
      `metadata/e1m_modules/E1M-AEN801.yaml` mention.
    - `multicore-mailbox`'s `boards/native_sim_native_64.overlay` (one
      entry, a `NON_ENVELOPE_EXTRAS` file diffed against the catalog
      example's own copy, same declaration mechanism) -- a bare
      `scripts/alp_orchestrate.py` mention.
    - `multicore-mailbox`'s `prj.conf` (one entry) -- a bare
      `scripts/alp_project.py` mention (finding 1's second named "different
      wording" instance).
    - `multicore-mailbox`'s `src/main.c` (one entry) -- a different SHAPE
      than the rest of this entry: the "Peer firmware" doc-comment labelled
      this template's OWN local `./peer/main.c` (a real file
      `multicore-mailbox` scaffolds) with alp-sdk's upstream example path
      instead of the real local one. Corrected to name the actual local
      path, with the upstream path kept parenthetically for anyone
      comparing against alp-sdk's own copy of this example.

    Also fixed in the same review round, not a new `DELIBERATE_EDITS`
    concern: the twelve `E1M-V2N101` entries entry 15 added under the
    generic reason `"same as ... above"` were re-worded to each name their
    own substitution and entry, since a shared generic reason string across
    multiple entries on the same `(template, sku, path)` defeats
    `self_check`'s own reason-string-filtered non-vacuity proof (the exact
    class of vacuity `self_check`'s own comment already warned against, but
    entry 15 shipped without exercising it against these entries -- verified
    by mutation this round: reverting `addr_header_pointer` alone for
    `sensor`/`E1M-V2N101` now produces exactly one filtered failure naming
    that entry, not a sibling's).

    Fix belongs upstream, alongside entry 15's alp-sdk#1855, which this
    entry's own review round EXTENDED to cover it (verified: #1855's own
    Scope note previously named `sensor`/`minimal` only, exactly the
    alp-sdk#1795 orphaning shape it warns against -- fixed in the same
    review round that found this gap, not left standing) -- `diagnostics`,
    `iot`, `edge-ai` and `multicore-mailbox` are the same defect class, in
    alp-sdk's `examples/bringup/board-selftest`, `examples/connectivity/
    mqtt-telemetry`, `examples/ai/cold-chain-monitor`, and
    `examples/multicore/mproc-mailbox` catalog entries respectively -- not
    filed as a separate issue, since #1855 now explicitly covers all four;
    all twenty-one retire the moment #1855 lands and this tree is
    re-vendored.

17. **The eleventh sibling site entry 16's own sweep missed, plus a broken
    run-this command (tan-cli#1009, PR #1009's round-three review).** The
    round-two sweep audited every vendored template but still missed one
    site in the same file it had already partly fixed, and mislabeled one
    more the same way `src/main.c`'s `peer_main_pointer` entry already
    corrected, one file over:
    - `multicore-mailbox`'s `board.yaml` -- a bare `src/backends/mproc/
      zephyr_drv.c` mention, three lines above the `e1m_modules_pointer`
      entry (entry 16) in the same IPC-carve-out comment block. Worse than
      the other entries in this file: this scaffold has its own `src/` (the
      `m55_hp` app's), so the unqualified mention reads as a customer path.
    - `multicore-mailbox`'s `README.md` -- the "peer-side firmware" link
      labels the scaffold's own local `./peer/main.c` (the href, already
      correct) with alp-sdk's upstream example path as the link TEXT.
      Byte-for-byte the same mislabel shape as `src/main.c`'s
      `peer_main_pointer` entry (entry 16), left in place by the round-two
      sweep because it sits in a different file.
    - `multicore-mailbox`'s `README.md`, the HE-side standalone `west
      build` command four lines below the link above -- names
      `examples/multicore/mproc-mailbox/peer`, which does not exist in a
      `tan init` project at all (`m55_he: app: ./peer` is this scaffold's
      own path). Not a mislabel: a **run-this instruction that fails** when
      a customer runs it, the strongest form under tan-cli#924's own
      rationale (descriptive prose vs. run-this instructions is why that
      entry's exception still stands -- see the note after entry 11 above).

    Three entries. Fix belongs upstream, alongside entries 15/16's
    alp-sdk#1855 (extended again in this same review round to cover the
    `zephyr_drv.c` mention and the `west build` command fix); all three
    retire the moment #1855 lands and this tree is re-vendored.


## Template x SKU matrix vendored

| tan `WizardTemplateId` | SDK catalog id | Vendored SKUs | Example dir | Files |
|---|---|---|---|---|
| `zephyr-app` | `minimal` | `E1M-AEN801`, `E1M-V2N101` | `examples/peripheral-io/hello-world` | 6 |
| `sensor-starter` | `sensor` | `E1M-AEN801`, `E1M-V2N101` | `examples/peripheral-io/i2c-master` | 8 |
| `edge-ai-starter` | `edge-ai` | `E1M-AEN801`, `E1M-V2N101` | `examples/ai/cold-chain-monitor` | 8 |
| `board-diagnostics` | `diagnostics` | `E1M-AEN801`, `E1M-V2N101` | `examples/bringup/board-selftest` | 8 |
| `iot-starter` | `iot` | `E1M-AEN801` only (`status: preview`) | `examples/connectivity/mqtt-telemetry` | 7 |
| `multicore-mailbox` | `multicore-mailbox` | `E1M-AEN801` only (`status: stable`) | `examples/multicore/mproc-mailbox` | 11 |

Layout: `vendored/<sdk-template-id>/<sku>/<path>`, e.g.
`vendored/minimal/E1M-AEN801/CMakeLists.txt`. Four templates ship past the
common six: `edge-ai` adds `src/cold_chain.c` + `src/cold_chain.h` (the
cold-chain-metrics core the app links against); `sensor` and `diagnostics`
each add `boards/native_sim_native_64.{conf,overlay}` (tan-cli#501 — a
board-dir pair Zephyr auto-discovers with no CMakeLists wiring at all); and
`multicore-mailbox` adds a whole second build slice — `peer/CMakeLists.txt`,
`peer/prj.conf`, `peer/main.c` — plus `peer/testcase.yaml` and
`boards/native_sim_native_64.overlay`; the overlay is load-bearing rather than
decorative, since both `src/main.c` and `peer/main.c` carry
`#define SHMEM_REGION_NAME "alp_shmem0"` and only that overlay declares the
`alp-shmem0` alias the README's own `west build -b native_sim/native/64 .`
depends on. `peer/testcase.yaml` is the first NESTED
`NON_ENVELOPE_EXTRAS` entry (tan-cli#864); it is a literal path rather than a
suffix match, and `scaffold_byte_parity.py` says why. And
`iot` adds `native_sim.conf` at the project root (tan-cli#379 — NOT
auto-discovered the same way: its own README build line passes it explicitly
via `-DEXTRA_CONF_FILE=native_sim.conf`; see the non-envelope-extras section
at the end).

`python/tan/core/scaffold.py::_vendored_files` reads these through the packaged
`tan.templates.VENDORED_ROOT`. Setuptools includes the tree in a wheel/source
install and the PyInstaller build includes it in the frozen distribution. The
reader:

- picks the SKU-family bucket (`E1M-V2N*`/`E1M-V2M*` -> the `E1M-V2N101`
  tree, everything else -> the `E1M-AEN801` tree, mirroring
  `app_core_for_sku`'s own family split) — except `iot`, which has only ONE
  tree (`E1M-AEN801`) and no family split at all (see "iot-starter is
  AEN-only" below);
- retargets `board.yaml`'s `som.sku:` line onto the caller's exact `--som`
  value when it isn't the tree's own vendored SKU (reusing the existing
  `retarget_board_yaml_som`, the same mechanism `init --from-example` already
  uses) — a byte-exact no-op for a tree's own vendored SKU, including a
  column-aligned trailing comment on the `sku:` line (`iot`'s board.yaml has
  one; `retarget_board_yaml_som` replaces only the value token, not the rest
  of the line);
- splices `--cores` companions (+ a default RPMsg channel to the first active
  one) into the vendored `cores:` block via `splice_companion_cores`, mirroring
  the retired Rust `gen_board_yaml` companion-core loop.

## Template-id mapping: resolved vs. deferred (maintainer decision)

`zephyr-app -> minimal`, `sensor-starter -> sensor`, `edge-ai-starter ->
edge-ai`, `board-diagnostics -> diagnostics`, and `iot-starter -> iot` are
mapped/vendored — five mappings confirmed clean, each template's existing
generator (`gen_zephyr_project_files`) already targeted (or was retired in
favor of) a real, west-buildable Zephyr layout structurally matching the
SDK's canonical scaffold (`find_package(Zephyr)` + `board.yaml` -> generated
Kconfig): `examples/peripheral-io/hello-world` for `minimal`,
`examples/peripheral-io/i2c-master` for `sensor`,
`examples/ai/cold-chain-monitor` for `edge-ai`,
`examples/bringup/board-selftest` for `diagnostics`, and
`examples/connectivity/mqtt-telemetry` for `iot`. `zephyr-app` is also the
one directly responsible for #864's motivating regression: the retired
CMakeLists.txt ran `--emit zephyr-conf` **without** `--core <id>`, which on a
heterogeneous (`--cores`) project lets one core's Kconfig leak into another
core's build. Every vendored template's CMakeLists.txt threads `--core <id>`
explicitly, closing it. `sensor-starter`'s and `board-diagnostics`'s
hand-written generators emitted a generic polling/checklist stub,
`edge-ai-starter`'s a generic arena-sizing stub, and `iot-starter`'s a
Wi-Fi/MQTT/TLS-toggle stub with no real transport; the vendored trees instead
emit the SDK's real TMP112 `<alp/chips/tmp112.h>` i2c-master example, BME280
cold-chain-monitor app, board self-test (SoM/SoC identity + RUN
operating-point + I2C management-bus scan), and CC3501E Wi-Fi6+BLE bridge
MQTT/TLS telemetry app, respectively.

`edge-ai-starter` was flagged (not vendored) through v0.11.1: the SDK's
`edge-ai` scaffold's `cores:` topology did **not** change with `--sku` back
then (see "Per-SKU substitution" below) — its `E1M-V2N101` render kept
`cores:` keyed on `m55_hp`/`a32_cluster`, the Alif-only pair, not the real
Renesas `m33_sm`/`a55_cluster`. alp-sdk#877 (the same fix that resolved
`zephyr-app`'s per-SKU core bug) fixed this for `edge-ai` too, so it is now
vendored at v0.13.0: `E1M-V2N101`'s tree correctly keys the app core on
`m33_sm` (companion `a55_cluster`, `os: "off"`). It is also the FIRST
HETEROGENEOUS (multi-core) vendored template — its `board.yaml` lists the
companion core BEFORE the app core, which is why
`python/tan/core/scaffold.py::vendored_app_core_key` reads the core that OWNS
an `app:` key rather than trusting
positional "first child under `cores:`" (correct for `minimal`/`sensor` only
because they are single-core).

`board-diagnostics` and `iot-starter` were flagged (not vendored) through
v0.13.0 because no SDK catalog template covered diagnostics/bring-up or
Wi-Fi/MQTT/TLS connectivity at all (`gateway` is Modbus, not IoT
connectivity). alp-sdk#903 added both catalog entries; they are vendored at
`0ed078a6d04f4072ab00d8ce92cb2ac82f7adcbc` (see "Source" above), retiring
`tan`'s hand-written generators for both templates — including
`iot-starter`'s `config/iot.env.example` file, which the vendored `iot`
scaffold doesn't emit (SSID/broker config lives in `src/main.c`, per the
scaffold's own "Customer workflow" comment).

### `iot-starter` is AEN-only

`iot`'s SDK catalog entry covers exactly ONE SoM SKU, `E1M-AEN801`
(`status: preview`; `supported.som_skus: ["E1M-AEN801"]`) — the Wi-Fi
transport is the CC3501E Wi-Fi6+BLE bridge, silicon-validated only on that
SKU; `E1M-V2N101`'s Murata Wi-Fi (`murata_lbee5hy2fy`) is `hil_silicon:
untested` with an unmerged Linux data path. Unlike every other mapped
template, there is no `_V2N` tree and no `_family_bucket` call for `iot`
(`python/tan/core/scaffold.py` uses `IOT_STARTER_SUPPORTED_SKU` directly).
`tan init`'s upfront guard (`python/tan/commands/init_cmd.py`) rejects any
`--som` other than `E1M-AEN801` for this template with `init.invalid-som`, naming the
supported SKU, before a single file is planned — never a silent fall-back
onto a hand-written generator, which would keep alive on this one path the
exact drift issue #14 retires everywhere else.

### `minimal-app` stays hand-generated; tan-cli#309 fixed its CMake AND its `app:`

**`minimal-app`** is semantically closest to SDK `minimal`, but it is not
vendored from the SDK catalog at all — it is tan's OWN generator
(`tan/core/scaffold.py`'s `_minimal_app_files`), the ONLY tan wizard template
left hand-generated after the vendoring pass above. Folding it onto the same
vendored tree as `zephyr-app` would make the two templates byte-identical in
the wizard's template picker (a product decision to merge/deprecate one, not
something to invent here), and `contract/envelopes/init-preview-minimal-app/
expected.json` pins its exact eight-file list/order — path + change-kind
only, never file content or `board.yaml`'s `app:` value, so it did not need
re-pinning for the fix below.

Through v0.5.0-rc3 this template had TWO compounding bugs, and an earlier pass
at this fix landed only the first — which, alone, turns a silent wrong-binary
build into a hard CMake configure error, not a working one (caught by
adversarial review before it shipped):

1. **Which file `west build` even reads.** `board.yaml`'s `app:` decides this,
   via the planner's `_zephyr_app_dir` (`tan/planner/orchestrator.py`): it
   resolves `app:` to a directory and picks that directory ITSELF whenever it
   holds a `CMakeLists.txt` of its own, falling back to the PARENT only when
   it does not. This template's `src/` deliberately keeps its own
   `CMakeLists.txt` (the two-file split below), so `app: ./src` sent `west
   build` straight at `src/CMakeLists.txt` — the root `CMakeLists.txt`
   (`project()` + `add_subdirectory(src)`, never `add_executable`) was dead
   code the entire time, not the file at fault.
2. **What that file said.** `src/CMakeLists.txt` — the file actually
   configured — called plain `add_executable(alp_app ${ALP_APP_SOURCES})`, no
   `find_package(Zephyr ...)` anywhere in either CMake file. CMake configures
   and links that shape fine: measured on a real checkout, `west build -b
   <board> <project>/src` produced a genuine PE32+ x86-64 `alp_app.exe` built
   from `CMakeFiles/alp_app.dir/{main,features/app_bootstrap}.obj` —
   `app_bootstrap.c` WAS compiled and linked, just into a host binary Zephyr's
   own build machinery never touched — so `tan build` reported success for a
   project that was never Zephyr at all.

tan-cli#309 fixed both, in `tan/core/scaffold.py`: `_minimal_app_root_cmake`/
`_minimal_app_src_cmake` now emit `find_package(Zephyr REQUIRED HINTS
$ENV{ZEPHYR_BASE})` before `project()` in the root file, with `src/
CMakeLists.txt` contributing via `target_sources(app PRIVATE ...)`/
`target_include_directories(app ...)` against Zephyr's own `app` target
instead of a second `add_executable` — the same KIND of CMake every vendored
tree above already writes, while keeping its own smaller, hand-generated
CONTENT; and `_minimal_app_board_yaml` now emits `app: .` (the project root)
instead of `./src`, so `_zephyr_app_dir` resolves straight to the root file
without ever consulting `src/`. Measured after both fixes, against a real
CMake + Ninja + Zephyr SDK: configure reaches Zephyr's own boilerplate
(`Loading Zephyr default modules`, board/toolchain/devicetree resolution) and
a full build compiles `src/features/app_bootstrap.c` into `app/libapp.a`
alongside `src/main.c`, which Zephyr's own link step pulls in whole
(`-Wl,--whole-archive app/libapp.a`) on the way to a real `zephyr.elf`.

**`crates/tan-core/src/wizard/service/c_project.rs` shipped the pre-#309
broken shape (both bugs) and was never fixed** — it was frozen, and tan-cli#269
deleted it; its own `wizard/vendored/MANIFEST.md` had
already flagged the CMake half of this ("a `board.yaml` declaring `os:
zephyr` over a plain-CMake tree is exactly the silent host-binary build that
issue [#14] reports") as "deliberately deferred, not a permanent gap" before
the freeze, and the freeze is why it never got un-deferred there. `minimal-app`
stays **not** the non-interactive `tan init` default — `zephyr-app` is
(tan-cli #97) — an independent choice (a vendored, real-catalog scaffold vs.
tan's own hand-generated stub) that #309 does not revisit.

**A correction to tan-cli#309's own "Measured" evidence.** Its table reports
`Machine: ARM`, a real `zephyr.elf`, `CMakeFiles/app.dir/src/main.c.obj`
present, and no `app_bootstrap*.obj` — but under the pre-#309 shape (`app:
./src` + `src/CMakeLists.txt`'s `add_executable(alp_app ...)`), the object
directory is named `alp_app.dir` (the target's own name), never `app.dir`,
and paths are relative to `src/` (already the CMake source root), so the real
artefact is `alp_app.dir/main.obj`, not `app.dir/src/main.c.obj` — confirmed
by reproducing that exact shape locally. `app.dir/src/main.c.obj` and a real
ARM `zephyr.elf` are what the SAME `E1M-AEN801` plan's OTHER Zephyr slice
(`m55_he`, which builds `${SDK_ROOT}/firmware/alp-stock-shim`, a genuine
Zephyr app with its own unrelated `src/main.c`) would produce. The evidence
table most likely mixed that slice's build output into the `minimal-app`
customer slice's (`m55_hp`) row — the underlying defect (silent wrong-binary
build) is real and independently reproduced above, but that one table
conflates two slices.

**`host-tooling-starter`** (a host-tool monorepo scaffold, not a
firmware/board.yaml project — categorically out of the scaffold catalog's
scope) is **retired entirely** (tan-cli#14): its `WizardTemplateId` variant,
generator (`c_project.rs`'s old `gen_host_tooling_files`), and registry entry
are gone, not just left unvendored.

Reverse gap (informational): the SDK catalog also ships `peripheral`,
`multicore-rpmsg`, and `gateway`, none of which has a tan wizard counterpart
today. `multicore-mailbox` was in that list until tan-cli#864 vendored it.

`multicore-rpmsg` is NOT merely unvendored -- it cannot be vendored as it
stands. Its catalog `files.user_owned` omits a root `CMakeLists.txt` and
`prj.conf` while its own emitted `README.md:22` diagrams one, so
`_require_complete_tree` refuses the tree (`init.template-unreadable`, exit 5);
`linux/CMakeLists.txt:24` builds `src/main.c`, which the envelope never emits;
and `linux/CMakeLists.txt:21` points its generated dir at the project's PARENT.
Filed upstream as alplabai/alp-sdk#1712; vendoring it is blocked on that.

## Per-SKU substitution (alp-sdk#864/#877) — not a two-line patch

Earlier (`75ef3b02`, tan-cli#25's original vendor point) `--sku` substituted
only the rendered `board.yaml`'s `som.sku:`/`preset:` lines, and the
`cores:` key stayed the template's own canonical SKU's core for every SKU —
for `minimal` that meant `m55_hp` (Alif) even when `--sku E1M-V2N101` was
requested, a non-buildable core id on Renesas silicon. alp-sdk#877 fixed
`--emit scaffold` to derive the real per-SKU app core (`app_core_for_sku`'s
SDK-side equivalent) and adapt every file that names it: `board.yaml`'s
`cores:` key, `CMakeLists.txt`'s `--core` flag, and `README.md`'s
"On real silicon" board-id line (now the fully-qualified Zephyr 4.4 form,
e.g. `alp_e1m_v2n101_m33_sm/r9a09g056n48gbg/cm33`). Confirmed for `minimal`:
`E1M-AEN801` and `E1M-V2N101` now differ in `board.yaml`, `CMakeLists.txt`,
and `README.md`; `prj.conf`, `src/main.c`, and `testcase.yaml` (not part of
the scaffold envelope, see below) stay byte-identical between the two.

The vendored `minimal`/`sensor`/`edge-ai`/`diagnostics` scaffolds' `cores:` key
is `m33_sm` for `E1M-V2N101`/`E1M-V2M101` and `m55_hp` for `E1M-AEN801`. `iot`
has no per-SKU variance; its app core is always `m55_hp`. The shipping Python
reader derives the `--cores` companion-splice target from each planned
`board.yaml` through `vendored_app_core_key`, rather than re-deriving it from
`app_core_for_sku`. `plan_template_files` reads and retargets the tree first;
`splice_companion_cores` then operates on those actual bytes. Unit tests in
`python/tests/core/test_scaffold.py` cover the family mapping, companion splice,
and heterogeneous app-owner selection, so a future re-vendor cannot silently
move the app core while the CLI keeps using an independent table.

### Heterogeneous `cores:` — `vendored_app_core_key` reads the `app:` owner

`edge-ai`'s `board.yaml` lists its companion core FIRST
(`a55_cluster:`/`a32_cluster:`, `os: "off"`, no `app:` key) and the real app
core SECOND (`m33_sm`/`m55_hp`, the one with `app: ./src`) — the reverse
insertion order every single-core `minimal`/`sensor` tree happens to share
with its app core being the only entry. `vendored_app_core_key` therefore
scans every child under `cores:`, tracking the current `  <core>:` key, and
returns whichever one owns a `    app:` line, instead of positionally
trusting the first indented child (which used to be correct only because
`minimal`/`sensor` are single-core). Python's
`test_vendored_app_core_key_skips_a_pre_declared_companion_listed_first` and
`test_splice_adds_a_companion_and_a_default_rpmsg_channel` are the regression
guards for the lookup and for where a `--cores` splice lands its IPC endpoint.

`testcase.yaml` and `iot`'s `native_sim.conf` are vendored alongside the
scaffold envelope but are **not** part of `--emit scaffold`'s output — the
catalog's `files.user_owned` for every mapped template is
`board.yaml`/`prj.conf`/`CMakeLists.txt`/`src/main.c`/`README.md` (plus, for
`edge-ai`, `src/cold_chain.c`/`src/cold_chain.h`) only. `native_sim.conf`
(tan-cli#379) is the same class and, for `iot`, the same PAIR:
`testcase.yaml`'s `extra_args: EXTRA_CONF_FILE=native_sim.conf` is what loads
it, so vendoring one without the other shipped a scaffold whose own twister
scenario and whose own documented `west build` named a file that did not
exist. Both are byte-diffed against the catalog example's own copy
(`scaffold_byte_parity.py`'s `NON_ENVELOPE_EXTRAS`), not against the emit.
`testcase.yaml` is a byte-exact copy of the canonical example's own
`testcase.yaml`
(`examples/peripheral-io/hello-world/testcase.yaml` for `minimal`,
`examples/peripheral-io/i2c-master/testcase.yaml` for `sensor`,
`examples/ai/cold-chain-monitor/testcase.yaml` for `edge-ai`,
`examples/bringup/board-selftest/testcase.yaml` for `diagnostics`,
`examples/connectivity/mqtt-telemetry/testcase.yaml` for `iot`) — the SDK's
twister harness for that example, family-independent like every other
non-`board.yaml` file. `tests/parity/scaffold_byte_parity.py` diffs it
against that example directory rather than the live scaffold emit.
