<!-- SPDX-License-Identifier: Apache-2.0 -->
# SETOOLS — signing an Alif Ensemble slot0 ATOC for Flow D

`tan flash`'s `alif_mram_jlink` backend ("Flow D": J-Link straight over SWD,
no SE-UART) burns a **signed ATOC** into an Alif Ensemble part's on-die MRAM.
Producing that signature is Alif's own job, done by the Alif Security Toolkit
(SETOOLS) `app-gen-toc` step — `tan` does not sign anything itself; it drives
`app-gen-toc` for you when it can find it, and refuses loudly, naming exactly
what it tried, when it cannot (tan-cli#365).

## SETOOLS is not part of tan, and never will be

SETOOLS is **license-gated and obtained directly from Alif**. Neither `tan`
nor alp-sdk redistributes it. Get it from the Alif developer portal under
your own Alif account, then point `tan` at the directory you installed it
into — the sections below cover how.

Two shapes matter, depending on host OS:

- **Linux bundle**: `app-release-exec-linux-SE_FW_x.y.z` — the one
  executable `tan` looks for inside it is `app-gen-toc` (`west flash`'s own
  `alif_flash` runner, for the SE-UART path, looks for `app-write-mram`
  separately; Flow D here never does). Running `app-gen-toc` writes
  `app-package-map.txt`, its own build **report** — not another executable,
  and not something `tan` searches for the way it searches for the tool.
- **Windows**: a genuine Windows SETOOLS install ships `app-gen-toc.exe`
  instead of the bare Linux name; `tan` looks for both.

## Pointing `tan flash` at your install: three sources, one precedence order

`tan flash` accepts three ways to say where SETOOLS lives. **Highest
precedence wins outright** — a lower source is never consulted once a higher
one resolves:

1. **`--setools-dir <path>`** — a flag on `tan flash` itself. The one durable,
   discoverable-from-`--help` way to pin this per invocation, regardless of
   shell session or manifest state.
2. **`SETOOLS_DIR=<path>`** — an environment variable. Survives across
   `tan build` runs (unlike the manifest field below), but is scoped to
   whatever shell/session set it.
3. **`flash_args.setools_dir`** in `build/system-manifest.yaml` — lowest
   precedence, **never executed** (tan-cli#1343/#1344), and **not durable**: the
   manifest is project-controlled, and tan will not run an `app-gen-toc` a
   checkout picked for a write to a board. A manifest-only source is still
   *found* (so the messages can name it), but a `tan flash` that writes refuses it
   as `flash.setools-untrusted-source` before any spawn, and `--dry-run` / a
   run that only previews skip the sign (`setools.signSkipped: true`, issue
   `flash.preview-sign-skipped`) instead of reporting the ATOC placement. Name
   the install yourself with the flag or the environment variable. `tan build`
   also regenerates this file on every run
   (`python/tan/commands/build/manifest.py`) and alp-sdk's own emit carries no
   `setools_dir` key, so a hand-edit here would be overwritten anyway.

If none of the three resolves, `tan flash` refuses with a message naming all
three sources, in this same order, and how to set each one — it never
searches the filesystem for a plausible SETOOLS install: a *wrong* SETOOLS
silently signing against the wrong part is worse than `tan` refusing outright.

## What `tan` actually does with it

When a Flow D entry has no `atoc`/`atoc_address` yet (an AEN801 slot0 slice's
manifest today typically carries only `jlink_flash_device` and
`slot0_load_address` — alp-sdk's emit does not sign anything itself),
`tan flash` drives one `app-gen-toc` sign step for you:

1. makes a **private scratch overlay** of your SETOOLS install in the system
   temp directory (tan-cli#1325) — small directories copied, the large `alif/`
   firmware directory and the top-level tools symlinked, a fresh `build/` —
   and never writes into the install itself;
2. copies the build's raw `.bin` into the scratch `build/images/` and writes
   the ATOC config to the scratch `build/config/` (the `DEVICE` entry: see
   below);
3. runs the scratch copy of `app-gen-toc` inside the scratch tree against that
   config;
4. reads the resulting ATOC's MRAM placement, size and entry list back out of
   the scratch `build/app-package-map.txt`, and hands J-Link the scratch
   `build/AppTocPackage.bin`.

Your SETOOLS install is **byte-identical** afterwards: `build/AppTocPackage.bin`,
`build/app-package-map.txt` (which is APPEND-mode, the accumulated sign record
including your hand-runs), `build/images/`, `build/config/` and the SETOOLS logs
are all left exactly as they were, and no lock file or copy-out directory is
created in it. Because nothing shared is written, two `tan flash` runs against
one install can no longer cross-pair (tan-cli#380) without any lock. The scratch
tree is removed when the entry finishes; the entry reports it as
`setools: {dir, source, scratch, scratchRemoved}`.

A successful sign names which SETOOLS install did it (`--setools-dir` or
`SETOOLS_DIR`; see `setools.source` in `tan flash`'s own output), not only a
failed one. A manifest-only `flash_args.setools_dir` never signs (see source 3
above).

Because the sign is side-effect-free, `--dry-run` (and a run that only previews) run
`app-gen-toc` too, in the scratch tree, so the preview reports the real ATOC
placement, **when the install came from `--setools-dir` or `SETOOLS_DIR`**. With a
manifest-only source the preview skips the sign and says so. They still never
spawn `JLinkExe`.

### The `DEVICE` entry (tan-cli#1322)

The device configuration is an entry *inside* the ATOC package, and a Flow D
write replaces the whole table, so an ATOC signed without it **deletes** the
resident one rather than preserving it (measured on an evk-02: the resident
package `0x15C40` carried `DEVICE` `0x138` + the app; the app-only replacement
was `0xA50`). `tan flash` therefore signs a `DEVICE` entry by default, in the
exact shape alp-sdk's bench recipe uses (`binary`, `version "0.5.00"`,
`signed: true`), ahead of the app entry. Its source is, in order:

1. `flash_args.setools_device_config` — a path (relative paths resolve against
   the build root like every other manifest path); a path that does not exist is
   refused, never swapped for the stock file;
2. SETOOLS' own `<SETOOLS_DIR>/build/config/app-device-config.json`.

With neither, the run refuses with `flash.device-config-missing` (also under
`--dry-run`, before `app-gen-toc` is spawned). `--no-device-config` opts out and
signs an app-only ATOC; the envelope then says
`setools.deviceConfig.included: false` and the replacement note states that the
resident `DEVICE` entry is deleted. The stock file carries firewall regions
opened to `any_master`, HFXO trims and `SE_BOOT_INFO`; a CPU-only Zephyr app
boots without it (proven), bus masters writing to SRAM0 are not.

A preview names the entries the new ATOC carries (`This ATOC names: DEVICE,
m55_he.`). For a package that you supply (`flash_args.atoc`), tan reads the names
from the file (`DEVICE, ALP-HE`); if it cannot read them, it says so and names
none. A preview starts no J-Link, so it lists the resident entries that will not
be rewritten only when you supply them as
`flash_args.resident_atoc_entries: [DEVICE, ALP-HE, ...]`. The real run reads them
from the board (see [`--atoc-unqueryable`](#--atoc-unqueryable--a-flow-d-write-replaces-the-whole-atoc)).
On a chip other than the Ensemble E8 the refusal without `--atoc-unqueryable` has
the same names, and says that the resident table is unknown.

Write an entry as `ALP-HP@0x80020000+0x4000` to protect that program: tan refuses a
write that touches its sectors (`flash.write-sector-overlap`). The refusal does not
apply when this run writes the program itself, or when the new ATOC starts it from
another place. A name in a package that you supply is not enough: if that package
still starts the program from the old place, it stays protected. If tan cannot read
the package, every program that this run does not write stays protected.

If you already resolved a signature yourself — an explicit `flash_args.atoc`
+ `flash_args.atoc_address`, or `flash_args.atoc_map` pointing at your own
`app-package-map.txt` — none of the above runs; `tan` uses what you gave it
verbatim.

## When a Flow D write needs `--confirm` (tan-cli#1712)

**`tan flash` writes a Flow D slice (`alif_mram_jlink`) without `--confirm`.** For a preview, use
`tan flash --dry-run`. The chip ID check, the read-back and the questions stay as they are, and
`--confirm`, `ALP_FLASH_FORCE=1` and `flash_args.confirm: true` answer none of them.

Two cases still only preview and exit 1 with `flash.confirm-required`, until you add one of those three:

- **`build/system-manifest.yaml` has `flash_args.confirm: false`** (or the key with an empty value).
  Slices that go into one ATOC must agree on it. `--confirm` and `ALP_FLASH_FORCE=1` still write: the
  command line is the later word. **This key does not protect a board for long: every `tan build` and
  `tan run --flash` writes the file new, without it, and then tan writes the board.** Use
  `tan flash --dry-run` for a preview.
- **tan has no chip ID to compare the board with**: the project has no `flash_args.expect_dpidr`, and
  the chip is not an Ensemble E8. Set `expect_dpidr` and `jlink_device`: that is safer than
  `--confirm`. `tan probe identify` shows the ID of a connected board.

On an Ensemble E8 tan always checks the chip ID before it writes, also with `--confirm`. When the
project has no `expect_dpidr`, tan uses the known ID `0x4C013477`. A project with another ID is refused
before J-Link starts. The ID stops a write to a board that shows another one. It does not prove which
chip or board is connected: other chips can have the same ID, and two boards with an E8 have it.
`--raw` does the same with the ID that the SDK metadata has for the SKU (`debug.expect_dpidr`), and
refuses a project with another ID with `flash.raw-invalid`. When the SDK has no ID for the SKU and the
project has none, `--raw` checks nothing and the warning `flash.dpidr-preflight-unarmed` says so.

`--raw`, `--ram`, `yocto_wic`, `xspi_flashwriter` and `linux_mtd` still need `--confirm`. When a run
writes the Flow D slices and only previews another one, it exits 1, and its last line names what tan
did not write.

**Flow D slices of one board must go into one boot list**, because each write replaces the whole list.
tan refuses all of them before J-Link starts when it cannot do that: when they differ in
`jlink_flash_device`, `jlink_serial`, `jlink_device` or `expect_dpidr`, or when only some of them bring
their own package (`atoc`, `atoc_map`, `atoc_address`). Two different `jlink_serial` are two boards,
and tan writes both. When every slice brings its own package, tan does not check this.

## Reviewing a Flow D write before it runs (tan-cli#1318)

`tan flash --dry-run --format json` puts a `plan` block on every Flow D entry:
`jlinkScript` (the exact Commander script, `exec DisableAutoUpdateFW` first),
`argv`, `writes[]` as `{name, address, size, path, sectorSpan}`, and `atoc`
`{address, size, entries, signedByTan}`. `sectorSpan` counts 16 KiB sectors
(`first`, `end` exclusive, `count`, `bytes`) because the loader rewrites whole
sectors: an ATOC of 2640 B at `0x8057F5B0` rewrites the sector
`0x8057C000`-`0x80580000`. tan therefore writes whole sectors with the old data around the
images (see "The data beside the images" below). `wholeSectors[]` as
`{name, first, end, keptBytes}` shows them, and `jlinkScript` names their files with
placeholders (`tan-sectors/...`). For an ATOC tan signs, the
placement and entry list come from `app-gen-toc` run in the scratch overlay, so
they are what a real run will write; a dry run still never spawns the J-Link tool.

### The write halts the core and does not reset it (tan-cli#1712)

By default `loadbin` resets the target first. The boot firmware then starts the old program from
the MRAM that is being written. The write session therefore halts the core and resets it only at
the end. For one application and the boot package (the ATOC) the script is, after the probe
selection:

```
si SWD
speed 4000
device <part-number profile>
connect
exec SetSkipProgOnCRCMatch = 0
h
mem32 0xE000EDF0, 0x1
verifybin <old data> <sector address>
loadbin <app sectors> <first sector of the app>, noreset
loadbin <ATOC sectors> <first sector of the ATOC>, noreset
verifybin <app sectors> <first sector of the app>
verifybin <ATOC sectors> <first sector of the ATOC>
RSetType 2
r
g
exit
```

- **Old data:** one `verifybin <old data>` line for each sector that an image covers only partly,
  then one for each other sector of the boot list that tan has read; see "The data beside the images"
  below. J-Link stops at the first one that differs, before any `loadbin` (measured with V10.16 and
  V9.74). A dry run cannot know the lines for the boot list, so its `jlinkScript` does not have them.
- **More applications:** one `loadbin` and one `verifybin` line each; the ATOC is always last.
  Applications whose sectors hold nothing that the boot list on the board uses are written first, so
  that a power cut there leaves everything that the board starts as it was. The others follow in the
  order of the plan. When that list is not good, all of them keep that order, which a dry run shows.
  Without `slot0_load_address` the application is inside the ATOC, and only the ATOC is written.
- **Proof of the halt:** the `mem32` line reads DHCSR. `C_DEBUGEN` (bit 0), `C_HALT` (bit 1) and
  `S_HALT` (bit 17) must be set, for example `00130003`. `0xFFFFFFFF` is no answer and no proof.
  Every `loadbin` needs a proof after the last `connect` or `h` before it.
- **Checked twice:** before the write session, tan runs a short session with the same device:
  `connect`, `h`, `mem32 0xE000EDF0, 0x1`, one `savebin` for each partly covered sector, the `mem32`
  again, one `savebin` for each other sector of the boot list (see "The boot list in memory" below),
  the `mem32` again, `mem32 0xE001E014, 0x1` (see "Which core was halted" below), `exit`. Every DHCSR
  value must prove the halt; for the last one see that section. It
  runs after the wrong-board check (`expect_dpidr`), which only reads the chip ID, so a wrong board
  is never halted. Without the proof tan starts no write session. Neither does it when J-Link
  failed, or when it is not proven that J-Link has ended (see "Has J-Link ended?" below). The
  write session checks again, because J-Link's `exit` lets the core run in between.
- **The wrong-board check cannot reset the board** (tan-cli#1693). It reads the chip ID with `SWDSelect` and
  `SWDReadDP 0`, as `tan flash --ram` does, and sends no `connect`. So `jlink_device` only switches the
  check on, and J-Link does not get it. Whether J-Link can attach with the device of the write shows in the
  halt check, which stops before the write when it cannot.
- **The halt check also compares the chip ID** with the one that the wrong-board check read
  (tan-cli#1761). Without `expect_dpidr`, tan keeps the first ID of the run for each probe, by its serial
  number, and compares every later session through that probe with it (tan-cli#1693): the second try of
  the write, the next entries, the boot check and the read-backs. If it reads another ID or none, tan stops and
  writes nothing. The message names what both checks read, or, when the check read no ID and J-Link shows why, that
  cause: for example a board without power, a probe that another program uses, or one that J-Link lost and that is
  gone from USB or back on it. When the chip also answered while J-Link measured no voltage, as with a debug cable
  without the VTref line, "no power" is no cause.
  `jlink.haltCheck.reason` always names what both checks read. No later entry starts. The code is `flash.entry-failed`, as
  for the wrong-board check; for `--raw` without an ID it is `flash.raw-failed`. A wrapper can start
  J-Link more than once: in both checks every ID must be the right one, and the last start must read
  one. Two limits remain:
  - All chips of one type have the same ID, so another board of the same type is not noticed.
  - A board that changes between the halt check and the write is noticed only after the write. SEGGER
    documents no Commander command that ends a session because of the chip ID, so the write session
    only prints it. What stops that session is the comparison of the data beside the images, when that
    data differs. `--raw` and images that fill whole sectors have no such comparison.
- **When the write session shows another chip ID** than the check before it (with or without
  `expect_dpidr`), the flash failed, whatever J-Link reported (`flash.entry-failed`, tan-cli#1693). The
  write may have gone to another board. tan names both IDs, reads nothing more from that board, and starts
  no other entry. Do not run the command again yet: keep the board switched on and check which board is
  connected. The folder with the old data stays `open`, and tan never offers that data for a chip
  with another ID. `jlink.haltBeforeWrite.dpidr` is the ID that the write session read.
- **When a check after the write meets another chip or another probe,** tan names both chip IDs or both
  serial numbers and starts no other entry. A good write stays good (exit status 0, except for
  `--raw --readback`, which could not compare). The message says what tan did not do on the first
  board: check the start of the program, or compare the data. This is no reason to flash again. After a
  failed write, the first board may hold an incomplete program: keep it switched on, connect the probe
  to it again, and run the same command again. `jlink.bootProbe.message` has the text for the boot check.
  After a good write it is a warning: `flash.jlink-reset-unconfirmed` when the start was not checked, or
  `flash.readback-fresh-unconfirmed` when the data was not compared.
- **When J-Link cannot connect to the core** in the halt check, tan names the device that J-Link used. It is
  `flash_args.jlink_flash_device` in `build/system-manifest.yaml`, which `tan build` takes from the
  alp-sdk metadata of the module in `board.yaml` (`som.sku`).
- **In the JSON output:** `jlink.idCheck` is the wrong-board check: `ended`, `dpidr` (the chip ID
  that J-Link read, or `null` when no chip answered) and `transcriptPath`.
  `jlink.haltCheck` is the check before the write: `halted`, `dhcsr`,
  `ended`, `dpidr` and `transcriptPath`, and after a refusal also `reason` and `transcriptTail`,
  J-Link's last lines, `chipChanged: true` when the chip ID was the reason, and `jlinkTooOld: true` when
  J-Link's version was. Its `coreProof` is explained in "Which core was halted".
  `jlink.haltBeforeWrite` is the write session: `halted`, `dhcsr`, after a failure `reason`, and
  `resetSkipped`, which counts J-Link's lines
  `Skipping reset & halt of MCU before download.` A missing line is `not proven`, not a failure.
- **Which core was halted** (tan-cli#1756): the two M55 cores answer J-Link with the same CPUID, but
  their DTCMs have different sizes. So tan reads DTCMCR (`0xE001E014`) behind the halt and compares the
  size field (bits 6:3) with the `sram_banks_kb` of the SKU in the SDK metadata. Measured on an
  E1M-AEN803, 10 of 10 reads each: `0x00000049` (256 KB) for the M55-HE, `0x00000059` (1024 KB) for the
  M55-HP. The register is in the core itself, so the read does not use the system bus. `coreProof` has:
  - `state`: `proven`, `other-core` (it is the size of the other core), or `not-proven` (the register
    could not be read, the size is that of no core, or tan does not know the sizes).
  - `core` and `expectedCore`: `m55_he`, `m55_hp` or `null`. `dtcmcr` is the word, `dtcmKb` its size.

  `--ram` and `tan probe regs` refuse only `other-core`; `not-proven` changes nothing. Before an MRAM
  write (Flow D and `--raw`) `expectedCore` is the core in the name of the J-Link flash device
  (`..._HE`, `..._HP`), not the core of the slice. There `other-core` does not stop the write, but tan
  warns (`flash.other-core-halted`): a program on the core that the device names may run during it. When
  tan wrote nothing, it does not warn.

  When J-Link ends with an error, tan excuses it only if J-Link ended at this read, printed no value for
  it, and its output shows no other failure. tan does not know every text of J-Link, so this is no proof
  that the probe still works. The session that writes or loads connects again and proves the halt again.
  Every other error counts as before.
- **The watchdog of the old program** (tan-cli#1754) stands still while the core is halted, but counts
  while J-Link programs the MRAM, so it can restart the chip in the middle of a write. Measured on an
  E1M-AEN803 with J-Link V10.16: 464.5 to 471.3 ms for a write of 96 KiB, 6 of 6. So the write session of
  Flow D and `--raw`, and the load session of `--ram`, switch it off right behind their halt. The
  address comes from the alp-sdk metadata of the halted core (`cores[].watchdog`, only with `type`
  `arm-cmsdk-apb`). For the address `0x40100000`, the lines are:

  ```text
  mem32 0x40100008, 0x1         CTRL: was it running?
  w4 0x40100C00 0x1ACCE551      LOCK: unlock the registers
  w4 0x40100008 0x0             CTRL: off
  w4 0x4010000C 0x1             INTCLR: clear its interrupt
  w4 0xE000ED04 0x40000000      ICSR: clear a waiting NMI
  w4 0x40100000 0xF15A3C2D      LOAD: a value that only tan writes
  Sleep 1000                    a restart that was already requested comes in this time
  ```

  - Directly before the first `loadbin`, two `verifybin` check that CTRL is 0 and LOAD has that value.
    If not, J-Link ends the script, nothing is written, and tan says to switch the power of the board
    off and on and to run the same command again. When an earlier flash of the board may be
    incomplete, tan does not advise that, and only says to run the command again.
  - `--ram` has these two checks before it changes the core for the new program. When they stop the
    session, only the watchdog of the old program is changed, and tan lets that program run again.
    When an earlier flash of the board may be incomplete, or tan cannot read the record of one, tan
    does not advise to switch the power off or to run `tan reset`.
    After the load, tan writes `0xFFFFFFFF` to LOAD, the value after a restart. CTRL stays 0.
  - After the write tan reads LOAD, VALUE and CTRL. Another value shows that the core was reset or that
    the watchdog ran during the write, so the write counts as failed. tan says so, and also whether the
    board holds the new data. A value that J-Link did not print proves nothing.
  - When the session stops for another reason before it writes, the watchdog stays off until the next
    restart. tan says so: run `tan reset` if the program needs its watchdog. When the old data has
    changed and tan does not write again, tan only says that the watchdog may be off, and does not
    advise a restart: only J-Link says that nothing was written.
  - After a good `--raw` or `--no-reset`, tan also says that it stays off (`flash.watchdog-off`). After a
    Ctrl-C when no restart followed, a sentence in the message says it, without that code; it says only
    "may be off" when the check of CTRL before the write was not reached or not good. tan names
    `tan reset` only when it has compared the new data with the chip, or when it wrote nothing, and
    never while a write of the board may be incomplete. tan says nothing about it when
    the first read showed that the watchdog was not running (bit 0 of CTRL). When that read fails, tan
    stops there: nothing is written, and nothing is switched off.
  - `jlink.watchdog` (`ram.watchdog` for `--ram`) has `state`, `core`, `type` and `base`, and after the
    session `wasRunning` (`null`: not known), `switchedOff`, `nmiPending` (bit 31 of ICSR directly
    before the write; `true` does not stop it) and `afterWrite` (`load`, `value` and `ctrl`). `reason`
    has J-Link's words when it stopped at one of these lines: with `refused`, and with `off` when both
    checks were good and a read behind them failed. `state` is
    `off`, `refused` (J-Link stopped at one of these lines), `not-reached` (it stopped earlier),
    `not-proven`, `planned` (the session was not started) or `not-known`: the alp-sdk has no address
    for this core, or tan does not use it and `reason` says why (another type, or a block that does not
    lie in `0x40000000` to `0x4FFFFFFF`). Then the write goes on as before, without these lines. The
    plan in the output of `tan flash`, also with `--dry-run`, has the lines for the core that the
    J-Link flash device names.
- **A halt that fails now and then:** a core in lockup can restart while J-Link tries to halt it.
  Measured on an E1M-AEN803: 1 of 4 flashes stopped at the halt check. This check writes nothing, so
  when only the halt failed and J-Link has ended, tan runs it again, up to 3 times in total
  (`haltCheck.tries`), with `--raw` too. `jlink.sessionRetries` has each repeat, and
  `flash.session-retried` says so. The write session is never repeated: when the halt fails there,
  tan stops.
- <a id="a-reset-by-j-link-itself"></a>**A reset by J-Link itself:** when J-Link cannot connect to the core,
  it connects under reset on its own. That restarts the board, and Linux with it (measured on an
  E1M-AEN803). tan cannot prevent it. When J-Link's output shows it in a session of Flow D or `--raw`, tan
  warns with `flash.reset-fallback`. The write then goes on as before, and the exit code does not change.
  - `jlink.resetFallbacks` counts it: `connectUnderReset`, `resetPin` (what J-Link says about the reset
    pin in the same sessions) and `sessions`, with the names of `data.connection.attempts[].session`: one
    for each session that had such a reset, so a name can be there twice. Without one, the field is absent.
  - The warning names the sessions and the next step. When a write session came with or after the reset,
    Linux may have been starting while tan wrote. Flow D compares the data with the chip after the write;
    `--raw` does it only with `--readback`. Without that, read the data with `tan probe dump` and compare it
    yourself; that needs no other write. The dump connects to the core too, so J-Link may reset the board
    once more (`probe.connect-under-reset`). When the data differs, keep the board switched on and run the
    same command again.
  - The pin reset that tan itself sends at the end of a Flow D write is not counted, although J-Link
    prints `connect under reset` in its answer to it, in every good flash too.
  - **No warning is no proof that there was no reset.** tan knows only the words that J-Link has used so
    far, and output can be lost. A reset pin fallback alone gives no warning here.
- **A core that does not halt:** its program may sleep and close debug access, or the core may be
  held in reset or never have been started. A sleeping core can still accept the halt: on an
  E1M-AEN803, DHCSR went from `00150001` to `00130003`. If every earlier flash ended without an
  error, `tan reset` starts the program again, and the same command right after it can reach the
  core before it sleeps. After an interrupted flash, a reset can leave the board unable to start.
- **Failure lines:** the entry fails, whatever J-Link's exit status is, on
  `Failed to prepare for programming`, `Failed to perform RAMCode-sided Prepare()`,
  `Timeout while preparing target`, `Failed to preserve target RAM` and `Unspecified error -1`.
  Upper and lower case count as equal.

**Seen on a board** (E1M-AEN803, eight writes with J-Link V10.16 and one with V9.74):

- Both versions accept `exec SetSkipProgOnCRCMatch = 0`. V10.16 answers `OK (returned: 1)`, V9.74
  prints nothing.
- In every good write the last `r` prints `****** Error: Failed to halt CPU.`, and the exit status
  is 0. After that, V10.16 answers `g` with `OK`, and V9.74 with
  `****** Error: CPU is not halted`. tan then says "J-Link sent the pin reset but could not reach
  the core afterwards; this is usual on this module".
- The loader inside J-Link uses the RAM at `0x20000000`, size `0x00010000` (DTCM).

#### The data beside the images

J-Link's loader rewrites whole 16 KiB sectors and fills the bytes that a file does not supply
with 0xFF. An image rarely fills its last sector, and the ATOC never fills its own. `tan flash`
keeps the other data in these sectors, without a question. (`tan flash --raw` takes only whole
sectors and saves no old data, but it uses the same lock and the same check for a J-Link that may
still run.) The sector size was measured only on the Alif Ensemble E8. For another chip, or one that
neither the manifest nor the SDK names, tan does the same but gives the warning
`flash.sector-size-unmeasured`: if J-Link erases more there, data beside the program is lost. Make a
copy of data you need from these sectors before you flash.

Before all that, and in a dry run too, tan checks that every image and its whole sectors lie in the
MRAM of the module, as `--raw` does: the SDK metadata of the SKU in `board.yaml` gives the range.
Otherwise it refuses with `flash.write-outside-mram`. If the SDK does not know the range, tan writes
without this check and warns with `flash.mram-window-unknown`.

tan also compares the link address in the ELF of the program with `slot0_load_address`. A program
that is linked below it (for the ITCM), or for another MRAM address, is refused with
`flash.mram-image-not-mram-linked`: it would be written without an error and then not start. A `.bin`
without its ELF beside it is not checked for this.

#### A program that the module cannot start (tan-cli#1696)

When tan signs the boot list, its entry starts the M55 core at `slot0_load_address`. So tan first checks
that the `.bin` begins with a valid vector table there: a stack pointer in RAM, aligned to 4 bytes, and a
reset address with bit 0 set that lies inside the image. Otherwise it refuses with
`flash.image-cannot-start`. This comes before SETOOLS and J-Link start, also with `--dry-run`, and no
option switches it off. The usual cause is a program for MCUboot:

* **The project has `CONFIG_BOOTLOADER_MCUBOOT=y`.** Its program begins with room for the MCUboot header.
* **board.yaml has a `boot:` block** with `method: mcuboot`, or without a method, which means the same.
  tan refuses this before it looks for the program. When the build left no program that tan can find, the
  code stays `flash.entry-failed`. This is so for `west flash` on an Alif module too, where `--dry-run` said
  before that it would run `west flash` (exit code 0); now the exit code is 1.

`tan flash` cannot write a program for MCUboot yet. Remove the option or the `boot:` block and build again.

You can write the signed file (`zephyr.signed.bin`) yourself, as section 0.5 of `docs/aen-provisioning.md` in
alp-sdk describes, but only when all three of these are true:

1. The module has an Ensemble E8, such as the E1M-AEN801.
2. The program is for the M55-HE.
3. The boot list on the module still starts MCUboot. It no longer does after a `tan flash` that wrote its own
   boot list: the core then starts directly at `0x80010000`.

**Do not use section 0.5 in any other case.** Its J-Link device and its address `0x80010000` are only for that
core, and without MCUboot in the boot list the signed file does not start. A program for the M55-HP, for example,
belongs at `0x802B0000`.

**What tan checks:** the program for the M55-HE and for the M55-HP, alone or both in one boot list. **What
it leaves alone:**

* a boot list that you supply (`flash_args.atoc`, `atoc_map` or `atoc_address`): it can start MCUboot, and
  then a signed file in slot0 is right;
* programs for the A32 cores, helper MCUs, `--raw`, and every other write method. `--ram` has its own checks.

tan refuses a stack pointer only when it surely is not in RAM: it is 0, it is in the MRAM, or it is after the
end of the core's DTCM. The sizes come from the SDK metadata of the SKU. tan does not know the address of
every RAM of the chip, so it accepts any other value.

A boot package that you supply (`flash_args.atoc`) can start programs that this run does not write.
They must be on the board already, so tan refuses a write into one of their sectors with
`flash.write-sector-overlap`. One file that holds such a program completely is allowed.

One write has these steps:

1. **Read:** the session of the halt check also reads every partly covered sector. A sector that
   cannot be read completely stops the run: `flash.sector-read-failed`.
2. **Save:** tan saves these sectors on the PC before the write, and the sectors of the boot list that
   it has read.
3. **Check:** the write session first compares all of them with the board (`verifybin`). This is a new
   J-Link process, because after a `savebin` J-Link would only check its own copy. If the data has
   changed, nothing is written; tan reads it again and tries once more
   (`jlink.oldDataRetry`). The second time the run stops: `flash.old-data-changed`. Only J-Link says
   then that nothing was written, so the copy of the old data stays open. The run also stops
   when the second read finds 0xFF where data was: J-Link may have started a write that its output
   does not show. For the boot list this counts only when the new list is not good. For the same
   reason it stops when a sector that was read again holds the new image now and did not before. When
   you flash the same program again, a wrong first read can cause this too. tan reads only the partly
   covered sectors and the boot list again, so it cannot see such a write in a sector that an image
   covers completely and that is not part of the list. It also stops when the list cannot
   be read again and nothing else had changed, and when tan could not read the board again, for example
   because the probe is gone. Then the board may hold an incomplete program, so keep it switched on. If
   the check fails for another reason, the message has J-Link's own words.
4. **Write:** whole sectors, which are the old data with the image on top. J-Link must confirm
   every file with `Verify successful.` in the answer to that check, also when it exits with 0
   (`haltBeforeWrite.newDataChecks`). A `Verify failed` after the write started is always a failure.
5. **Compare:** after a good write and the boot check, a new session reads all written sectors
   without halting the core, and a second time with the core halted if the first read found other
   data or a core in lockup. The result is in `jlink.freshReadback`; see `--readback` below.

**The saved data** is in one folder per write, which `jlink.backup.path` names:

- Linux and macOS: `~/.local/state/tan/flash-backups/`, or `$XDG_STATE_HOME/tan/flash-backups/`
- Windows: `%LOCALAPPDATA%\tan\flash-backups\`

The folder belongs to the user who runs tan. `<ADDRESS>.bin` is the data of one sector around which
tan writes the images: what the board had, with the data in it that this run puts back. And
`manifest.json` has the time, the images, the probe and the state: `open` until the compare was
good, then `done`. tan keeps the last 10 `done` folders and never deletes an `open` one. It also
never deletes the oldest folder of each board: that one has the data from before tan's first flash
of the board, as far as that flash saved it. A board is a probe (serial number and USB port) and the chip
ID that J-Link reports. All chips of one type have the same ID, so two boards of the same type on one
probe share one oldest folder. If you change boards on one probe, copy the folder after the first
flash of each board. The oldest folder is the one with the earliest time in its name, so a wrong clock on
the PC can change which one it is. If a part of
the path is a link or a junction, tan uses and names the real folder; a link that the environment
variable itself names stays as it is.

- **tan saves only the sectors that the images cover partly, and the old boot list.** Other data in a
  sector that the new images cover completely is replaced, and tan keeps no copy of it. That can be the
  old program. To be able to go back to it, make your own copy first, for example with
  `tan probe dump`.
- **The old boot list** is in `atoc-<ADDRESS>.bin`, one file for each sector, exactly as the board had
  it. `bootList` in `manifest.json` has the addresses and checksums, and `jlink.backup.bootList` the
  addresses. tan only stores it: it does not offer it and never writes it back. Only the
  sectors that the write session compares are there, so there is none when tan could not read the
  list. Folders of older versions never have one.
- **An `open` folder from an earlier run** does not stop the next flash. The warning
  `flash.backup-open` says that data on the board may already be erased, and names every such folder
  that has more than 0xFF in it, the newest first. `jlink.openBackups` lists all of them. A folder
  of a chip with another ID is not of this board, so it is left out; without a chip ID
  (`flash_args.expect_dpidr`) tan cannot know the board. **To end the warning:** look at the board.
  If data is missing, flash the program again that you flashed then: tan asks when data is missing
  there. If nothing is missing, move the folder to another place and keep it there as long as you
  like.
- **A program that sleeps** also leaves an `open` folder, because tan cannot compare the board then.
  J-Link reported a good write, so this is no warning (`writeGood` in `manifest.json`), and tan never
  asks about it. The next good flash of the same sectors with the same serial number closes it. If
  data beside the program is 0xFF then, the program has probably erased its own storage: tan keeps
  what is on the board, and warns one time with `flash.backup-closed`. A folder whose sectors no later
  flash writes stays `open`; `jlink.openBackups` lists it.
- **A folder with a name like `.tmp-...`** is a save that was interrupted at its end. A complete one
  counts as `open` at the next flash. An incomplete one is ignored: tan writes nothing to the board
  before the save is complete, so you can delete it.
- **Which probe:** only another serial number shows another probe. The same serial number on
  another USB port can be the same probe: tan names the folder and looks for a J-Link that still
  runs. If another tan is just writing with that other probe, the run stops with
  `flash.probe-busy`.
- **After an interrupted flash**, run the same command again. A sector can already hold 0xFF instead
  of its old data; see "[Old data after an interrupted flash](#old-data-after-an-interrupted-flash)".
- **J-Link may still run:** if tan was stopped during a write, its J-Link goes on (see "[When tan is
  stopped during a write](#when-tan-is-stopped-during-a-write)"). Until it has ended, the next flash
  with that probe stops with `flash.jlink-still-running`, and no option changes that. The folder of
  that write session (`jlink.session.folder`) decides this, not other J-Link programs on the PC. tan
  knows the end when the J-Link program itself has ended. If tan started a script instead of J-Link,
  for example one that uses the probe of another PC, J-Link's last line is the proof, but only when
  the script ended with 0 or 1 or printed `TAN_JLINK_STARTS=<n>` (see below). Without that proof tan
  asks you, but only when it sees no J-Link on this PC. It also asks when it cannot list the
  programs of the PC, or when that flash ran in another container.
- **An interrupted flash without a probe serial number** can be of any probe. Its folder keeps the
  mark that J-Link may still run until a later flash finds no J-Link on the PC, so every later
  flash, also of another board, is refused while any J-Link runs on that PC. Its data is never put
  back without the question, and its folder is closed only after your answer. The other way round, a
  run that does not know its serial number cannot end the mark of a named probe, so it asks about a
  J-Link behind a wrapper at every flash. Use `--probe-serial` to end that.
- **The files of that J-Link stay:** while J-Link may still run, tan does not delete the temporary
  folders with the sector files (`jlink.keptFolders`), and one line of its output names them. Delete
  them by hand when no J-Link runs. The folder with the signed package and the keys is always
  deleted, because J-Link does not read it.
- **One tan per probe:** see "[Other tan commands with the same probe](#other-tan-commands-with-the-same-probe)".
  A second `tan flash` that writes stops at once with `flash.probe-busy`. Boards on different probes can
  be flashed at the same time: name the probes with `--probe-serial` or `--probe-usb-path`.
- **A damaged folder** stops the run with `flash.backup-damaged`, and a folder that cannot be used,
  for example on a full disk, with `flash.backup-store-unusable`. Nothing was written then.

#### Old data after an interrupted flash

If a flash was interrupted, or failed after J-Link had started to write, run the same command again.
tan compares the board with the `open` folders. Where the board has data, that data stays. Where the
board has lost data beside the images, tan can put the saved data back in the same write. Lost means
0xFF in blocks of 16 bytes, or exactly the wrong value that tan read there after the failed write. A
value that your program wrote later is not lost.

**This works only while J-Link still finds the core.** On an E1M-AEN803, J-Link was killed during a
write, the probe then reset the board, and both Cortex-M55 cores stayed off. No flash is possible
then, and tan has no way to repair that. So keep the board switched on, and contact Alp Lab support
with the folder if the second flash fails.

tan cannot see whether this is the same board: a probe can be moved from one board to another. So
it asks. The question names the folder with its time, the serial number and the USB port of its
probe, and the probe of this run when it is not the same:

| Answer | What tan does |
|---|---|
| `restore` | Puts the copy back. |
| `keep` | Leaves the board as it is. After the write the folder gets the state `kept`: tan does not delete it and does not ask about it again. Take this answer if your program erases or formats this storage itself. |
| `other-board` | Leaves the board as it is. The folder stays `open` for the other board, so tan asks again next time. To end that, move the folder to another place. |

- **An answer counts only for its question.** `--old-data` takes the answer with the ID of the
  question, for example `--old-data restore:1a2b3c4d`. The stopped run prints it. The ID comes from
  the kind of question, the folder, the probes and, when `restore` is possible, the lost ranges. An
  answer without an ID, or with another one, stops the run, and tan prints the new options.
- **Use the option for one run, and not in a fixed script.** tan cannot see that you have connected
  another board to the same probe: the ID is the same then, and `restore` would write the data of the
  first board on the second one.
- **Several questions:** give `--old-data` one time for each. When the run has already flashed an
  entry before it stops, the message lists each entry that is not flashed yet with its option
  (`--core <id>` or `--helper <name>`): run the same command one time for each, so that you do not
  flash the first one again. When no option flashes only the rest, because one write is for several
  cores, the message says so.
- **The question about J-Link** comes before tan touches the board, when tan cannot know whether the
  J-Link of the interrupted flash still runs. One J-Link session comes before it: it only lists the
  connected probes (`ShowEmuList`), because tan needs the serial number of the probe to find the
  folders. Look on this PC before you answer, and on the PC with the probe if that is another one;
  tan looks again after your answer. The answer also counts for data that is lost from the folders of this
  question. If other folders have data for the same place, tan asks about them too.
- **When the copies are from different times** (other data on the board or in another folder, in the
  same 16 KiB sector), tan does not offer `restore`: the storage would be a mix of old and new data.
  The old data stays in the folder. tan looks at each sector alone, so storage that goes on in the
  next sector can still become such a mix.
- **When tan cannot ask** (no terminal, `--format json`, `--ci`, `--non-interactive`), gets another
  text, or gets no answer for 120 seconds, it writes nothing and stops with `flash.old-data-missing`
  or `flash.jlink-still-running`. After `flash.old-data-missing` the remaining entries are not
  started. A script that runs in a real terminal should pass `--non-interactive`, so that it never
  waits.
- **Other methods:** `--old-data` without a Flow D or `--raw` entry is refused
  (`flash.old-data-invalid`).
- **Only the newest folder of a sector counts**, for one probe (serial number and USB port). tan uses
  an older one only where the newer one saw the data already missing (0xFF, or the wrong value of a
  failed write), for example after a second interrupted flash or the answer `other-board`. When the
  newest one is of a good write, tan does not ask.
- **A good write does not hide a folder of another USB port or without a serial number.** Two probes
  can have the same serial number, so that folder can be of another board. tan can then ask about it
  although a newer copy exists, and it does not name the newer copy. Look at the date in the question
  before you answer `restore`.
- **Another probe or chip:** data of a probe with another serial number, or of a chip with another
  ID, is never used. The same serial number on another USB port can be the same probe, so tan asks.
- **When a folder is closed:** a good write closes the older folders of the same probe (serial number
  and USB port) for its sectors, because the new folder has all the data. The state is `done` when tan saw
  the old data on the board, else `kept`; tan never deletes a `kept` one. If you flash another board
  with the same probe after an interrupted flash, tan does not ask about the data of the first board any more.
  `flash.backup-closed` then names the folder one time. The same warning comes when a program has
  changed the data since the interrupted flash. `jlink.closedBackups` names each closed folder
  and the reason. An interrupted flash without a probe serial number is closed only by your answer.
  When tan cannot change a folder, it says
  so in one line (`jlink.backup.error`), and the write is still good.
- **When a folder stays open after a good flash:** that earlier flash did not end properly, and this one did not
  write its program again, so that program may be incomplete. `flash.backup-open` names the program and its
  address at each flash, and `programNotWritten` in `jlink.openBackups.records` has the address (the
  same field in `jlink.closedBackups` is always empty). Run that flash again. If you
  do not need that program any more, move the folder to another place. tan does not ask again about old data in the
  sectors that the good flash has written. A program counts as written again when all its bytes were written, or
  when a program was written to the same start address: a new build can be shorter. For a boot list, its end counts.
  After `--raw`, only all its bytes count. One flash must write all the programs of the earlier one: after an
  interrupted flash of two cores, flash both together. If old data was behind a longer earlier program and the
  shorter one does not reach it, the folder stays open too, because tan did not look there.
- **`tan flash --raw`** takes whole sectors, so it saves no data and never asks about lost data. After
  a failed `--raw` write its folder stays `open` until one good write covers all its bytes. If you repaired the
  board in another way, move the folder to another place.
- **`jlink.oldData`** has the question (`jlink` or `data`), its ID, the options (`answers`), the answer,
  the folders with their probes (`from`), the probe of this run (`thisProbe`), and for lost data the
  number of bytes, the first address, and whether the data was put back (`restored`), from which
  folders (`restoredFrom`), and read there again (`checked`).
- **`tan flash --dry-run`** does not read the board or the folders, so it cannot say whether the real
  run will ask.

#### After a failed write

`jlink.haltBeforeWrite.written` is `nothing` when J-Link did not start or crashed before it reached
the chip. It is also `nothing` when J-Link did not exit with 0, its output shows no `loadbin`, and
the last command in the output is a step before the write that J-Link shows as failed: the
connection, the halt, or a check of the old data. Otherwise it is `unknown`, and tan reads the
written ranges in a new J-Link session that writes nothing.
`jlink.failedWrite.state` has the result:

| `state` | Meaning | What to do |
|---|---|---|
| `matches` | All the data is on the board; only the session failed. | Switch the board's power off and on to start the new program. A reset can start the previous one again. |
| `differs` | tan read other data. The board may hold neither the old nor the new program completely. | Keep the board switched on and run the same command again. |
| `unreadable` | It is unknown what was written; `reason` says why tan could not read. | Keep the board switched on and run the same command again. |
| `not-read` | J-Link may still be writing: its output has no end, or tan could not see that it has ended (`reason`). This also fails a write with exit status 0. With the reason `tan was told to end`, J-Link has ended, but tan did not read the board any more. When the write session read another chip ID, `reason` says so, and tan does not read that board. | Keep the board switched on until no JLinkExe or JLink.exe runs on the PC with the probe. Then run the same command again. |

- **After a write that was cut off, any new access can reset the board.** Measured on an E1M-AEN803:
  J-Link was killed at 10 % of a write. On the next access, about 3 s later, the probe restarted by
  itself and very likely reset the chip. The boot firmware refused the incomplete program, and the
  core did not answer any more. `tan probe identify --attach` is such an access too, so it is no
  first step here. Run the same command again. If the core does not answer any more, that fails too,
  and tan cannot repair the board: do not switch it off, and contact Alp Lab support with the folder
  that tan names. It has the data from before this flash. `tan reset` and a load into the RAM ask first in this
  state: see [Restarting a board with an incomplete flash](#restarting-a-board-with-an-incomplete-flash-tan-cli1731).
- **When J-Link crashes in a session that writes nothing** (halt check, read of the boot list, read-back
  or boot check), tan runs that session again, up to 3 times in total, but only when the output proves
  that J-Link had not reached the board. Measured with J-Link V9.74: exit status 139 right
  after the `S/N:` line of a read-back, and the write was good. A crash after that can reset the board, so
  the halt check then stops the flash: nothing was written, and the same command can be run again.
  - **One exception:** a read-back after a write that J-Link reported as good, and that nothing speaks
    against, runs once more after any crash. The program is complete then, so a reset does no harm, and
    without the read-back you would have to write again. After a write that is not proven good there is
    no exception.
  - The chip ID check sends no `connect`, so it cannot reset the board: up to 3 times after any crash.
  - `jlink.sessionRetries` has the `session`, `exitStatus` and `transcript` of each crash, and the
    warning `flash.session-retried` names them. (A repeat with a `reason` is no crash; see "A second
    read with the core halted" below.)
  - When the last try crashes too, tan says so. After a good write tan could not compare the board then,
    so keep it switched on and run the same command again. tan never repeats a write session.
- **Has J-Link ended?** The program that tan starts can be a script, and it can end while J-Link still
  runs, for example on another PC when an ssh connection is lost. For the write, tan also looks at
  the program itself and at everything it started: when that is SEGGER's own J-Link, its end is the
  end of the write. Otherwise, only `Script processing completed.` as the last line, or
  the exit status of a crash, shows that it has ended. Behind a script, that is still no proof for the
  write when the script ended with another code than 0 or 1, for example 255 after a lost ssh
  connection, or when tan was killed and nobody saw the code. So a script should print
  `TAN_JLINK_STARTS=<n>` on stderr, the number of its J-Link starts; tan then also needs `n` ended
  sessions in the output. A write must run one time: with `n` above 1 its result is `unknown`. tan
  asks the wrapper for that with `JLINK_RUN_MAX_ATTEMPTS=1`. The chip ID check, the halt check, the write, the read-back and the boot
  check all follow this rule; without the proof, their result does not count.
- **J-Link did not start:** exit status 126 or 127, or a Windows code such as `0xC0000135` (a
  missing DLL), without any output of J-Link. Then nothing was written and no J-Link runs.
- **When the run stops:** tan starts no session for the remaining entries while J-Link may still
  run, when the board may hold an incomplete program (`differs`, `unreadable`, `not-read`, or
  tan read other data after a good write), or when the core was not proven to halt: the
  next entry would reset the same board. The remaining entries get `status: "skipped"` and
  `flash.entry-failed`, and the exit code is not 0. If only a check after a good write did not
  finish, or could not read the board, that entry stays `ok`, and only the entries that were not
  started need a flash. A sleeping program can cause that.

If bytes beside the images have other values after a failed write (`failedWrite.beside.changed`),
tan warns with `flash.neighbour-changed`, names the folder with the old data and leaves it `open`.
The next flash asks whether to put that data back.

`jlink.failedWrite.reset` says whether the reset at the end was sent: `sent`, `not-sent`,
`unknown`, or `not-planned` (`--no-reset`, `--raw`). `jlink.reset` agrees with it: `unconfirmed`
for `sent` and `unknown`, `not-reached` for `not-sent`, and `not-sent` with `--no-reset` or `--raw`.

"Nothing was written for this entry" is about this entry only: an earlier entry of the same run may
have been written, and its own message says so. For `--raw`, tan says "No --raw region was written".
If an earlier flash was interrupted, a reset or a power cycle can leave the board unable to start. So
when there is saved data of a flash that did not end well, a refusal because the core did not halt or
no chip ID was read starts with "An earlier flash of this board may be incomplete; keep it switched
on." and does not advise `tan reset`. When one entry of a run failed or was not started, tan does not
advise to switch the power off and on for the others now, but only after a later flash without an
error.

#### The other Cortex-M55 during a write

J-Link halts one Cortex-M55 for the write (tan-cli#1825). A program on the other one could restart the chip in
the middle of it, for example with its watchdog. So on an Ensemble E8, `tan flash` and `--raw` also halt the
other one, through its own debug port, in short J-Link sessions. They send no `connect`, because a `connect` that
fails resets the board. The three sessions in the table were measured on the M55-HP of an E1M-AEN803 with J-Link
V10.16. There, the port of the M55-HP gave no answer after a write of a boot list that starts no program on that
core, and a reset. In 30 real writes on that module the M55-HP was halted directly before the write session, and
still halted when J-Link had written and compared everything. Not measured yet: J-Link V9.74, and the same sessions
on the M55-HE.
All other sessions of the flash use the J-Link flash device of the write (`jlink_flash_device`). When its name ends
with the core, for example `_HE`, they can only take that core. **When it names no core, J-Link looks for one again
in each session**, so it can take the held core and let it go on at the end. Then tan never says `held` and always
warns, so name the device of one core. `tan flash --ram` does not hold the other core, and a dry run does not show
it.

| Session in `data.connection` | What it does |
|---|---|
| `other core check` | It reads which core answers and its DHCSR. It changes no register of the core, but reading DHCSR clears its mark of a reset. |
| `other core halt` | It writes `0xA05F0003` to DHCSR and looks again 1 s later. |
| `other core release` | It writes `0xA05F0000` to DHCSR. An `other core check` must prove directly before it that the core is halted. |

The order is: `other core check`, `other core halt`, the halt check and all reads of the old data,
`other core check` again, and then the write. Only that last check says that the core is held. After an
`other core halt`, tan writes nothing without it. When the old data had changed and tan writes a second time, it
repeats only that last check and sends no new `other core halt`. When the J-Link flash device names no core, tan
learns from the halt check which one J-Link halts (`haltCheck.coreProof.dtcmKb`), so the first two sessions come
after it. Then the halt check runs once more and must show the same core. All this makes a flash about 10 s longer,
with the check after the reset and the lists of the probes that tan reads before each of these sessions. That was
measured in 23 flashes of two programs and their boot list (8.8 to 11.7 s of about 31 s each). An `other core
release` takes 1.33 s more, and the second halt check comes on top; neither was needed in these flashes.

| What the checks find | What tan does |
|---|---|
| The core halts | It holds the core during the write: `state` is `held`. |
| The core does not halt in 3 tries, was reset two times meanwhile, or the last check does not prove the halt | It writes nothing: `flash.other-core-not-stopped`. No other entry starts. |
| The same, but an earlier flash of this board is still open | It writes, because only that repairs the board, and warns: `flash.other-core-not-held`. |
| A Cortex-M55 answers, but its DTCM does not have the size that the SDK metadata has for this core | It halts nothing and writes nothing, as when the core does not halt. The message has the value that it read and the size in the metadata. |
| J-Link itself halted the core that tan holds, by its DTCM size, so nothing halts the core that the flash device names | It writes nothing: `flash.other-core-not-stopped`, `reason` is `jlink-halts-this-core`. While an earlier flash of this board is still open, it writes and warns: `state` is `not-held`, `flash.other-core-not-held`. |
| The flash device names no core, and the halt check does not show which one J-Link halts | It writes without holding a core and warns: `state` is `not-held`, `reason` is `core-of-the-write-not-known`, `core` is `null`, `flash.other-core-not-held`. |
| The flash device names no core, and the halt check shows two times which one J-Link halts | It halts the other one, writes, and warns, because the write session can still take another core: `state` is `not-held`, `reason` is `core-of-the-write-not-known`, `core` is the core that it halted, `flash.other-core-not-held`. |
| The same, but the second halt check shows another core, or none | It writes nothing: `flash.other-core-not-stopped`. While an earlier flash of this board is still open, it writes and warns. |
| Nothing answers at the port in 3 checks, or something that is no Cortex-M55 by its IDR or CPUID | It writes without holding the core: `state` is `not-held`. When the boot list starts a program on that core, or tan did not read the list (always for `--raw`), it warns: `flash.other-core-not-held`. This does not mean that the core is not running. |
| The answers do not agree, or do not prove the core | It writes nothing, as when the core does not halt. |
| tan knows no debug port of the Cortex-M55 cores on this chip (every chip but the Ensemble E8) | It writes as before: `state` is `not-known`. |
| J-Link [resets the board on its own](#a-reset-by-j-link-itself) in the write session, after the last check | tan cannot prevent it, and does not write again. The core was perhaps not halted: `state` is `not-held`, `reason` is `reset-in-the-write-session`, and tan warns: `flash.other-core-not-held`. |

When you run the command again after a failed write, the first sessions send no `connect`, so they do not reset
the board: the list of the probes, the chip ID check, `other core check` and `other core halt`. The halt check,
the read of the boot list and the write do send it, so J-Link can reset the board there. tan sees that in the
last `other core check`.

After the write:

| How it ended | The other core |
|---|---|
| A good write with the reset | The reset starts the halted core on an E1M-AEN803 (10 of 10 resets by J-Link). That was measured without a write before it, and on no other module, so tan does one `other core check` after the reset. The next table has the four answers. |
| The same, but the check gives no clear answer, or a signal ended the flash before it | It may still be halted, and tan says so: `released` is `null`, and the note stays. |
| The same, but no core answers, and the new boot list starts no program on that core | This is what tan expects. It checks until three checks agree, says it in one line of text and gives no warning: `released` is `null`, `silentAfterReset` is `true`. The note stays, but it blocks nothing. Any other answer counts only when it has the mark of a reset. While an earlier flash of this board is open, tan warns as in the row above. |
| The same, but another chip answers | The board or its connection changed. tan says so and does not advise a reset: `leftHalted` is `another-chip`. |
| The write session had its reset, but the read-back or another check found wrong data | tan only does the `other core check` and sends no `other core release`. |
| A good write with `--no-reset` or `--raw` | **It is halted and stays halted**, also when none of its programs lies in the written sectors: tan cannot prove that it uses nothing of what changed. When the flash device names no core, a later session can have let it go on, and tan says so. Restart the board with `tan reset`, or switch its power off and on. |
| Nothing was written, and this command halted the core | It goes on. That is also so when Ctrl-C, SIGTERM, SIGHUP or an error ends tan before the write: tan first lets the core go on, which takes a few seconds, and then ends. |
| Nothing was written, and an earlier `tan` command had left the core halted, for example with `--no-reset` or `--raw` | It stays halted, because the flash memory can have changed since its program stopped: `leftHalted` is `halted-by-earlier-tan`, and a note stays. A good flash with its reset ends that, or `tan reset`. |
| The write failed, or nobody knows | **It stays halted.** Its program could restart the chip while the board holds an incomplete program. Keep the board switched on, do not reset it, and run the same command again. |
| The write failed, but tan read all the new data on the board (`failedWrite.state` is `matches`) | It stays halted. Follow the error of the entry: that one says what to do next. |
| It was halted before tan came | It stays halted: `leftHalted` is `halted-before-tan`. If you did not halt it with a debugger, switch the board's power off and on. tan does not say this while a flash of this board is open. |
| The same, but an earlier tan had halted it first, and this command wrote | As when tan halted it now. When a `tan reset` was sent since then, only a good write whose reset has reached the core ends this: tan then lets the core go on. |
| It stays halted, but the board may have restarted since the last check | tan does not know whether it is still halted, and says so. J-Link reset the board on its own, was stopped, or crashed (then the probe can restart the board some seconds later), or tan cannot tell whether the reset of a failed write was sent. |

DHCSR has a mark of a reset (bit 25). After a good write it shows whether the reset has reached the other core. A
core without it is still in the middle of its old program, and the flash memory has changed:

| The first check after the reset | What tan does |
|---|---|
| Halted, with the mark | `other core release`, and one more check. The core runs: `released` is `true`, and the note goes. |
| Halted, without the mark | **No release.** It stays halted, and tan warns: `released` is `false`, `leftHalted` is `reset-not-seen`, and the note stays. |
| Not halted, with the mark | It runs: `released` is `true`, and the note goes. |
| Not halted, without the mark | Its old program may be running, and tan warns: `released` is `null`, `leftHalted` is `runs-without-a-reset`, and the note stays, unless the core was halted before. |

When J-Link reset the board on its own in the write session, the mark can be from that reset, which came before
the end of the write. Then it proves nothing, and tan does as without the mark.

A read of DHCSR clears the mark. On an E1M-AEN803 with J-Link V10.16, the first check after a reset had it in 15 of
15 resets, and the next check had not. A session that compares the flash memory in between did not clear it (6 of 6).
After a real write it is the same: in 23 of 23 flashes with a reset the first check had the mark, the core ran, and
tan had to send no `other core release`. The new boot list started a program on both cores in all of them. If a write
session clears the mark on another module, a good flash ends with the warning of the second or fourth row.

`tan reset` restarts the board, and the halted core too. That was measured on an E1M-AEN803 (5 of 5), not on other
modules. If its program does not run after that, switch the board's power off and on. Do neither while a flash of
the board may be incomplete: tan then says to keep the board switched on. While J-Link may still run, tan advises neither.

- `flash.other-core-left-halted` says that the core stays halted, or may, and why.
- While tan waits for an answer that you type, the other core runs, unless it was halted before this command. After
  the answer, tan halts it again and reads the old data again.
- The first Ctrl-C during the write itself does not end the flash: tan waits for J-Link and ends the entry as
  usual, with the check after the reset. Any other Ctrl-C, SIGTERM or SIGHUP, and an error inside tan, end the
  flash. When this command has halted the core and has written nothing since then, tan first lets the core go on. In
  every other case it starts no session for that, and the message says that the core may still be halted.
- tan does not give the core back, or not surely, in these cases. The message, or the note on this computer, then
  says that the core may still be halted:
  - SIGKILL or a loss of power;
  - a signal while tan gives the core back. At the normal end of an entry the first Ctrl-C, SIGTERM or SIGHUP is
    enough. After a signal that ended the flash before its write, it is the second one. tan does not try again;
  - SIGQUIT while no J-Link session runs. tan then ends without a message;
  - on Windows also Ctrl-Break while no J-Link session runs, a closed window, and an end by the Task Manager. This
    follows from the code and is not tested on Windows;
  - the probe or the board changed, a J-Link may still use the probe, or the release itself fails.
- Before it halts the core, tan leaves a note on this computer, so that the next tan command with this probe says
  it, also after SIGKILL. A release, or a flash after which the core runs, removes it. After `tan reset` the note
  stays, but tan does not say it any more and it blocks nothing. That is so with `--confirm-console` too, because
  the console shows only one core. A good flash with a confirmed reset does the same when the core gave no answer
  before the write. tan does not see a power cycle by hand, so the next command still says it after
  one; `tan reset` ends that too. When the note and the command do not name the probe in the same way, it can be
  about another board: tan says it and never removes it. It also says which file to delete, but not when it refuses
  the command. When tan cannot save the note, it says so before it halts the core, and goes on.
- tan leaves that note also when the core was halted already. When no earlier tan did that, the note has
  `haltedBefore: true`, and tan never lets the core go on because of it. When nothing was written or the write was
  good, tan removes this note, and an older one counts again as before. After a failed write, or while an earlier
  flash of this board is open, it stays and replaces the older notes with `haltedBefore`.
- While that note is there, a `tan probe` command connects only to the core that writes, because the end of a
  session on the halted core can let it go on. So `read`, `dump`, `boot-list`, `regs` and `identify --attach` need
  `--core` with that core. Without it, with the halted core, or when tan does not know the access port on this
  chip, tan connects to nothing and says which `--core` to use (`probe.other-core-held`), and `--sdk-root` or
  `--build-root` when only that tells tan the chip. The message also names the file of the note: delete it when the
  board was switched off since then, or when it is another board. Each message of
  `tan flash` that names `tan probe dump` has the `--core` already. `identify` without `--attach` connects to no
  core and works.
- `jlink.otherCore` has `core`, `port`, `state` (`held`, `not-held`, `not-stopped`, `not-known`; `null`: the
  entry ended before tan could tell, for example at the halt check), `dhcsr` (the last one read), `tries` (how
  often tan sent the halt), `reason` (why it is not held), `startedByList` (the boot list starts a program on it;
  `null`: not read), `stayedHalted`, `released` (`true`: it runs, `false`: it stays halted, `null`: tan does not
  know, or did not halt it), and `leftHalted`, which is only there when it stays halted or may: `write-not-good`,
  `earlier-write-open`, `halted-before-tan`, `halted-by-earlier-tan`, `no-reset`, `reset-not-seen`,
  `runs-without-a-reset`, `another-chip`, `no-session-possible` or `release-failed`. `silentAfterReset` is only
  there when it is `true`.

#### Known limits

- **The Cortex-A32 cores keep running.** tan halts the core that J-Link is attached to, and on an
  Ensemble E8 the other Cortex-M55 too (see "The other Cortex-M55 during a write" above). A Linux system on
  the Cortex-A32 cores runs on while the MRAM is rewritten, and so does the other Cortex-M55 on another
  chip, or when tan did not hold it. Stop them first if they use the MRAM that you write, or data in the
  same 16 KiB sectors: what they write there between tan's check of the old data and the write is lost.
- **A watchdog can reset the chip during the write** when tan does not know its address (see "The
  watchdog of the old program" above), or when it belongs to a core that is not halted. When tan did not
  hold the M55-HP, and the boot list on the board has a program that this core runs in place from the
  sectors of the write, tan warns (`flash.hp-runs-from-write`; `jlink.runsFromTheWrite` has the names). tan
  does not switch off the watchdog of the other Cortex-M55. It stands still while tan holds that
  core: measured on the M55-HP of an E1M-AEN803 (5 of 5), not during a flash write yet, and on no other module.
- **Some things still end J-Link in the middle of a write**; see "[When tan is stopped during a
  write](#when-tan-is-stopped-during-a-write)".
- **J-Link V9.74 goes on after a failed halt.** When `h` fails, V10.16 ends the script there, but
  V9.74 goes on to `loadbin`. tan's halt check right before the write catches a core that does not
  halt. If the halt works in that check and fails only in the write session, V9.74 writes while the
  old program runs; tan then reports the write as failed. With V9.74 tan gives the warning
  `flash.jlink-ignores-failed-halt`. Other versions were not measured.

### When tan is stopped during a write

A write that stops half way can leave a board that does not start any more. So tan never stops a
J-Link that writes, and never starts a write a second time. J-Link runs apart from tan and its
terminal, and goes on when tan ends. This is for Flow D and `tan flash --raw`; the sessions before
and after the write only read.

| What happens during the write | What tan does |
|---|---|
| nothing, but it takes long | tan waits as long as J-Link needs. After 75 s it says one time that J-Link is still at work, or that J-Link has not reached the board yet. When nothing new comes for 10 minutes, tan says how to end a J-Link that hangs. |
| Ctrl-C | tan says that J-Link goes on, waits for it, checks the board, and starts no further entry. |
| Ctrl-C again | Only tan ends. It names J-Link's process number and the file with its output. J-Link goes on. |
| SIGTERM, or SIGHUP (a closed terminal or a lost ssh connection) | tan waits until J-Link has ended. It starts no check and no further entry, and then ends as failed: `data.interrupted` has the name of the signal, the issue is `cli.interrupted`, and in text mode the exit status is 143 or 129. |
| SIGKILL, `taskkill /F`, or a closed window on Windows | tan ends at once. J-Link goes on. |

When tan ended before J-Link, keep the board and the probe connected and switched on. The next
`tan flash` with this probe stops with `flash.jlink-still-running` until J-Link has ended. Then it
checks the board as after every interrupted flash, and `jlink.earlierWrites` names the transcript of
the write that no tan waited for. If only a program that J-Link started still runs, the message says
so and names it: the write is over then, and you may end that program if no other work needs it.

**A list of the probes that fails after a write has started** (tan reads one before each J-Link session,
also between the write and the read-back) keeps the hint that repairs the cause, but does not say to run the
command again or to unplug the probe first: a second write could follow. When the data is not compared with the
chip yet, the message says that it is not proven, to keep the board switched on, and to compare it with
`tan probe dump`, with the option that names the probe that tan wrote with. That is `--probe-serial` when no
other probe had that serial number, else also `--probe-usb-path`. Where tan cannot see USB (Windows, macOS),
it is `--probe-serial` alone. When probes share a serial number, the message first says to let the J-Link
wrapper show only the probe that tan wrote with. For a later entry after a
compared one it only says that nothing was written for that entry. The list before the boot check gives the
cause and its hint alone, because the read-back after it says what is true about the data. When no read-back
can follow (tan stopped J-Link, or was told to end), this message says so itself.

**Another tan command during a write** starts no J-Link at all, not even to list the probes. While the
first tan waits, the second one stops with `flash.probe-busy`, and with `flash.jlink-still-running` when
the first one has gone. See "[Other tan commands with the same
probe](#other-tan-commands-with-the-same-probe)".

**Let a write end before you use a J-Link for something else.** The lock is only for tan commands of the
same user on the same computer. A flash through west with a J-Link runner, a debug session, and tan as
another user do not see the write, and a reset by one of them hits the board in the middle of it. These,
and a tan command for another board, can also list the probes, and J-Link opens every connected probe for
that. What this does to a running write is not measured.

**A J-Link that hangs** is never ended by tan. When its output does not change for 10 minutes, you can
only end it yourself. The board may hold an incomplete program after that: keep it switched on and run
the same command again. tan first waits until the probe is ready.

**A read-back after a write that is not proven good** (it failed, its end is not proven, or a check of it
found other data) is treated like a write: when J-Link ends, the probe can reset the board, and the chip may
hold an incomplete program. This is also so for the second read with the core halted, which follows when the
first read found other data or the core in lockup, also with `--raw --readback`. A read of a core in lockup
proves nothing by itself: when a signal leaves no time for the second read, tan says that it could not read
the board, and the record stays open. So the first Ctrl-C, SIGTERM and SIGHUP wait for J-Link, and the second Ctrl-C
ends only tan. When J-Link does not end within the time limit (15 minutes), tan stops waiting and does not stop
J-Link. The next tan command then says that a J-Link still reads the board, and starts none beside it. The
script and the output of such a session are in `~/.local/state/tan/jlink-reads/` (Windows:
`%LOCALAPPDATA%\tan\jlink-reads\`). tan deletes them when that J-Link has ended. When tan cannot see whether it has ended, for example because
the ssh connection of a wrapper was lost, the next tan command stops with `flash.jlink-still-running`. It says
that this J-Link only reads, and has the command with `--jlink-ended` for you
([below](#other-tan-commands-with-the-same-probe)). When the read shows that
nothing was written, because old data had changed, tan would normally write once more. After a signal it ends
instead.

**Every other session that only reads** ends with tan: at Ctrl-C, SIGTERM, SIGHUP and at its time limit,
tan stops J-Link and every program that J-Link or its wrapper started on this PC, because a J-Link that is
left behind would block the probe. tan says so. Do not let a wrapper start something there that other work
needs, for example a shared ssh connection.

**A signal before the write session, or after it when the write is good,** ends tan at once. tan then says
what it knows: that it wrote nothing, that the write was good but not all checks were done, or that the
board may hold an incomplete program, with the folder of the old data. The program on the board may
stand still after that, so run the same command again. After such a SIGTERM or SIGHUP there is no JSON
output, only the text on stderr; Ctrl-C gives both.

**After a J-Link that was stopped or crashed**, the probe can restart: it leaves USB about 3 s later, for
1 to 2 s. This also happens to sessions that only read, for example at Ctrl-C, and with `tan probe`,
`tan reset`, `tan doctor` and `tan flash --ram`. So tan notes such an end in
`~/.local/state/tan/jlink-notes/` (Windows: `%LOCALAPPDATA%\tan\jlink-notes\`), and the next
tan command with this probe first waits until the probe has come back and stayed on USB for 3 s, or has
not left it for 10 s after the stop, at most 16 s. Where tan cannot see the USB devices, it waits 10 s. Only sessions
that read were measured, 9 stops; so 10 s has a margin. After a stopped session that only reads you do not
need to unplug the probe first, but expect that the board restarts about 4 s after the stop: a stop during a data
read reset the E1M-AEN803, and Linux with it, in 8 of 9 measured stops. A stop that is
more than 3 minutes old does not count. When tan was killed and nobody saw the end of its J-Link, the
next command waits one time, however long ago that was. Then it says that tan did not see how that J-Link
ended; it says "stopped or crashed" only when tan saw that. When the probe does not come back, no J-Link
starts.

A command can also start in the moment when the probe is away. On Linux, tan then waits before it chooses a
probe and says which one is missing. Otherwise it would say that the probe is not there, and with two boards it
would take the only probe that it sees, which is the other board. The same wait is there with a serial number
that two probes share, and with `--dry-run`. It ends 16 s after the stop. When nobody saw the end of that
J-Link, also when tan and its J-Link were killed during a write, it takes up to 16 s from the start of your
command, but only one time. Without such a J-Link there is no wait, and none for a probe that you name and that is
connected. One exception: after a `west flash` with several boards, tan does not know which probe was used, so
it can also wait when you name one with `--probe-serial`.

When the probe does not come back and another one is there:

- `tan flash` (also `--ram`, `--raw`, `--dry-run` and `west flash` with its `jlink` runner or an unknown one),
  `tan reset` and `tan model run` on a board stop with `flash.probe-ambiguous` and write nothing. This holds until
  3 minutes after that J-Link was stopped. When nobody saw its end, the first of these commands stops at any age,
  also when `tan probe` has already taken the other probe, and the ones after it stop for 3 minutes. The message
  names both probes. Connect the first one again, or choose the other one with the option in the message. `tan run`
  has no such option, so use `tan flash`. For `west` the message names none: connect the first one or wait, or with
  the `jlink` runner name the other one with `--probe-serial`. When tan cannot write its folder for the notes,
  waiting does not help `west`, and the message names that folder.
- After a write that was killed, with the same serial number on both probes, choosing the other one takes two steps:
  with `--probe-usb-path`, `tan flash` can stop with `flash.jlink-still-running`. Its message has an ID. When the saved
  data is of the first board, add `--old-data other-board:<ID>`.
- `tan probe` and `tan doctor` only read, so they go on with the other probe and say so. When nobody saw the end, they
  say it until a write has stopped once.

This does not stop you when you change boards: after a J-Link session with a normal end you can connect another
board and flash it at once. After Ctrl-C, a crash, a time limit or a `west flash` that failed, tan asks you to name the new
one. It also does so when you plug the same probe into another USB port. After a tan that was killed, this can happen
one time days later: tan cannot know when the probe restarted.

tan knows only about its own J-Link sessions of the same user on this PC. It does not see a J-Link that you or
another program started, or the tan of another user, and a clock that was changed can make these times wrong.
So with several boards, always name the probe. On Windows and macOS tan cannot see the USB devices: it waits before
J-Link lists the probes, as above, but it cannot tell that the first one is missing. `west flash` with an unknown
runner also starts when the probe is not stable after the wait, because it may need none.

**A J-Link that only reads** goes on when tan is killed. The next tan command with this probe waits up
to 10 s for its end, and then stops with `flash.jlink-still-running`. So does a flash whose own J-Link
crashed and left a program behind. On Linux, and elsewhere when tan started J-Link itself, the message
names the program. You may end it when it is J-Link or the program that tan started. Another one, for
example an ssh connection that a wrapper shares, you may end only if no other work needs it. When both
are in the list, the message calls it the J-Link of an earlier session and says to wait for its end. If tan
cannot tell whether a J-Link on this PC is that one, it says so: do not end it, because it may be writing to
another board. 16 minutes after the start of the earlier session, such a J-Link does not stop a flash
any more.

**A script that starts J-Link** and does not print `TAN_JLINK_STARTS=<n>` leaves tan without a proof when
no tan saw how the write ended: after SIGKILL, and also after a second Ctrl-C. Then the next flash asks
whether that J-Link has ended. In CI there is nobody to answer, so there it is a refusal until a person
has looked and given `--old-data`. Let the script print the number.

**What tan does not see:**

- Behind a script, J-Link can run on another PC. A J-Link there that only reads can still hold the probe
  after its tan was killed. tan waits for the probe and goes on: it could never find out here that this
  J-Link has ended, so a refusal would last for ever. If somebody stops that J-Link later, during a
  write, the probe can restart and cut the write off. Only after a write that is not proven good does tan
  stop until you have confirmed the end of such a read with `--jlink-ended`.
- After those 16 minutes, a reading J-Link that hangs can still run. This is possible on Windows and macOS
  behind a script, or when tan was killed right after the start of J-Link. If somebody stops it later,
  during a write, the probe can restart and cut the write off.
- When the folder of the notes cannot be written, tan says so one time and goes on. Then wait 10 seconds
  before you flash after a Ctrl-C or a crash of J-Link.

**tan cannot protect a write against these.** Let a write end before you do one of them:

- A container that stops, also with `docker stop`: all its programs end with it.
- `systemctl stop` of the service that runs tan, and the end of a CI job that stops all programs of
  the job.
- A logout on a Linux PC with `KillUserProcesses=yes` in `logind.conf`.
- On Windows, a program that runs tan in a job which ends all its programs and lets none leave it.
  `jlink.session.survivesParent` is `false` then, tan warns when the write starts, and a second Ctrl-C
  does not end tan.
- Power: the board, the probe, its USB cable or the PC is switched off, restarts or sleeps.
- A second program that uses the probe and is not a tan command of the same user, or somebody who stops
  J-Link itself.

The files of the write are in `~/.local/state/tan/jlink-sessions/` (Windows:
`%LOCALAPPDATA%\tan\jlink-sessions\`), one folder per write. tan deletes a folder only when its
J-Link has ended for certain. `jlink.session` in the JSON output has `folder`, `pid`, `end`
(`ended`, `not-started`, `unproven`), `survivesParent`, and if there is one the `signal` and the
first error of tan when it looked at J-Link (`lookError`). If a session after the write finds the
probe in use, tan warns with `flash.probe-busy`: J-Link may still be closing, or another program, for
example OpenOCD, uses the probe. J-Link reads copies of
the files that you flash, also with `--raw`, so you can build again while it still writes.

### Other tan commands with the same probe

Two J-Link programs can open the same probe, and J-Link does not say so. The second one can stop the
core or restart the probe while the first one writes. So only one tan command at a time uses a probe:
`tan flash` (also `--raw` and `--ram`), `tan probe`, `tan reset`, `tan model` with `--device`, and the
connection test of `tan doctor`.

- **The probe is in use:** tan waits up to 10 s for the other command and says so after 1 s. Then it stops
  with `flash.probe-busy`. The message names the other command and its process number; wait until that
  command has ended. With the waits for an earlier J-Link and for a probe that restarts, the start can
  take about 36 s in the worst case.
- **Two flashes:** a second `tan flash` that writes to MRAM (Flow D or `--raw`) does not wait for the first
  one but stops at once: it would replace the new program without a word. A second `tan flash --ram` waits
  like the other commands, and then replaces the program that the first one has loaded.
- **A `tan flash --ram` that shows the output of your program** keeps the probe until it ends. When its
  load is over, the message says that you can also end it with Ctrl-C.
- **A write without its tan still runs:** the command stops with `flash.jlink-still-running`. When only a
  program that was started with J-Link is left, the message says that the write is over, names that program,
  and says when you may end it.
- **tan cannot know whether a J-Link has ended,** for example behind a script that does not print
  `TAN_JLINK_STARTS=<n>`, on another PC, or in a container. `tan flash` asks about a write; the other
  commands stop, and their message has a command with an ID: `tan probe identify --jlink-ended <ID>`. Look
  on this PC and on the PC with the probe first. When no J-Link runs there, run that command.
  - The same is so for a J-Link that reads the board after a write that is not proven good. Here `tan flash`
    does not ask but stops with the same message, which says that this J-Link only reads. This has no time
    limit. A read whose end is proven asks nothing.
  - It counts for this one session only. An ID that fits nothing changes nothing.
  - It never counts for a J-Link that tan can see, nor for a write while any J-Link runs on this PC.
  - The interrupted flash stays open: its saved data is kept, and the next `tan flash` still compares it
    with the board.
  - On Windows and macOS, tan can also stop because of a J-Link that perhaps belongs to an earlier session
    that only read. If you know that it is another one, the same option ends the wait of up to 16 minutes.
  - `data.jlinkEnded` in the JSON output has `cleared` (`id`, `kind` `write` or `session`, `folder`,
    `probeSerial`, `usbPath`) and `notFound`.
- **Which probe:** probes with other serial numbers do not stop each other. With the same serial number,
  tan needs the USB port of both. On Windows and macOS tan does not see the USB devices, so give
  `--probe-serial` to both commands. Without it tan stops, because it cannot know which probe it would get.
  This is also so for a write that was interrupted: when it was on another board, the message names the
  serial number of that probe, and `--probe-serial` with your own one lets the command go on.
- **`tan doctor`** does not read the version of J-Link while a write runs on this PC, with any probe, or when
  tan cannot know whether an interrupted write has ended. The check is `unknown` then, with the info
  `doctor.jlink-version-skipped`, and the exit code stays the same. With `--format json` doctor never waits,
  unless you ask for the connection test. Without a write, the version check runs beside other commands:
  J-Link does not open a probe for it, but a J-Link wrapper that asks the probe for its firmware does.

**This works only between tan commands of the same user with the same state folder on the same PC.** tan
does **not** see these, and they do not see the write:

- another user, `sudo tan ...`, another `XDG_STATE_HOME`, `HOME` or `LOCALAPPDATA`, and a container with its
  own files;
- an older tan on the same PC: v0.9.0-rc4 has no lock for the probe;
- a CMake `flash` target that `tan flash` starts (`baremetal_cmake_flash`), and a `west flash` that it starts
  with a runner other than `jlink`. tan cannot see inside a CMake target, so when that one uses J-Link, do not
  run another tan command with the same probe. The target ends at the first Ctrl-C, but has no time limit
  ([Other writes](commands.md#other-writes-no-time-limit-and-ctrl-c-ends-them));
- every program that is not tan, such as SEGGER's own tools, a `west flash` of your own, a debugger or
  OpenOCD.

Do not use them with this probe before the write has ended. When the state folder cannot be used, a command
that does not write to MRAM still stops for a write that it can see there. Otherwise it says so and goes on
without this protection.

### `west flash` with the `jlink` runner (tan-cli#1693)

Zephyr's `jlink` runner starts J-Link by itself. What `tan flash` does with a `zephyr_west_flash` entry depends
on the runner, from `flash_args.runner` or the `flash-runner:` line in `zephyr/runners.yaml` of the build:

| Runner | Board | What tan does |
|---|---|---|
| `jlink` | the SDK names a `jlink_flash_device` for its chip | Refuses before anything starts, also with `--dry-run`: this runner skips the signing and all checks of tan's own way. Remove `runner: jlink` if you set it in `flash_args`, build again with `tan build` and a current alp-sdk, then run `tan flash` again. That needs Alif's SETOOLS. |
| `jlink` | any other, also an Alif Ensemble chip without that device (E4 today, or your own SoM data) | Runs `west flash`, with the info `flash.west-jlink-unchecked`: tan's checks of the probe, the board and the written data do not apply. It is a warning when tan cannot read the SDK's data of an Ensemble chip. |
| tan cannot read it | any | Runs `west flash`, with the same code as a warning that has the reason. tan does not keep the probe for it, so start no other tan command with this probe until `west` has ended. |
| `alif_flash`, `rzv2n_mtd_flash`, any other | any | Runs `west flash` [without a time limit](commands.md#other-writes-no-time-limit-and-ctrl-c-ends-them). |

- **One command at a time:** with the `jlink` runner tan holds the probe until `west` has ended, and does not
  start `west` while another tan command or its J-Link uses the probe (`flash.probe-busy`,
  `flash.jlink-still-running`). When tan cannot see the probes, it assumes that `west` can use any of them. With
  `--probe-serial` it knows which one.
- **tan does not stop a write:** with the `jlink` runner, or one that tan cannot read, `west flash` has no time
  limit. The first Ctrl-C and SIGTERM wait for its end, and a second Ctrl-C ends only tan. The next command then
  waits for the end of that J-Link like after an interrupted Flow D write. After one Ctrl-C and a good
  `west flash` the exit code is 0, because the write is there.
- **When it hangs:** tan says after some minutes without new output that you can end it yourself, and what that
  costs. It never does so by itself, so give a CI job its own time limit, longer than the longest build and write.
- **Several probes:** when tan sees more than one, name yours with `tan flash --probe-serial <serial number>`; tan
  gives it to `west flash` as `--dev-id`. Without it tan lists the probes and stops with `flash.probe-ambiguous`
  before `west` starts. A `--dry-run` does the same and ends with exit code 1.
  - A probe that only the build names (`--dev-id` in `board.cmake`) is not enough: two probes can have this number, and
    `west` builds again before it reads it. `--probe-serial` wins over it, because it comes last.
  - `--probe-serial` stops with `flash.probe-ambiguous` when several probes have this number, and with
    `flash.probe-not-found` when none has it.
  - It stops with `flash.probe-selector-unsupported` when `west` also flashes an image with another runner, or when the
    build gives `jlink` an argument that can name another probe: `--tool-opt` (`-O`), `--pre-script-cmd`, `--flash-script` or
    `--dev-id-type`. `--probe-usb-path` always stops, because J-Link chooses by the serial number only.
  - On a chip that tan can write itself (the first row of the table), each of the two options stops the whole run with
    the same code, before any entry is written.
  - Open: `west` builds again before it flashes. When that changes the runner or its arguments, tan has checked the old ones.
  - On Windows and macOS tan cannot see the probes, so `west` starts, and `--probe-serial` is given on without a check.
    `west` gets no input from the terminal here, so J-Link cannot ask which probe to use. Always name one there.
- Its output has no moving progress bar.
- **Windows:** when `west` ends with an error while a J-Link runs on the PC, tan cannot tell whether it is the one
  of `west`. It then says that the write may still run, and the next command asks you.
- **Linux:** when `west` ends with an error, tan waits until every program that it started has ended, because a
  J-Link can still write. After some seconds tan names the program it waits for. A helper that the build left can
  be that program: only then end it yourself. After a failed build tan does not wait.
- **macOS:** tan cannot see these programs. When `west` ends with an error, tan takes its J-Link as ended. With a
  J-Link wrapper of your own that can end before J-Link does, look yourself before the next command.
  When tan itself was killed, nobody saw how `west` ended: the next command asks you, and names the command for
  your answer (`tan probe identify --jlink-ended <ID>`).
- **A J-Link wrapper of your own** (`--commander`) that opens its own session (`setsid`) and has another name than
  J-Link: when `west` fails, or `west` or tan is killed, tan cannot see that it still runs. Look yourself before
  the next command.
- Its session has a folder in `~/.local/state/tan/jlink-reads/` (Windows: `%LOCALAPPDATA%\tan\jlink-reads\`).
  `data.entries[].west` in the JSON output has `runner`, `refused`, `chipDataUnread` (only with that warning), and
  `session` with `folder`, `pid`, `end` and `survivesParent`.

### Restarting a board with an incomplete flash (tan-cli#1731)

After a flash that did not end well, the flash memory can hold an incomplete program. The board may then not
start again after a restart. `tan reset` restarts the chip, and `tan flash --ram` can restart it when it
connects or cleans up. A live `tan model run --device` or `ab --device` loads into the RAM in the same way. So
these commands ask once while the record of such a flash is open:

* The record is on the PC, so no J-Link starts before the answer. Nothing else can use the probe through tan
  while the question waits.
* The question says what can happen, what to do first (repeat that `tan flash`, with the board switched on), and
  which flash it was: its entry, time and folder. Only `yes` goes on. Anything else, or no answer in 120 seconds,
  stops with `flash.earlier-flash-open` and exit 1.
* A run that cannot ask (no terminal, `--non-interactive`, `--ci`, `--format json`) stops at once.
  `--allow-incomplete-flash` says yes in advance. Use it for one run and not in a fixed script.
* If the repeated flash fails too, leave the board switched on and contact Alp Lab support with the folder that tan
  names ([After a failed write](#after-a-failed-write)).
* After a yes, the command does what it did before this question existed. The record stays open.
* **When the question comes again after a good repeat:** a good flash closes the record only when it has the same
  probe at the same USB port and the same chip ID, because two probes can have the same serial number. It must also
  have written the programs of that flash again: a good flash of another program does not repair the first one. If you
  have already repeated that flash without an error, do not need that program any more, or it was another board,
  move the folder that the question names to another place. tan does not delete it or close it by itself, and does not say that a later flash repaired the board.
* When a J-Link of the earlier flash may still write, the command stops with `flash.jlink-still-running`
  as before. This comes first, and `--allow-incomplete-flash` does not change it.
* tan compares the serial number of the probe. A record with another serial number is of another
  board and no question. The USB port alone does not show another board, because you can move the probe. When
  the record or the run has no serial number, tan asks, too, and says that it cannot tell whether it was this board.
  Two probes with the same serial number look the same here, so the question names the USB port of that flash when
  this run uses another one.
* `tan model ab` loads two programs and asks at most once, before the first load. A typed yes counts for the
  same flash at the second load. When only then another flash is found open, for example because the second project uses
  another probe, tan stops there and does not ask.
* A record that tan cannot read counts, unless it still shows the serial number of another probe.
* `--dry-run` and a `--ram` run without `--confirm` do not reach the board and do not ask.

Only flashes with such a record count: Flow D and `--raw`. **`tan probe` and `tan doctor` do not ask, although their
access to the board carries the same risk:** do not use them first on such a board. `tan model` with a saved console
(`--capture`, `--against-capture`) does not reach the board and does not ask.

After `flash.old-data-changed`, tan itself can advise `tan flash --ram --allow-incomplete-flash`. The option is right
there, because J-Link reported that nothing was written. tan does not give this advice when an earlier flash is open.

### Interrupted runs and Windows

The scratch tree is removed when the entry ends, including on an interrupt (it is
registered before `app-gen-toc` starts). If it cannot be removed, the warning
`flash.setools-scratch-left` names it: delete it by hand. `SIGKILL` cannot run cleanup, so a killed
`tan flash` leaves a `tan-setools-*` directory in the system temp directory; delete
it by hand. On POSIX the signing keys inside it are a symlink into your install; on
Windows without symlink privilege tan falls back to COPYING them, so there the
leftover holds a copy of the keys -- remove it.

## What a Flow D write reports, and what it proves (tan-cli#1321)

`verifybin` compares the image against J-Link's flash **cache**, not the chip, so
the JSON output says `cache-verified`, never a bare "verified", and the message says "J-Link
compared the data with its own copy, not with the chip". When the compare in a new session is
good, which is the usual case, that one did compare with the chip: the value is
`readback-verified`, and the message says so instead (tan-cli#1712). When the write failed, or tan
read other data after it, the value is `not-verified`, with `--raw` too. The entry's `jlink` block
carries the evidence: `dpidr` (the SW-DP ID the write transcript read, else the
read-only preflight's, with `dpidrSource`), `transcriptPath` (a file under
`<build>/flash-logs/` with the Commander script and both streams) and
`transcriptTail`, `verification`, and `reset` / `resetFailures`. After every good write without
`--no-reset`, the boot check follows: a read-only, non-halting session. It answers which program
runs (see below) and, when the transcript contains `Failed to halt CPU`, `CPU is not halted`,
`Reset: Failed` or `CPU may have not been reset`, whether the reset took. It reads DHCSR for that: only `S_RESET_ST` set with `S_HALT` and `S_LOCKUP` clear (and no `Reset:`
or halt trouble in that session) proves the reset took (`jlink.resetConfirmedBy:
"dhcsr"`, no issue code). J-Link's own reads usually clear it, and `DWT_PCSR` (0xE000101C) PC samples inside the flashed image's range
(the PF_X LOAD segments of the app ELF; `0xFFFFFFFF` and `0x00000000` are no sample, any sample outside vetoes) do **not**
substitute: an image previously linked at the same slot0 address covers the same range and produces the same samples
(tan-cli#1537). They only set `jlink.coreRunning` (and `bootProbe.pcsrInImageRange`); `jlink.reset` stays `unconfirmed`, and
`new-image-running` / `resetConfirmedBy: "pcsr"` are no longer emitted. What does confirm a boot (tan-cli#1539, `jlink.reset: "booted"`, `jlink.resetConfirmedBy:
"uptime"`): the same non-halting probe session also reads the kernel tick counter `curr_tick` (a `uint64_t`) four times,
600 ms apart, at the address the ELF being flashed (`<artefact>.elf`) gives it -- never a hardcoded one, and only inside a RAM
LOAD segment in the slice core's own DTCM / E8 SRAM0, never HP ITCM `0x50000000`. The tick rate is the ELF's
`CONFIG_SYS_CLOCK_TICKS_PER_SEC` symbol, else the `.config` beside it. tan takes a monotonic timestamp when the write session
ends and another when the probe ends; the counter must rise across the reads and its last value, as seconds, must not exceed
the time elapsed between those two timestamps plus 1 s of slack (the reset tail runs inside the write session, so the image
boots just before the first timestamp). That proves the running image booted after the write ended (SysTick freezes while the core is halted for the write, so
an image already running resumes with its pre-write uptime and passes only if that was under the 1 s slack); it does **not** prove the SE PIN reset took, so the value is
`booted`, not `pin-reset`, and the message says "the program started after the write". `resetFailures` still lists
"Failed to halt CPU" and "Reset: Failed" then: J-Link prints them after nearly every good flash of this module, because it cannot
halt the core after the reset. `bootProbe.uptime` records `symbol`, `address`,
`ticks` (hex strings), `ticksPerSec` and `elapsedSinceWriteSeconds`. A counter that is flat (halted or gated), larger than the
elapsed time, or all-ones, a missing / duplicated / unreadable symbol, or an unknown tick rate keeps `unconfirmed`, with no new
failure. A sleeping app whose timer fires less often than the 1.8 s read window stays `unconfirmed`. `S_RETIRE_ST` / `S_SLEEP` alone clear on read and are also
the old image idling, so they only set `jlink.coreRunning` ("core running, reset not
proven"). Otherwise the message says "J-Link sent the pin reset but could not reach the core afterwards; this is usual on this module", and `flash.jlink-reset-unconfirmed` (info) appears.

**A program that crashes after the boot check.** The boot check reads DHCSR at its start and again at
its end (`bootProbe.dhcsrEnd`), and tan also looks at the values of the read-back sessions after it. If
one of the later values has `S_LOCKUP`, the program has crashed, also when the next ones do not have
it: a core in lockup can restart by itself (`jlink.coreState: "locked-up"`, and `coreRunning` is
`false`). `S_LOCKUP` only in the first value can be the previous program, because the reset that tan sent
can take effect after that read. So it counts only when the core was reset once more after it. When the new program is complete
in the flash, the warning `flash.program-crashed` says so too, but not when the previous program runs
(`flash.previous-program-running`, below). If a later value of one session has
`S_RESET_ST`, the core was reset again, because a read clears that bit (`"reset-again"`): the program
may keep restarting, or it wakes from a deep sleep. The state is the same when the new program runs and
its tick counter fell two times or more in the boot check (`bootProbe.uptime.restarted`). One fall can
come from the reset that tan sent. `coreRunning` stays as it was then. In both cases
`resetNote` and the message say it. `reset` and the exit code do not change.

**Which program runs (tan-cli#1730).** A tick counter that has just started, or `S_RESET_ST`, does not say which program was
started. So the same session also reads VTOR (`0xE000ED08`), the address of the vector table in use, without a halt. tan compares
it with the vector table in the new ELF (`_vector_table` and the usual names of other startup files), and the PC samples with
the program's memory. `jlink.runningProgram` has the result:

- `new`: VTOR is the vector table of the new program, or the PC samples are all in its code. `booted` needs this.
- `other`: VTOR or all PC samples belong to another program. The write is still good and the exit code stays 0, `jlink.reset` is
  `unconfirmed`, and the warning `flash.previous-program-running` says: "The new program is in the flash, but the previous program is
  still running. Switch the board's power off and on to start the new one." When tan could not compare the new program with the
  chip, it gives no such advice. When another entry of the run failed or was not started, it advises it only for after a later
  flash without an error.
- `unknown`: no ELF, no answer, a sleeping program that moved its vector table to RAM, MCUboot itself as the new program (it
  starts another one), or evidence that does not agree.

VTOR cannot tell two programs at the same address apart. There, the compare with the chip shows that the new one is in the flash, and the
tick counter shows the restart. A boot loader other than MCUboot that starts a program from another place looks like `other`. tan checks
this also when J-Link reports no problem with the reset; then `unknown` changes nothing and `jlink.reset` stays `pin-reset`.

Measured on the M55-HE core of an E1M-AEN803 with J-Link V10.16: a program that runs in MRAM at `0x80250000` was replaced by one that
the boot list copies to the ITCM. After every pin reset the old program ran again, although the ITCM already had the new one. After the
power was switched off and on, the new one ran in 10 of 10 cases. The other changes that were measured started the new program right after
the pin reset: from the ITCM to `0x80250000`, from `0x80250000` to the same address, and from there to another MRAM address. The reason inside the chip is not
known, and other cores and modules were not measured.

`--readback` (Flow D) reads every written region back **inside the write session**: connect, `h`,
`loadbin`, `verifybin`, `h`, `savebin` per region, then the reset/run tail and a single `exit`
(tan-cli#1458: J-Link's `exit` resumes the core even after `h`, so a separate read-back session let
the app run on stale state first, and the chip is read before the new image can boot and put the
debug domain to sleep). Same probe-selection guard as the write; sha256 compared with the source
files. A match is reported as `jlink.verification: "insession-readback"` (`jlink.readbackMode:
"in-session"`), **not** `readback-verified`: J-Link may serve an in-session read from its flash
cache.

**The compare in a new session** runs after every good Flow D write, also without `--readback`. It
reads all written sectors and writes and resets nothing. It does not halt the core either, except for
the second read below. It reads DHCSR before and after
the sectors: without an answer to both, the data does not count. A match gives
`readback-verified` (`jlink.freshReadback.state: "verified"`). With other data, the value is
`not-verified`. Otherwise it stays `cache-verified` (`insession-readback` with `--readback`).
`jlink.freshReadback.state` says why:

- `unreachable`: the new session could not read the board, or it did not finish (`reason`). J-Link
  reported a good write, but tan could not check the chip. A sleeping program can cause it, so this
  alone is no reason to flash again. Info issue `flash.readback-fresh-unconfirmed`. When J-Link read
  only a part, tan compares that part. Other data there is never `unreachable`: tan halts the core and
  reads again, and without a good read then, it is `unconfirmed` (below).
- `differs`: the new session read other data in an image, or data beside the images is 0xFF now
  (`beside.erased`): J-Link may have erased it, or the new program has formatted its own storage.
  The entry fails with `flash.readback-mismatch`. With `--no-reset`, the
  previous program may also have run and changed the memory. Keep the board switched on and do what
  the message says.
- `unconfirmed`: a read found other data, and tan could not halt the core to read again (see
  below). Unproven is not good: the entry fails with
  `flash.readback-failed`, no further entry starts, and the saved data stays `open`. When only the
  halt failed (`haltedRead.haltFailed`), the message says that tan could not check the chip: J-Link
  reported a good write, and a read without a halt can be wrong.
- `beside.changed` is no state of its own: bytes beside the images have other values than before,
  but are not erased. A running program can change its own data, so it is the warning
  `flash.neighbour-changed`, with the count, the first address and the folder with the old data. That
  folder is one of the last 10 `done` ones, so copy it if you need it.
- `not-read`: tan did not start the new session, because the boot check before it did not finish
  and J-Link may still be running. `flash.jlink-reset-unconfirmed` says so.

**A second read with the core halted.** A read without a halt can be wrong. This was measured on the
M55-HE of an E1M-AEN803 with J-Link V10.16: while the core was in lockup (DHCSR `0x02190001`), a full
dump had 674 wrong words, all read as 0. Dumps with the core halted were right; `h` works in lockup
and does not reset. So when the first read finds other data (also `beside.changed`), or shows a core
in lockup, tan halts the core, reads again, and lets the core run on. There is no reset, and only this
second result counts. `freshReadback.haltedRead` (`failedWrite.haltedRead` after a failed write,
`jlink.haltedRead` with `--raw --readback`) says why (`because`: `difference` or `lockup`), whether
the core was `halted`, and has the transcript of the first read. A program that matches at once is
never halted. A core that locks up right after every reset can be halted only now and then (measured:
DHCSR changed between `0x03190001` and `0x03110001`). So when only the halt failed, tan runs the
halted read again, up to 3 times in total (`haltedRead.tries`), each time in a new session. Each
repeat is in `jlink.sessionRetries` with its `reason`, and `flash.session-retried` says so. A halted
read that found other data is not repeated.
If the core cannot be halted, `haltedRead.unconfirmed` has the addresses with other data.
After a good write that is `unconfirmed` as above, and with `--raw --readback` it is
`flash.readback-failed` too. When no read found other data and there was only a core in lockup, it is
`unreachable` after a good write, and the entry stays `ok`. `flash.readback-fresh-unconfirmed` is then a
warning: the program that runs has crashed. When one of the reads was complete and found the new data,
this is no reason to flash again. When no read was complete, a bad write can be the cause: run the
same command again, and if the program still crashes, check the program. `haltedRead.leftHalted`
is `true` when the second read ended before it let the core run on; the message then says that the
core may still be halted.

A full-length difference in the in-session read is `flash.readback-mismatch`: the board may hold an
incomplete program, so keep it switched on and flash again. A read that cannot read
the chip is `flash.readback-failed` ("target unreachable (low-power?)"), never a mismatch that
advises a re-flash. A session that dies in the halt/read steps is reported as the entry failure,
`jlink.verifybin` has the number of `verifybin`s that `passed` and were `expected`, and tan reads the board as after any failed write (see
"After a failed write" above). `--raw --readback` and the no-tail
fallback use a fresh session without a reset. With `--no-reset` the wording says "after a halt; no
reset command was sent", never "before the reset".

**On an Ensemble E8, `--no-reset` leaves the other Cortex-M55 halted** (tan-cli#1825): restart the board with
`tan reset`, or switch its power off and on. See
"[The other Cortex-M55 during a write](#the-other-cortex-m55-during-a-write)".

`--no-reset` (tan-cli#1445) sends **no** reset/run commands: the session ends after the
write, `verifybin` and (with `--readback`) the in-session read-back, at `exit`, so tan does
not start the new image and you can attach a console first. The honest limit: J-Link's `exit`
has been seen to resume the core on its own (bench, tan-cli#1458) and the board is not held in
reset, so this means "no reset command is sent", not "the core is stopped". The core was halted,
not reset, for the write, and it runs on from there over the rewritten MRAM. So the new program
may already run, or a mix of the old and the new one.
The envelope says
`jlink.reset: "not-sent"` with a `resetNote`, and the message says so. No boot probe runs (there
is no reset to confirm). When tan has compared the data with the chip, it says to switch the board's
power off and on to start the new program: a reset can start the previous one again (tan-cli#1730). Holding nRESET across `exit` (J-Link
`r0`) was considered and is not implemented: its behaviour could not be verified, an nRESET pulse
does not wake an Alif E8 that is in a correctly configured STOP, and a board left in reset until
`tan reset` or a power cycle is a worse default. Not valid with `--ram` or `--raw`: tan sends no
reset command there anyway.

### `--raw <file>@<addr>`: byte-exact sector restore

`tan flash --core <id> --raw he_slot0.bin@0x80010000 --raw atoc.bin@0x8057C000
--confirm [--readback]` writes the bytes of `tan probe dump` or J-Link `savebin` files exactly as they are
in the file. The file must be right: a J-Link `savebin` of a core in lockup, or of one that restarts all the
time, can have single words that wrongly read as 0. `tan probe dump` refuses such a read, see
[below](#tan-probe-read-only-j-link-identity-and-memory-read-tan-cli1406). One slice's J-Link
part profile and the Flow D probe guard, `loadbin ..., noreset` + `verifybin` per blob, **no
reset**, no signing. The halt is proven as for Flow D, and a failed write is read back the same way
(tan-cli#1712). Every address is an explicit `0x` literal, 16 KiB
sector-aligned; every blob a whole number of sectors; all inside the SKU's MRAM
and non-overlapping, or `flash.raw-invalid` (previews included). A value that starts with
`-` (`--raw --help`) is a usage error, exit 2; write `./-name.bin@0x...` for such a file
name. From the project tan takes only the board: SKU, J-Link device and expected chip ID. The
project's image is not used, so a project with `diagnostics.link: itcm` works too (tan-cli#1719).
tan derives no
address, so an ATOC/STOC is only written where you name it. A real write needs the
CLI `--confirm` (never a manifest's `flash_args.confirm`) and a provably held bench
reservation (`flash.raw-reservation-required` otherwise, failing closed):
`TAN_LEASE_NONCE` set to the nonce in your own `~/.cache/alplab-leases/<place>.lease`
(tan-cli#1457: labgrid's holder is `<host>/<user>` for every session of a user, so the
holder alone cannot tell sessions apart; acquire with
`eval "$(scripts/bench/tan-lease.sh acquire <place>)"`, release with
`scripts/bench/tan-lease.sh release <place>`; a flow that must keep the place reserved
throughout starts with `eval "$(scripts/bench/tan-lease.sh hold <place>)"` and later
leases it without a release with `eval "$(scripts/bench/tan-lease.sh acquire --adopt <place>)"`,
which needs this shell's `TAN_HOLD_NONCE` -- a plain `labgrid-client acquire` hold can
never be adopted; releasing an adopted lease leaves the hold, and a second `release`
releases the place -- tan-cli#1646, see `docs/reset.md`);
the lease also records the place's labgrid `changed:` timestamp (updated on every acquire/release) and
the gate refuses a lease whose value no longer matches, so a lease left over from an earlier
acquisition is stale; `--raw` is unsupported where POSIX `pwd`/`grp`/uid are missing (Windows);
`JLINK_RUN_PLACE` set; the J-Link program tan runs resolves to the wrapper named by
an absolute `TAN_JLINK_WRAPPER` (outside the cwd, not world-writable; a marker string
inside some `JLinkExe` on `PATH` is not consulted); and `labgrid-client` (absolute,
`TAN_LABGRID_CLIENT` or a fixed directory list, never a `PATH` search) reports this
host/user (real-uid account) as the single `acquired:` holder, with the leased place's `swd` USB path equal to the selected probe's (`--probe-usb-path`). The wrapper and `labgrid-client` must be owned by root or you and not writable by others or by a shared group, along the symlink's own chain and the resolved target's. This guards against accidental writes; it is
not a security boundary. The MRAM window is the SKU's own variant `mram_mb` at the SoC
document's `soc_flash_base`; a SKU that does not resolve is refused. The envelope's
`raw.writes[]` carries each blob's absolute `path` (the file hashed and written), `sha256`, address and sector span;
`raw.resetCommands` is `false` (no reset command is sent, but the core is halted for the
write). Power-cycle the board afterwards to start it with the new contents.

## Two probes, one cloned serial: why `jlink_serial` is not always enough

On a bench carrying more than one J-Link, `flash_args.jlink_serial` picks a
probe by serial only — `JLinkExe` has no USB-port selector. Some OEM J-Link
probes ship with a **cloned serial number shared across more than one
physical unit**, in which case `jlink_serial` alone cannot tell two probes
apart, even when set: a wrong-board write is now possible even with a serial
pinned. `flash_args.expect_dpidr` (paired with `flash_args.jlink_device`) is
the check for this case — `tan` reads the ID before ever writing MRAM, without `connect`, and refuses
when it doesn't match. It cannot
tell two boards with the same ID apart. Set
both when your bench has more than one probe, or when a shared/cloned serial
is a possibility; do not rely on `jlink_serial` alone to disambiguate.
`--probe-serial` chooses the probe for one run. On Linux, `--probe-usb-path` chooses it by its USB
port, also when serials are cloned.

What tan says when this check stops a Flow D or `--raw` write:

- **"the connected chip reports the ID ..., but this build is for ..."**: a board answered, but
  another one. The project is for another board, or the selected probe is wired to another board.
- **"the board did not answer"**: J-Link printed `Cannot connect to target.`, or the ID
  `0xFFFFFFFF` or `0x00000000`, which no chip has. Check the power of the board and the debug cable.
- **"The probe works, but the board has no power"**: J-Link measured no target voltage.
- **"Another program seems to use the J-Link probe"**, **"No J-Link probe was found"**, **"J-Link found
  the probe but could not open it"** and **"The J-Link probe is no longer on USB"**: the USB side. `tan
  probe`, `tan reset`, `tan doctor` and `tan flash --ram` use the same sentences. They also come from
  the check that halts the core, which is the first one in a build without `expect_dpidr`.
- **"Several J-Link probes are connected and tan cannot tell which one to use"**: tan lists them, with
  USB path and serial number, or only the serial numbers where tan cannot list USB devices (Windows,
  macOS), and never picks one.
- **"J-Link reported no chip ID"**: none of these lines. `jlink.idCheck.transcriptPath` in the JSON
  output names the file with J-Link's output.

`flash_args.expect_dpidr` must be a **full 32-bit SW-DP ID — 8 hex digits**
(an optional `0x`/`0X` prefix doesn't count towards the 8). `tan` refuses a
shorter value outright, at plan time (so it surfaces under `--dry-run`, not
only on a real write): a truncated ID like `0x2477`, or `0x477` — ARM's own
JEP106 designer field, shared by every ARM SW-DP — would otherwise match more
than one board and silently disarm the wrong-board guard (tan-cli#795).

### The unarmed-guard advisory, and which methods it covers

`flash_args.expect_dpidr` is **optional**. On an Ensemble E8 tan then uses the known ID. On another
chip a write with none set needs `--confirm` and proceeds unguarded. Since tan-cli#609 the `flash.dpidr-preflight-unarmed` warning covers
**every method `tan` itself composes a J-Link Commander session for** — today
Flow D (`alif_mram_jlink`) alone. The coverage is a table
(`DPIDR_GUARD_COVERAGE`) pinned to the backend registry by a gate, so a new
backend has to declare which side it is on instead of inheriting silence.

It reached only the (now-removed) `swd_probe` backend before #609, and that
was measured, not theoretical: a real AEN MRAM write through `tan flash` on
2026-08-10 emitted `ISSUES = []` — no wrong-board guard and no signal that
there was none — on a bench where one J-Link serial is cloned across two
probes.

`tan flash --ram` does not raise it for a board with an Alif Ensemble E8: for this part tan expects
the known SW-DP ID `0x4C013477` by itself (tan-cli#1693). The ID was measured on the E8 only. For a
part without a known ID tan would read it, compare it with nothing and give this warning; today `--ram`
is refused for every such part (`flash.ram-port-unproven`, tan-cli#1753).

What each other path emits:

- **Flow D (`alif_mram_jlink`)** — raises the warning. The remedy names BOTH
  keys, because Flow D pairs `expect_dpidr` with `flash_args.jlink_device`
  (the live-core attach profile, *not* `jlink_flash_device`).
- **Every other method** (`zephyr_west_flash`, `baremetal_cmake_flash`,
  `yocto_wic*`, `xspi_flashwriter`) — raises nothing, because `tan` composes no
  probe session there for `expect_dpidr` to arm. That is not a safety claim
  about those methods; `west flash`'s own runner, for one, may well drive a
  J-Link, and `tan` has no view into how it selects a probe. With the `jlink`
  runner tan says so (`flash.west-jlink-unchecked`).

### `ALP_FLASH_REQUIRE_DPIDR=1` — making an unarmed write refuse

An unattended bench reads no warnings, and the openocd/pyocd arm emits none to
read, so `tan flash` also honours an env switch: with
**`ALP_FLASH_REQUIRE_DPIDR=1`** exported, a real write whose DPIDR preflight
would not run **fails the entry before anything is spawned**
(`flash.entry-failed`) instead of proceeding. Unset — the default — nothing
changes.

Its scope is the same table as the advisory (tan-cli#609): Flow D today. It was
`swd_probe`-only when tan-cli#589 shipped it (that backend was removed by
tan-cli#732), which left the AEN MRAM path — the genuine *customer* flash path
of the two — outside both
halves of the guard. On Flow D the refusal fires ahead of the SETOOLS
auto-sign, not merely ahead of the write (tan-cli#512 measured a wrong-board
abort that correctly left slot0 byte-identical but had already mutated the
SETOOLS install; since tan-cli#1325 the sign no longer touches the install at
all, and the ordering is kept as defence in depth).

The policy belongs to the host, not to the manifest. Export it on a factory or
bench machine, where a wrong-board write is expensive and nobody is watching;
leave it unset on a customer machine, where a bricked-bridge recovery must not
be blocked by a metadata field alp-sdk has not populated yet. It is read as the
exact string `1`, the same as `ALP_FLASH_FORCE`.

Two things it does **not** do: it does not apply to `--dry-run` (a preview
writes nothing), and it does not make `expect_dpidr` mandatory in metadata.
alp-sdk gives a SW-DP ID for the Ensemble E8 only, and `tan` is forbidden from
deriving one — for a chip without it, exporting this variable
refuses these writes rather than guarding them.

## `--atoc-unqueryable` — a Flow D write replaces the *whole* ATOC

A Flow D write does not add an entry to the ATOC (the boot list). It `loadbin`s a new ATOC over
the old one, **replacing the entire table**. So every boot entry already in MRAM that your new
ATOC does not name (Linux on the A32 cores, an HP-core app, a boot loader) no longer starts. The
Secure Enclave still reports `[SES] ATOC ok`, because the table it was handed is valid.

**On the Ensemble E8 (E1M-AEN80x), tan asks only when something can be lost** (tan-cli#1712). After
the signing it reads the list from the board and compares it with the new one
([how](#the-boot-list-in-memory-tan-cli1696)):

| What tan finds | At a terminal | Without one, or with `--format json`, `--ci` or `--non-interactive` |
|---|---|---|
| Every other program still starts, also when a new build of the program that you flash gets another address or other start flags | the flash goes on, without a question | the same |
| A program would no longer start, or this flash overwrites it | one question | stops, exit code 1, nothing written |
| The list is damaged, blank, unreadable, or tan cannot judge an entry | one question | the same |

The question names what is lost:

```text
m55_hp: After this flash the board no longer starts m55_he.
Nothing was written for this entry yet. Continue? Type yes. Anything else, or no answer in 120 seconds, stops:
```

- **Only `yes` goes on.** Everything else, no answer in 120 seconds, and Ctrl-C write nothing. A stop is
  `flash.atoc-replacement-unacknowledged`, and no other entry of the run starts.
- **Keep the board switched on when tan cannot read its list.** With a damaged or empty list, the M55
  cores normally stay off after a power cycle, and tan cannot reach the board.
- **After a typed `yes`** tan checks the chip ID again, and halts the core once more to read the list
  and the data beside the programs. If the list is not the same any more, tan writes nothing and stops
  with `flash.old-data-changed`. The answer counts for that list and for one flash. When the write
  finds changed data and tan tries a second time, it does not ask again: it goes on when the list is
  still the same, and stops otherwise.
- **`--confirm` is not needed, and does not answer the question.** See
  [When a Flow D write needs `--confirm`](#when-a-flow-d-write-needs---confirm-tan-cli1712).
- **`--dry-run` starts no J-Link,** so it cannot say what would be lost. It says that the real run reads
  the list first.
- **After an interrupted flash there can be two questions.** This one is about programs that no longer
  start, and `--old-data` is about lost data that tan can put back. No answer covers the other one.
  This question comes first, and a "no" stops the run before the other.

**On every other chip,** tan has not measured the sector size and the halted read. There a real
write still needs the flag, whatever the list says, and tan refuses without it before it signs or
starts J-Link. tan takes the chip from `hw_info.silicon` in the manifest or from the alp-sdk metadata
of the module; one that it does not know counts as not measured.

**Exactly two spellings** say yes in advance. They never skip the read: tan goes on, and names the lost
programs in the warning `flash.programs-delisted`.

- **`--atoc-unqueryable`** on `tan flash` (and on `tan run --flash`);
- **`flash_args.atoc_unqueryable: true`** in `build/system-manifest.yaml` — for
  `tan flash`, which reads that file as it stands. It is **not** an option for
  `tan run --flash`: every such run regenerates `build/system-manifest.yaml`
  from the planner before flashing, and the planner composes `flash_args` from
  the keys it knows, so a hand-added acknowledgement is overwritten by the same
  command that then asks for it. On `tan run`, pass the flag.

This is the same guard alp-sdk#2025 put on the bench scripts themselves —
`scripts/bench/aen/flash-jlink.sh`, `flash-jlink-hp.sh` and
`flash-jlink-mramxip.sh` refuse with exit 8 without the identical flag.

Three properties worth knowing:

- **It is not `--confirm`, and never an alias for it.** `--confirm` means "yes,
  write"; this means "yes, I accept that other programs may no longer start".
  That includes an `ALP_FLASH_FORCE=1` bench, deliberately.
- **There is no environment variable, on purpose.** Unlike `ALP_FLASH_FORCE`
  and `ALP_FLASH_REQUIRE_DPIDR`, which are properties of the *host*, this is a
  statement about *this* write's ATOC. An env var would be exported once into a
  shell profile or a CI job and then acknowledge every future write, including
  the unattended ones — which is exactly what alp-sdk#2025's own header warns
  against when it says the Flow D flag must never be merged or aliased with
  Flow A's `--replace-atoc`.
- **Previews still preview.** The refusal fires only where the write would
  really proceed. `tan flash --dry-run` reports what it would do, and its message
  states the whole-ATOC replacement.

A present-but-null or non-boolean `flash_args.atoc_unqueryable` is refused at
plan time — under `--dry-run`, and before any SETOOLS spawn — rather than read
as an absent key, so a mistyped acknowledgement is never quietly the same as no
acknowledgement.

On a chip that was not measured, the refusal fires ahead of the SETOOLS auto-sign
(same placement, and same reason, as the wrong-board refusal above: `app-gen-toc`
writes into your SETOOLS install), and after the `ALP_FLASH_REQUIRE_DPIDR` gate —
writing the right table to the wrong board is the worse of the two failures. On the
Ensemble E8 the question comes after the signing, because tan compares the list on
the board with the new package.

### The boot list in memory (tan-cli#1696)

[`tan probe boot-list`](#tan-probe-boot-list-which-programs-a-board-starts-tan-cli1696)
reads the list from a board and shows it. **`tan flash` (Flow D) reads it too,** and on the Ensemble
E8 it asks when the write can cost a program (above). On other chips it only reports the result. The code
decodes the list from memory bytes (`tan/core/atoc_table.py`) and decides whether a write would
lose a program (`tan/core/atoc_decision.py`).

**How `tan flash` reads it** (`tan/commands/flash_boot_list.py`):

- **In the halt check before the write,** while the core is halted, after the chip ID and the
  signing. The check reads the sectors of the `atoc` row besides the ones that the write needs:
  normally one more `savebin` of 16 KiB and no more session. These sectors come last, and DHCSR is
  read before and after them.
- **One more halted session** reads the rest of a package that starts below that row. One more reads
  the whole list again when the first read gave no good list, also a blank one. It is a new J-Link
  process, because a second read in the same one is answered from J-Link's cache. The repeat is in
  `jlink.sessionRetries` (`the first read gave no good boot list`), and `flash.session-retried`
  says so. `jlink.bootListReads` has the ranges and the transcript of every such session.
- **Two bad reads:** with the same bytes, the state is what they say, for example `damaged`. With
  different bytes it is `unreadable`.
- **Memory that no entry names** (`unnamed`, below) is read when it is the only reason to ask. When
  all of it is `0x00`, the reason is dropped. The same session reads one sector of the list again;
  if that differs, its zeros prove nothing.
- **At most 4 s:** all these extra sessions of a flash together read no more than fits into 4 s at
  `jlink_speed`, about 1.9 MiB at 4000 kHz. What does not fit is not read: a list is then
  `unreadable`, and the reason to ask about unnamed memory stays.
- **The old data comes after them.** After an extra session tan runs the halt check once more and
  reads the data beside the images again. So another program has no more time than before to change
  it between this read and the write. When now only the halt fails, three times, the flash goes on
  with the data of the first check, and `jlink.haltCheck.failedAgain` has `tries` and
  `transcriptPath`. The write session halts the core itself and compares that data before it writes.
  Only J-Link V10.16 is known to stop there after a failed halt, so with any other version tan
  writes nothing. When the data read again is part of the list and is not the same as before, the
  list is `unreadable`, and tan asks.
- **No extra session in the second round.** When the old data or the list had changed all the same,
  tan reads both again (`jlink.oldDataRetry`), with all sectors of the list from the first round. Only
  this read counts, and nothing of the first result stays. So tan asks when the list is not good
  there, when its package starts below these sectors, or when tan would have to read more to know that
  memory that no entry names is blank.

**A read of the list that fails is a reason to ask, and no failure of its own.** When it fails in the
halt check, or the core leaves the halt during it, the halt check runs once more without the list,
and only that one counts. This is not so when J-Link itself crashes there: that can reset the board, so
the flash stops before the write, and the same command can be run again. `jlink.sessionRetries` says
`the read of the boot list failed`. These can stop a flash, each before anything is written:

- The halt check itself, with the same rules as before: the core does not halt, or J-Link does not
  read the data beside the images. For the check after an extra session, see "The old data comes after
  them" above.
- It is not proven that the J-Link of a session has ended. A write would be a second J-Link.
- The probe is gone or does not come back after a J-Link that crashed, or another probe answers.
- Another chip answers in the halt check or in an extra session than in the wrong-board check, or the
  halt check reads no chip ID (`flash.entry-failed`). Without `expect_dpidr`, the first ID of the run
  through this probe counts.
- A program that a crashed J-Link of this run has left still runs (`flash.jlink-still-running`).

More sessions mean more chances for the last four. Between two sessions the program on the board, and
so its watchdog, can run again for a short time.

**The write session compares the list again before it writes** (tan-cli#1712), as it does with the data
beside the images; "The data beside the images" above says what follows when it differs. This needs no
more J-Link sessions.

- **All sectors that tan read are compared,** also those of a package that starts below the `atoc`
  row. For a sector that was read more than one time, the last read counts.
- **It does not matter what the bytes mean.** A damaged or blank list is compared too: when the board
  has other bytes, tan decided about something else. So one wrong read that tan does not notice costs
  a second round, and when it happens in both rounds the flash stops with `flash.old-data-changed`.
- **Two reads with different bytes are not compared,** when the second one gave no good list either.
  Nobody knows then what the board has, and the check could stop the flash of a board that did not
  change. tan asks in that case. Sectors that the write also keeps data from are compared as always. If
  there is a second round, its only read of the list is compared only when the list is good.
- **Without bytes there is nothing to compare:** the metadata does not say where the list is, or J-Link
  did not read all of it. Then the flash goes on without this check, and only the data beside the
  images is compared.

`entries[].bootList` has the fields of `data.bootList` of `tan probe boot-list`, and `decision`:
`verdict` (`nothing-lost` or `ask`), `because` (`lost`, `not-readable`, `not-judged` or `null`),
`lost`, `overwritten`, `notJudged`, `replaced` (`old`, `new`), `unnamed` (`address`, `end`),
`sentence`, and for the question `question` (what tan asked, or would ask), `answer` (`yes`, `no` or
`null`) and `answerFrom` (`flag`, `manifest`, `terminal` or `null`). These three are `null` when there
was no question. `region` is `null` when the metadata does not say where the list is. The state
`not-read`, with `decision: null`, means that the run stopped before the read. A dry run starts no
J-Link, so it always has it. In text mode tan says one time what is or can be lost: in the question,
in the refusal, or in a line at the end. With nothing lost it prints nothing.

For a package that you supply, tan compares its content with its `app-package-map.txt`:
`flash_args.atoc_map`, or the file with that name beside the package. Without one the result is
never `nothing-lost`.

There is no vendor specification of the layout in our repositories. All of this was
**observed**, in packages signed by `app-gen-toc` SE_FW_1.110.00 with one setting
changed at a time, and in memory dumps. All values are little-endian, except the modulus of
a certificate.

| Where | Content |
|---|---|
| last 16 bytes of the region | CRC-32 of the header and all entries, header address, package start, package size |
| header, 0x20 bytes | `OEMTOC01`; +0x8 entry size (low half, 0x20) and entry count (high half); +0xC always `0x00020020`, meaning unknown; +0x10 text that looks like a part number |
| entry, 0x20 bytes each | +0x0 address of its certificates, +0x4 size, +0x8 type (3 `DEVICE`, 4 program), +0xC flags, +0x10 version (one word: major in the top byte, then minor, patch and 0; the bytes `00 00 05 00` are 0.5.0), +0x14 name, 8 characters, +0x1C zero |
| certificates, one chain per entry | signed SHA-256 of the stored program, load address, size as decimal digits, encrypted yes/no; then, unsigned, the image address + `0x10000000` and the size |

A name longer than 8 characters is cut: `MCUBOOT-HE` is stored as `MCUBOOT-`.
A package can start below the `atoc` row of the metadata.

The flags word:

| Bits | Meaning |
|---|---|
| 0-3 | core: 0 `A32_0`, 1 `A32_1`, 2 `M55_HP`, 3 `M55_HE`. `0xF` names no core: it is on `DEVICE`, and `app-gen-toc` also writes it for `A32_2` and `A32_3` |
| `0x10` `0x20` `0x40` `0x80` `0x100` | `compress`, `load`, `boot`, `encrypt`, `deferred` |

Reading gives one of five states: `ok`, `empty` (the whole `atoc` region is blank and
there is no signature in the bytes read), `damaged`, `unknown-format` or `unreadable`.
A value tan has not seen, or more than 32 entries, is `unknown-format`.

An entry has key certificates (`ckBS`; two or none were seen) and then one content
certificate (`ccBS`). Each one has a 16-byte header, an RSA-3072 modulus (384 bytes,
big-endian), 20 bytes that belong to the key, its own fields, and a signature over all of that
(384 bytes, little-endian; RSASSA-PSS, SHA-256, 32 bytes of salt, exponent 65537). A key
certificate ends with the SHA-256 of the next certificate's modulus and 20 bytes. The
structure and the scheme are those of Arm's CryptoCell-312 code in Trusted Firmware-M
(`lib/ext/cryptocell-312-runtime/codesafe/src/secure_boot_debug`). The header values, the sizes
and the byte orders are derived from packages made with SETOOLS SE_FW_1.110.00.

`tan probe boot-list` and `tan flash` check the checksum of the list, the SHA-256 of stored programs
and the signatures (`tan/core/atoc_signature.py`).
Both find damage, not forgery: only the secure enclave knows which key it accepts.

The decision is `nothing-lost` or `ask`. With `ask` it says why: programs are `lost`, the
board's list is `not-readable`, or tan cannot tell (`not-judged`). It names every lost entry,
every entry whose stored bytes the write erases, and every entry that tan cannot judge.

An entry of the board's list is kept in two cases:

- **It is identical in the new list**, and its stored bytes stay the same: name, core, flags,
  version, address, load address, signed hash and key certificates. Then it can have any name,
  and it can be compressed or encrypted. One more rule for a boot loader is below.
- **This run writes it again** as it was signed, with the same name, core and key certificates.
  Its address and start flags may change: tan asks only about other programs, not about the one
  that you flash. It still asks when the board's list has a second entry with that name or on that
  core. It also asks when a program with the same signed hash is to run at another address, in MRAM
  or in RAM: it was not built again for that address, so tan cannot tell whether it runs there.
  tan does this only for the names that tan or the alp-sdk bench scripts give to a single program
  (`m55_he`, `m55_hp`, `ALP-HE`, `ALP-HP`, `HP-APP`), not for names such as `MCUBOOT-` or
  `BOOTLOAD`, and not for a compressed, encrypted or deferred program. `ALP-HE` may become `m55_he`, and `ALP-HP` `m55_hp`, at the start of that core's slot.

A program in the package that is copied to RAM before it starts may move inside the package,
because its address in RAM stays the same. `DEVICE` may move there too, but its content must
stay the same, and that content must have its signed hash.

These always lead to `ask`:

- The board's list cannot be read or reads as blank: a failed read can look the same as an
  empty board.
- A `DEVICE` entry is missing, different, or new on the board.
- A new or changed entry has a name that occurs twice, is a second program on its core, or is
  copied to RAM over another program. A compressed program in RAM has an unknown size, so
  nothing new may be copied to RAM beside it.
- The kept entries are in another order than before.
- tan reads other names, addresses or another size from the new package than its own
  `app-package-map.txt` states, or the two lists are made for different parts.
- A certificate in the new package is damaged. The checksum of the list does not cover them.
- The write does not contain the package, does not contain a new or changed program as it was
  signed, contains something that the new list does not name, or goes outside the MRAM.

Where the 16 KiB sector size is measured (Ensemble E8), an entry counts as erased when the
write covers one of its bytes, because `tan flash` keeps the data beside a new program. That
is proven on the E8 only. On other chips J-Link may erase more. There, every entry in a 16 KiB
sector that the write touches counts as erased, and tan asks about every other kept program
outside the package that the run does not write again. It also always asks when the board's
list has a name that tan does not know, such as `MCUBOOT-` or Linux.

**A boot loader can start a program that no list entry names.** When an entry stays that tan
does not know (`MCUBOOT-`, Linux, any unknown name), tan asks if the write covers memory that
the board's list does not name. The bytes of each old entry up to the end of its last 16 KiB
sector, the old package from the start of its first sector, and the `atoc` row count as named.
On the E8, when this is the only reason to ask, the result gives the ranges (`unnamed`): the
whole 16 KiB sectors around these bytes, without the named parts. If ALL of these ranges are
blank, no program was found there. That is no proof that none is there.

tan does not see these losses:

- A program that no entry names has a blank area of a whole sector, and the write covers only
  that area.
- A program that no entry names starts in the last sector of a named program, and that program
  grows over it. Or it starts in the first sector of the old package, below the package, and
  the package grows over it.
- A program with a known name, such as `m55_he`, itself starts a program that no entry names,
  for example on the other core, and the write covers that one. tan never asks about memory
  that no entry names when all kept entries have known names.

On the E8, `tan flash` keeps bytes that no entry names in sectors that it covers only partly.
In sectors that it covers completely they are lost. On other chips it does the same, but there
it is not proven that the bytes beside a new program stay.

The region comes from the SoM metadata (`memory_map` rows `atoc` and `mram_main`,
`tan/core/atoc_region.py`). Both rows and the new package must end at the same address.

To check the decoder against your own files, set `TAN_ATOC_DUMPS` to a folder with
packages or full MRAM dumps and `TAN_ATOC_END` to the end address of the MRAM, then run
`python -m pytest tests/core/test_atoc_real_dumps.py -s` in `python/`.

### Flow A: the `alif_flash` runner checks first — `--replace-atoc`

This is a **Flow D** guard, and only a Flow D guard. A slice that stays on
`zephyr_west_flash` — no `jlink_flash_device` on its `flash_args`, so `west
flash` picks the board.cmake default `alif_flash` runner and burns the ATOC
over the SE-UART (Flow A) — replaces the whole ATOC too, but it is guarded
differently, because that runner *can* ask the part what is resident first.
Every published Ensemble variant in alp-sdk metadata carries
`debug.jlink_flash_device`, so a planner-emitted AEN manifest dispatches Flow
D; Flow A is what a hand-written or legacy manifest reaches.

Since alp-sdk#2262, the `alif_flash` runner reads the resident ATOC back over
the SE-UART (`maintenance -opt getbanner`, then `-opt gettoc`) before it
burns, and refuses when a resident entry outside this build's own
`ALP-HE`/`ALP-HP` section would be silently delisted, or when that read could
not be verified. It records its verdict in
`<build_dir>/alif_flash/atoc-guard.json` (schema
`alp-sdk.alif-flash-atoc-guard.v1`, alp-sdk `docs/aen-provisioning.md`
section 0.6). `tan flash` and `tan run --flash` read it after `west flash`:

- **`refused-foreign`** → `flash.atoc-guard-refused`, naming every resident
  entry the write would have delisted. Capture or restore them first, then
  re-run with **`--replace-atoc`** — or pass it only if losing them is
  intended. Two exceptions, where the message does *not* offer the flag:
  - the entry is the factory `MCUBOOT-` bootloader → the message points at
    alp-sdk's J-Link slot0 path (section 0.5, Option B): overriding deletes
    the bootloader and the module will not boot;
  - the entry is one **an earlier slice of the same run just wrote**
    (`ALP-HE` from `m55_he`, say) → the manifest cannot be Flow A-flashed one
    core after another, because each `alif_flash` write replaces the whole
    ATOC with only its own entry. The message points at alp-sdk's
    `scripts/bench/aen/flash-run-dualcore.sh <hp-build-dir> <he-build-dir>`,
    which burns one ATOC carrying both cores (HP-master shape; an HE-master
    ATOC is not scripted — see alp-sdk `docs/aen-bench-bringup.md`, "Flow A —
    Dual-core deferred-TOC boot").
- **`refused-unverified`** → `flash.atoc-guard-refused`, saying the read
  could not be verified. Check the SE-UART wiring and `SE_UART`, read the
  transcript the verdict names, confirm by hand what is resident, and only
  then reach for `--replace-atoc`. If the runner says the read succeeded but
  the table format was not recognised, file the transcript instead.
- On either refusal, west's runner-loading warnings (`The module for runner
  "rtsflash" could not be imported`, `WARNING: runners.alif_flash: ...`) are
  left out of the refusal's `West reported:` tail and reported verbatim as the
  warning `flash.runner-setup-warnings`. They describe this host's Python
  environment, not the write.
- **No verdict, or one tan cannot read** (missing, malformed, an unknown
  schema or status, or a status/`query_status`/`foreign` combination the
  runner does not produce) after a failure → the ordinary
  `flash.entry-failed`, with a note that the verdict could not be read. tan
  never reports a refusal the runner did not state.
- **No usable verdict after a *successful* write** →
  `flash.atoc-guard-unavailable`: the guard did not run for that write
  (most likely west loaded a different runner than the one tan checked), so
  the write is reported as unguarded, never silently as checked.

tan removes any verdict an earlier run left behind *before* it spawns `west
flash`: the runner clears it too, but only once west has loaded it, and a
`west flash` that fails before that would otherwise leave an old verdict
looking like this attempt's. A successful write says what the guard did
(`ATOC guard: clear`, or what `--replace-atoc` overrode); after a *failed*
write an override is reported as an override whose outcome is unknown, not
as a done deletion.

**`--replace-atoc` is not `--atoc-unqueryable`, and neither is ever accepted
in place of the other.** The Flow D flag acknowledges a write nothing can
check; this one overrides a check that ran. An operator on a no-SE-UART bench
passes the Flow D flag on every run, so a flag that answered both would
silence the one guard that can look first (alp-sdk#2025's header says the
same).

**One `--replace-atoc` reaches at most one write.** If it would be appended
to more than one entry of the run (two Flow A cores, say), the whole run is
refused before anything is written — previews included — with
`flash.replace-atoc-ambiguous`: the override given to accept losing what is
on the board now would otherwise also override the second core's guard into
delisting what the first core had just written. Narrow the run with `--core
CORE_ID` (or `--helper NAME`) and pass the flag there.

Where it applies, and what tan says when it does not:

- tan passes `--replace-atoc` to `west flash` only for a `zephyr_west_flash`
  slice whose runner is `alif_flash` — `flash_args.runner`, else the
  `flash-runner:` in the build's `zephyr/runners.yaml` — **and** whose
  runner has the guard. The runner checked is the one `west flash` will
  load: `scripts/west_commands/runners/alif_flash.py` under the alp-sdk
  module the build was configured with, as listed in the build's
  `zephyr_modules.txt`. Only when the build has no readable module list does
  tan fall back to the SDK it is bound to; every message names the file it
  read and why. `tan flash --dry-run` shows the flag in the planned argv.
- A relative `flash_args.build_dir` is anchored on the directory `west
  flash` runs in (the west workspace topdir when tan finds one), and the
  absolute path is what goes on the argv — so the argv, `runners.yaml`, the
  stale-verdict removal and the verdict read all name the tree west writes.
- A sysbuild `--build-dir` (one holding `domains.yaml`) with **one** domain
  is followed into that domain's build dir, where the runner runs and writes
  its verdict. With **more than one** domain the runner refuses the whole
  sysbuild before its guard runs (alp-sdk#2274) and writes no verdict; tan
  does not guess a domain, and says so if `--replace-atoc` was passed.
- Passed anywhere else — a Flow D slice, another backend, another runner, a
  multi-domain sysbuild, or a slice whose runner tan cannot learn (not built
  yet, no `flash_args.runner`) — it is not passed, and tan warns
  `flash.replace-atoc-not-applicable` rather than ignoring it.
- An `alif_flash` slice whose runner predates the guard (or whose build lists
  no alp-sdk module) warns `flash.atoc-guard-unavailable` on every run, flag
  or not: that write replaces the whole ATOC with nothing checking first. tan
  never passes the flag there — west would reject an argument the runner does
  not register.
- `tan run` without a flash (no `--flash`, a failed build, a host target)
  warns `run.flash-flags-ignored` when given `--replace-atoc` or
  `--atoc-unqueryable`: both only act on a write.

There is **no manifest spelling and no environment variable**, unlike Flow
D's `flash_args.atoc_unqueryable`. That key comes from the time when Flow D could
not read the list, so a manifest could record the acknowledgement once; tan still
names the lost programs with it. Flow A's guard reads the list too, and a
persisted override would switch a working check off for every later run, including
the one where the board carries something new. (`tan run --flash` regenerates the
manifest before flashing anyway.)

## Removed: the `swd_probe` flash backend

`tan flash` no longer has a local SWD-write path for on-module helper MCUs (the
`swd_probe` backend, removed by tan-cli#732). The helper **field-update** path
is untouched: `helper_firmware[].update_channel: alp_ota_spi_bridge`, which
alp-sdk still emits and `tan` still projects into `build/system-manifest.yaml`.
`tan` has no in-tree replacement for a local SWD write of a helper MCU; a
manifest that still declares `flash_method: swd_probe` is refused by name.

## Related

- `docs/adr/` — architecture decisions this backend follows (no new hardware
  fact invented in `tan`; every identifier above comes from `flash_args`,
  which alp-sdk's `metadata/**` populates).
- tan-cli#353, #365, #366, #367, #368, #369, #373 — the issues this doc and
  the surrounding fixes answer.
- tan-cli#520, #589, #609 — the wrong-board SW-DP ID guard: the preflight
  itself, the opt-in strict switch, and making both method-independent.
- tan-cli#732 — removed the `swd_probe` flash backend.
- tan-cli#1252 — `--atoc-unqueryable`: a Flow D write replaces the whole ATOC,
  so the loss of other programs must be acknowledged. Since tan-cli#1712 tan
  reads the list first and, on the Ensemble E8, asks only when it has to. Ports
  alp-sdk#2025 (PR alp-sdk#2029), which put the same refusal on the AEN bench scripts.
- tan-cli#1267 — `--replace-atoc`: Flow A's half, reading the `alif_flash`
  runner's own pre-burn verdict (alp-sdk#2262, PR alp-sdk#2275).

## `tan flash --ram`: is the probe on the HE core? (tan-cli#1354)

### Which parts can be RAM-run (tan-cli#1753)

A generic `Cortex-M55` attach picks whichever M55 access port J-Link finds, and it looks again in every
session. So `--ram` gives J-Link the access port of the M55-HE, and it needs a part for which a real
module proved this port. Today that is `alif:ensemble:e8` (E1M-AEN801 and E1M-AEN803). For every other
part tan has no proven connection yet, and `--ram` is refused with `flash.ram-port-unproven`:

* tan refuses before it reads the image and before J-Link starts, and also with `--dry-run`. No option
  and no environment variable passes it.
* `tan flash` without `--ram` **writes the flash memory**. It needs a program that is built for that
  memory and Alif's SETOOLS. It supports a part only when alp-sdk names a J-Link flash device for it;
  for the E1M-AEN401 it names none, so tan can load no program into that module yet.
* The part comes from the alp-sdk metadata of the SKU in the build manifest, else from the manifest's
  `hw_info.silicon`. When neither names one, or when they differ, tan refuses with the same code. Give
  an alp-sdk that knows the module with `--sdk-root`, or correct `som.sku` and build again.

### The core check

On the E8 tan pins the HE AHB-AP `0x00300000` before `connect`
(`exec CORESIGHT_AddAP` + `exec CORESIGHT_SetIndexAHBAPToUse`, tan-cli#1566). `tan probe` pins
on its attaching sessions for both cores (HE `0x00300000`, HP `0x00200000`), and also when there is no manifest (tan-cli#1641, see below); the
default DP-level `identify` read touches no access port. Before it loads anything, `--ram` runs one
session with `connect` and nothing else (no halt, no read, no write), and J-Link's own banner decides:

* **The access port that reports `AP[n]: Core found`.** Its `APAddr` identifies the
  core: HE `0x00300000`, HP `0x00200000` (alp-sdk `scripts/bench/aen/openocd-ram-run.sh:16-17`,
  `changelog.d/2037-openocd-m55he-bench-core-selection.md:4`, `changelog.d/2025.md:31`).
  The AP, its address, the `CPUID register` and the `Found Cortex-M55` line are reported
  as `jlink.attachedCore` and `ram.coreCheck.ap`.
  Nothing else tells the two cores apart: `Found Cortex-M55 r1p0` and the CPUID are the same for both.
* Because tan gives J-Link the port, the same banner must also show the SW-DP ID
  `0x4C013477`, that J-Link used this port (`AP map detection skipped. User specified AP map and
  usage.`, then `ap.apAddrSource` is `pinned`) and CPUID `0x411FD220`. These show that the output
  belongs to a core behind that port. They do not tell the HE from the HP.

When a wrapper started J-Link more than once in one session, the last start is judged alone, provided
that every earlier one provably ended before it reached the target, as in a crash while J-Link opens
the probe. After any other earlier start the session proves no core: the banner can be from the start
that failed. That includes a first start that could not open the probe (`Connecting to J-Link
...FAILED`), because J-Link goes on with the script then, and one whose first line is lost. The halt
check, the load session, `tan probe identify --attach` and `tan probe regs` are judged by the same
rules. After the load tan can only report it: the run fails with `flash.ram-core-unconfirmed`, or with
`flash.ram-core-mismatch` for another CPUID, and `ram.loaded` is `true`.

`ram.coreCheck.problem` says what the banner lacks or contradicts, and is absent when nothing is wrong
with it. `tan probe identify --attach` has no such field: there only the messages say it.

**tan's core checks read nothing in `0x50000000` to `0x5FFFFFFF`, with a running or a halted core.**
Until tan-cli#1749 the check compared the ITCM at `0x0` with the HE window `0x58000000`. When the core
restarts during such a live read, the debug port stays stuck, and the next connection resets the whole
board, also Linux (E1M-AEN803, 38 of 38 after a failed read, 0 of 320 after a good one). A program that
crashes and restarts all the time therefore made `--ram` fail. One read is left there, and it is no core check: for an image
that is linked at `0x58000000` the load session reads the first two words back. The core is proven
halted then, and in that state 0 of 223 reads failed. A read of the HP window `0x50000000` from
the HE is worse: the M55-HE could not be halted until a pin reset (bench round 8, 2026-10-07).
`itcmVerdict` is now `not-checked`, and the two entries of `itcmWords` are `null`.

Only an HE access port proceeds. An HP access port refuses with
`flash.ram-core-mismatch`; no placeable access port, missing evidence, another CPUID behind the HE port
(`conflict`) or an unreadable check refuses with
`flash.ram-core-unconfirmed`. `--assume-he` overrides only the case that the check ended well and just
the evidence is missing (never HP evidence, never a `conflict`), at your own risk. A check whose J-Link
session failed loads nothing, with or without `--assume-he`. After the load, the load session's
own Core-found AP is compared with the check's: a different AP, or HP, fails the entry with
`flash.ram-core-mismatch` and reports both (`jlink.attachedCore`, `jlink.attachedCoreAtLoad`).

Halt/reset trouble (`CPU could not be halted`, `Could not find core`, `SYSRESETREQ has
confused core`, `Reset: Failed`, `CPU may have not been reset`) is reported as
`jlink.resetFailures` (from the core check, the boot list sessions and the load). In the core check it is also the `flash.jlink-reset-unconfirmed`
warning; in the load session it fails the run (see below). The verdicts
are in `ram.coreCheck`.

Two fields in `data.entries[].ram` say whether the image reached the board:

* `ram.loaded` is `true` once every check of the load session passed (the image is on the
  board and was started), whatever fails afterwards. It is absent when the entry failed
  before that point.
* `ram.started` is `true` when the transcript proves that `loadbin`, `setpc` and `go` worked,
  even if another check then failed the run. `started` without `loaded` means the image was
  started but must not be trusted. `tan model run --device` keeps its `flash` block in both cases.

`jlink.resetFailures` is also set when the run fails (tan-cli#1610). When J-Link falls back on
its own to the reset pin (`Using fallback: Reset pin`), which may reset the board, or to
connect-under-reset, which does,
`jlink.resetFallbacks` counts them (`resetPin`, `connectUnderReset`,
and the `sessions` they happened in: `preflight`, `coreCheck`, `trailer`, `bootList`, `bootListHalted`, `load`, `consoleRead`) and the
`flash.ram-reset-fallback` warning reports them, on success and on failure. A reset restarts Linux too, and
the board needs no power cycle: run the command again if the run failed. In the load
session any reset fails the run, because nothing in it may reset the target: either fallback,
a `Reset: ` line, an implicit reset, `AIRCR.SYSRESETREQ`, `VECTRESET` or the halt/reset
trouble above. The run also fails if `loadbin` does not say `Skipping reset & halt of MCU
before download.` A failed load session's `flash.ram-failed` message lists J-Link's own error
lines with counts before the output tail, says when a fallback reset the target, and says
whether the image was started. Every DPIDR preflight attempt is counted, retries included
(tan-cli#1678).

### Memory that Linux can use (tan-cli#1699)

Linux on the A32 cores keeps its memory in SRAM0 and SRAM1. A RAM run that uses the same memory
overwrites a running Linux, and Linux overwrites the image. The M55-HE has only its ITCM (`0x0`, and
`0x58000000` for the other bus masters) and its DTCM (`0x20000000` and `0x58800000`) for itself. Every
other address counts as shared, also SRAM1 at `0x08000000` and the memory of the M55-HP.

What the image uses comes from its ELF file, `zephyr.bin` and, for memory that the program uses only by
its address (tan-cli#1734), the `zephyr.dts` beside the ELF file:

* each LOAD segment, at its run address and at its load address;
* each section that takes memory, such as `.bss`, `noinit`, stacks and NOLOAD buffers;
* the whole `zephyr.bin`, and the first word of the stack;
* each `reg` of the chosen node `zephyr,ipc-shm` and of the `memory-region` of every node that is not
  disabled, translated through the `ranges` of its parents. The status of the region itself does not
  matter. A region that is only declared does not count. Example: alp-sdk `examples/aen/aen-alp-rpc`
  keeps its RPMsg buffers at `0x02010000` (`sram_ipc0`) without a section there.

Without a `zephyr.dts` tan uses the ELF file and `zephyr.bin` only. A `zephyr.dts` that tan cannot use
(not readable, over 8 MB, not in the form that Zephyr writes, or a region without a usable `reg`) takes
nothing away from them: what tan could read still counts, and when nothing is outside the ITCM and DTCM,
the answer is `unknown`.

An image that needs only the ITCM and the DTCM is loaded as before, without another J-Link session. For
every other image tan reads the boot list of the board after the core check, in the two read-only sessions
of [`tan probe boot-list`](#tan-probe-boot-list-which-programs-a-board-starts-tan-cli1696).

The core runs during these two reads. While its program crashes and restarts all the time, single words of
such a read can be 0, and then the list can look damaged or unknown and hide an A32 program. So when the list
does not tell (`unknown`), tan reads it again after it has halted the core, before the load, and only this
second answer counts (tan-cli#1693):

* This session (`bootListHalted` in `data.connection`) halts the core, keeps it halted at its end, and reads
  DHCSR before and after the list. Without both proofs nothing is loaded. A package that starts below the
  `atoc` row of the metadata takes a second such session.
* When this answer stops the run, tan lets the core run again (session `release`), and the message ends with
  "The core is no longer halted." or says that it may still be halted.
* There is no such session when the first read shows an A32 program (the run stops at once, without a halt),
  when the list is good and has only M55 programs (its checksum proves it), and when the reason is not on the
  board: no metadata, or an ELF file without a section table.
* A first read that shows an A32 program because of a wrong word is not read again: then the run stops although
  the board has no such program. Run the command again.
* Tested on an E1M-AEN803 with J-Link V10.16, on the M55-HE, with a program that restarts all the time and Linux
  in the list. In 15 first reads of 32 KB, J-Link gave 65 words as 0, but none of them hid Linux: tan stopped
  each of the 10 unchanged runs at once. In 5 runs the test set one word of the first answer to 0, so that tan
  could not tell: tan read the list again behind the halt, found Linux and loaded nothing each time. The core
  stayed halted between the halt check and that read. Not tested on a board: other J-Link versions and the
  M55-HP.

| What the boot list says | `ram.sharedMemory.a32` | Result |
|---|---|---|
| there is a program for an A32 core, also one without a start flag (a boot loader can start it) and also in a list with a wrong checksum, other damage or an unknown format | `in-list` | error `flash.ram-memory-used-by-a32`, nothing is loaded |
| the list is good and has only M55 programs | `not-in-list` | the image is loaded |
| the sessions ended well, but the list is empty, damaged, in an unknown format or unreadable and shows no A32 program, or a program has no known core; or the metadata does not say where the list is; or the ELF file has no section table, or `zephyr.dts` cannot be used, and the rest needs only the ITCM and DTCM (then the list is not read) | `unknown` | warning `flash.ram-a32-unknown`, the image is loaded |
| a session failed, its output does not prove that J-Link was attached to the M55-HE to the end (an exit status of 0 is not enough), or J-Link reset the board on its own: then the core check before it is no proof any more, and Linux may be starting | `unknown` | error `flash.ram-core-unconfirmed` (another chip or probe: the usual error for it), nothing is loaded |
| not read: an image in the ITCM and DTCM, `--dry-run`, no `--confirm`, or the board check or the core check refused the run before it. An ELF file without a section table, or a `zephyr.dts` that cannot be used, when the image seems to need only the ITCM and DTCM, is `unknown` here too, without the warning | `not-read` | |

* `ram.sharedMemory` also has `ranges` (`address` and `size` of the memory outside the ITCM and DTCM),
  `bootListState` (the states of `tan probe boot-list`, `null` when nothing was read), `programs` (`name`,
  `core` and `start` of the programs that are not for an M55) and `reason` (why `a32` is `unknown`).
* `--dry-run` and a run without `--confirm` never touch the board. They only show the ranges.
* No option passes these errors: `--confirm`, `ALP_FLASH_FORCE=1` and `--assume-he` do not.
* Old entries count too. When only the last 16 bytes of the list are blank and the entries in front of them
  are still there, the run stops. No option passes that yet: write a boot package without the A32 program.
* `ram.sharedMemory` and the warning are those of the last read.
* The warning is left out only when the output of the load session proves that J-Link never reached the
  board. A crash can lose the last lines, so in doubt the warning is given.
* When the load fails after `loadbin`, or the program fails, the message of such an image also names a
  program on the A32 cores as a possible cause.

What tan does not see:

* A region that the devicetree declares and the program uses by its address, but that no `zephyr,ipc-shm`
  and no `memory-region` names. Example: `tr_shared_nc` of alp-sdk `examples/aen/aen-trace-runner`
  (`0x0237F000`, size `0x1000`). The same is true for a fixed address that is only in the code.
* A `zephyr.dts` of another build than the ELF file, for example after a rebuild that failed to link. tan
  does not compare the two. It can add memory that the image does not use, or miss memory that it uses.
* A Linux that still runs but is no longer in the list, because the list was changed without a restart of
  the board. Restart the board after you change the list.

Memory of the M55-HP, or memory that the image shares with a program there, is treated like all other memory
outside the ITCM and DTCM: it is in `ranges`, and the run stops when the list has a program for an A32 core.
A program for the M55-HP in the list never stops a run.

An M55 program that shares memory with Linux on purpose, for example for RPMsg with a program on the A32
cores, is refused too: tan cannot tell this from two programs that overwrite each other.

When only `zephyr.dts` names the memory, the map file of the program does not show it, and the message says
so.

### The core is halted before the load session (tan-cli#1743)

A program that crashes and restarts all the time makes single halts fail, and the next one can
work. So the last session before the load sends `connect`, `halt`, `mem32 0xE000EDF0, 0x1` (DHCSR),
`exec SetRestartOnClose = 0` and `mem32 0xE001E014, 0x1` (DTCMCR). It writes no memory.

* The halt is proven when DHCSR has `C_DEBUGEN`, `C_HALT` and `S_HALT`. Then the core stays halted
  when the session ends, and the load session starts with a halted core.
* When the core did not halt, tan tries again, up to 3 tries in all. Each extra try is in
  `jlink.sessionRetries`, and `flash.ram-session-retried` says so when a later try worked.
  In `data.connection.attempts` the tries of `haltCheck` have the numbers 1, 2 and 3.
* After 3 failed halts nothing is loaded, and the run fails with `flash.ram-failed`. The same is
  true at once when J-Link reset the board, when tan cannot tell whether the core halted, or when
  J-Link reports an error for `exec SetRestartOnClose = 0`. `tan reset` does not help against a
  program that crashes: write a working program with `tan flash`, then repeat the RAM run. After 3
  failed halts the program on the board runs on (measured, tan-cli#1749). After a reset by J-Link, run
  the command again: the board needs no power cycle.
* When the run ends and it is proven that the load changed nothing, the session `release` sends
  `go`, so that the program on the board runs on. If tan cannot show that it runs, the message says
  that it may still be halted. After a load that was cut off, or a session that reached another
  board, the M55-HP core or another access port, tan sends no `go` and the message says what may still be
  halted. It is the same after a load that tan ended itself, unless the probe was idle: the load can
  have gone on after the last output.
* When Ctrl-C, SIGTERM, SIGHUP or SIGQUIT ends tan after the halt, also between two sessions, tan
  says this on standard error. After SIGKILL, or on Windows after a forced end, it can say
  nothing: run `tan reset`.
* **When the halted core has the DTCM size of the M55-HP,** nothing is loaded, also with `--assume-he`,
  and tan lets that core run again (`flash.ram-core-mismatch`, tan-cli#1756). When the size cannot be
  read or fits no core, the run goes on as if tan had not looked.
* `ram.haltCheck` has `halted`, the last `dhcsr`, `tries` and `coreProof` (see "Which core was halted"
  above).

The load session halts the core and reads DHCSR once more before its first write. When that halt
fails, J-Link V10.16 stops and writes nothing. V9.74 goes on, and a J-Link script cannot stop it:
tan sees it in DHCSR after the session and fails the run. The load is not repeated.

### The load does not reset the target (tan-cli#1610)

On the E8's M55-HE `AIRCR.SYSRESETREQ` does not reset the core (bench, E1M-AEN803, J-Link
V9.74, 2026-12-18). `loadbin`'s implicit reset therefore fell back to the reset pin, the HE
access port `0x00300000` went away and the write failed. The load session now sends
`loadbin <image> <base>, noreset` and prepares the core itself: it halts it, clears
`MSPLIM_S` and `PSPLIM_S`, disables and unpends every NVIC interrupt, sends the writes below,
loads, reads the two vector-table words back and starts at the reset handler.

| Command | Purpose |
|---|---|
| `WReg CONTROL_S 0x00000000` | select the main stack, privileged |
| `WReg MSP_S <initial SP>` | the vector table's initial SP |
| `w4 0xE000E010 0x0` | SysTick off |
| `w4 0xE000ED04 0x0A000000` | unpend PendSV and SysTick |
| `w4 0xE000ED94 0x0` | MPU off |
| `WReg XPSR 0x01000000` | Thumb state, flags clear (sent after `setpc`) |

J-Link must confirm every register and memory write, or the run fails with
`flash.ram-failed`. Only the Secure registers are written, because the image is Secure.

What was tested (2026-12-18, J-Link V9.74): the complete script through `tan flash --ram`, on
the M55-HE of one E1M-AEN803, with images linked at base `0x0`. Four loads of a blink image
and one load of an image that gets stuck in an interrupt handler passed. A blink load over
that stuck image was refused as designed (`IPSR = 00F`); after `tan reset` it passed (the
fourth of the four). Other images, load bases and boards are not tested.

Two limits follow:

* **Peripherals keep the state the previous firmware left.** Clocks, pins, DMA and
  peripheral registers are not reset. Run `tan reset` first if the image needs a clean start.
* **A core halted inside an exception cannot take a new image.** No debugger write clears an
  active exception (alp-sdk#2422). tan reads `IPSR` from the halt output; if it is not `000`,
  or cannot be read, the run fails with `flash.ram-failed`. tan checks this after the session,
  so the image is usually already running, in an untrusted state; the message says so. Run
  `tan reset`, then retry; tan does not retry by itself.

`--confirm` is still required, because the run replaces the running image.

### The caches are reset before the load (tan-cli#1698)

Without a reset the image would start with the caches as the previous program left them. An image built with
`CONFIG_DCACHE=n` then runs with the data cache on, and it can read old data after a DMA transfer. So after
the writes above and directly before `loadbin` the load session empties them. A debugger needs one command for
each of the 1024 lines of the data cache, which took about 9 s. So the core does it itself, with a routine of
220 bytes (tan-cli#1750, `python/tan/core/ram_cache_routine.py` has the source):

| Command | Purpose |
|---|---|
| `w4 0xE000ED14 0x201` | CCR to its reset value: data cache (bit 16) and instruction cache (bit 17) off |
| `w4 0x00000000 ...` to `w4 0x000000D8 0x00000000`, 55 times | the routine and its own vector table, in the ITCM, which is never cached. The last word is for its result |
| `w4 0xE000ED08 0x0` | VTOR: an exception ends in an endless loop of the routine and not in the old program |
| `verifybin cache-routine.bin 0x0`, `verifybin cache-vtor.bin 0xE000ED08` | the gates: with another value J-Link ends the script, and the routine does not run |
| `SetPC 0x40`, `WReg XPSR 0x41000000`, `g` | run it: DCCISW (clean and invalidate) for each of the 4 ways and 256 sets, then ICIALLU (invalidate the instruction cache), each with its barriers |
| `Sleep 100`, `mem32 0xE000EDF0, 0x1` | DHCSR must show that the core halted itself, without a reset or a lockup |
| `halt`, `Regs` | stop a routine that did not end, and read its results |
| `verifybin cache-result.bin 0xD8` | the gate before the load: the routine writes `7A17501C` there only when all is good. Otherwise the word is still 0, J-Link ends the script, and nothing is loaded. Three rarer failures pass this gate, see below |
| `mem32 0xE000ED14, 0x1` | CCR must read `00000201` |

The routine checks R2, R4 and R5 of this table itself before it writes the word. The registers say what was wrong,
and tan checks them too:

| Register | Must be |
|---|---|
| PC | `000000A4`, the `BKPT` at the end of the routine |
| R0 | `7A17501C`, set directly before that |
| R2 | `00000000`: the valid lines of the data cache after the work, counted from the tags of all 1024 |
| R4 (MSCR) | bits 12 and 13 set and bit 17 clear: the caches are active. Otherwise the core ignores the work, and the tags read as 0 |
| R5 (CCSIDR) | 256 sets, 4 ways, 32 bytes per line |

R3 has the number of valid lines before the work; tan does not check it. VTOR stays 0 for the image: Zephyr
sets its own value early in its start code. The routine overwrites the first 220 bytes of the ITCM, also for an
image that is linked for SRAM0.

All this proves only the state of the data cache. That ICIALLU emptied the instruction cache is not checked: the
routine came to its end behind it, no more.

When MSCR shows inactive caches, the program on the board can have switched them off, for example when it
sleeps. After `tan reset` the same program starts again, so it may not help. Write a program that does not sleep to
the board with `tan flash`, or build the image for the flash memory.

`ram.caches` has the CCR after the halt (`ccrBefore`), directly before `loadbin` (`ccrBeforeLoad`) and
directly before `go` (`ccrBeforeStart`); `null` is a value that was not read, also in a `--dry-run`.

* When J-Link refuses a command or a gate does not fit, it ends the script there and nothing is loaded. The old
  program cannot go on then: its stack, its interrupts, the MPU and part of its ITCM are changed. So
  `exec SetRestartOnClose = 0` stands before the first of these changes, and the core should stay halted when the
  session ends; `tan reset` restores the board. A stop before that line, for example at the gates of the watchdog,
  lets the unchanged old program run on. `exec SetRestartOnClose = 1`, SEGGER's default, stands directly before
  `go`, so that a session with a started image ends as before. If J-Link stops between these two lines, it can start
  the image itself, and the message says so.
* In three rarer cases the result word is right, and tan sees the failure only after the image was loaded and
  started: the routine writes its result and then does not end, or an exception was already active when the core
  was halted (two cases). The run then fails with `flash.ram-failed`.
* When `ccrBeforeLoad` or `ccrBeforeStart` is not `0x00000201`, the run fails with `flash.ram-failed`. J-Link
  Commander cannot compare a value that it only reads, so tan sees this after the session. The image is
  then usually already running, in an untrusted state, and the message says so.
* The routine is only right for one cache size, which J-Link prints when it connects:
  `D-Cache L1: 32 KB, 256 Sets, 32 Bytes/Line, 4-Way`. The core check and the halt check both show it,
  and one right answer is enough: J-Link can misread it when the program crashes all the time. When both show another size or no such
  line, tan leaves the step out, loads the image as before and warns with `flash.ram-caches-not-reset`. The
  message names the other size; newer J-Link software can help only when the line is missing and J-Link is
  older than V9.74.
* An image that wants the caches must switch them on itself, as it must after a reset. Zephyr does that with
  `CONFIG_DCACHE=y` and `CONFIG_ICACHE=y`. The reset value also clears the branch prediction bit (18) and
  the low-overhead-branch bit (19).

What is measured and what is not:

| Statement | From |
|---|---|
| The program in MRAM leaves the data cache on, and an image loaded by `--ram` starts with it on | measured on an E1M-AEN803 (tan-cli#1698) |
| J-Link V9.74 and V10.16 print the cache line above | recorded sessions |
| Lookups can still hit old lines while the cache is off, so the lines must be empty before the load | documentation only: Arm Cortex-M55 TRM (101051) |
| An invalidate without a clean can lose data that the previous program wrote | documentation only: Armv8-M Architecture Reference Manual (DDI 0553) |
| Clean and invalidate by set and way empties all 1024 lines | measured with one `w4` for each line, the method before tan-cli#1750: 1024 valid lines before and none after, 10 of 10 runs with each J-Link version |
| Data that was only in the cache reaches the memory, and nothing is written back later over the new image | measured with that older method and 1024 dirty lines: 3 of 3 runs with each version |
| An image built with `CONFIG_DCACHE=n` runs with the data cache off, one with `CONFIG_DCACHE=y` with it on | measured with that older method: 5 of 5 runs of each image with each version |
| A core that halts itself at a `BKPT` in the ITCM after `go` shows it in DHCSR and `Regs` in the same session | recorded with J-Link V9.74 and V10.16 |
| The routine makes the load session shorter | measured with J-Link V10.16: 3.51 s, and 12.70 s with the older method (median of 3 runs each) |
| With the routine, data that was only in the cache reaches the memory | measured with J-Link V10.16, 1024 dirty lines (32 KiB) in SRAM0: 0 lines lost in one run; a second run gave no verdict, because reading the cache tags disturbed the memory. A build that discards the cache instead lost all 1024 |
| The routine empties the data cache | measured with J-Link V10.16: 1024 of 1024 lines valid before, 0 of 1024 after the next load with the routine |
| A load session that stops behind `exec SetRestartOnClose = 0` leaves the core halted, and a started image still runs after the normal end, also with `--watch`, `--ram-console` and `TAN_FLASH_RAM_HOLD=1` | **not proven on a board yet**. Recorded only for the halt check, which writes nothing: the core stayed halted |

The measurements were made on the M55-HE of one E1M-AEN803 with J-Link V9.74 and V10.16 on Linux. Limits:

* Other boards, J-Link versions, probes and SWD speeds are not tested. A slower SWD speed takes longer.
* The DMA transfer of the original report was not repeated; the state of the cache was measured instead.
* Only the caches of the M55-HE are reset. DMA and other bus masters that the previous program started
  keep running. Run `tan reset` first if the image needs a clean start.

### The values of the core prove the start (tan-cli#1703)

J-Link versions word their answers differently, so tan does not decide from the words whether
`setpc` and `go` worked. The load session reads three values, and none of the reads halts or
changes the core:

| Command | When | Must show |
|---|---|---|
| `Regs` | after `setpc` | the PC is the entry address: J-Link accepted the new PC |
| `mem32 0xE000EDF0, 0x1` (DHCSR) | directly before `go` | `S_HALT` (bit 17) is set |
| `mem32 0xE000EDF0, 0x1` (DHCSR) | directly after `go` | `S_HALT` is clear, or the core ran and stopped |

`Regs` shows what J-Link will write, not what the core has. J-Link holds the new PC back until `go`, so
a read of the core's own PC before `go` still gives the old one. tan does not look at that.

A core with `S_HALT` clear is `running` only when `S_LOCKUP` (bit 19) is clear too; `S_SLEEP` (bit 18) may
be set. The read is directly after `go`: a core that locks up later is still reported as `running`.

`S_RETIRE_ST` (bit 24), `S_RESET_ST` (bit 25) and `S_RESTART_ST` (bit 26) are sticky and cleared
by a read, so after the read before `go` they describe this start only.

* When one of the three values cannot be read, the start is not proven and the run fails with
  `flash.ram-failed`: a core that never halted looks the same as one that runs after `go`.
* When all three values prove the start, a line that tan does not know changes nothing. One after `go` is
  told in the message and in `ram.unknownAfterGo`.
* A refusal of `setpc` in known words (`error`, `unknown`, `invalid`, `failed`, `could not` and similar)
  fails the run whatever the values say.
* `ram.coreAfterStart` has what the core did right after a proven start: `running`, `halted` or `locked-up`.
  * `halted`: the image is not running. A program may halt itself, for example at a breakpoint, so tan
    only warns with `flash.ram-stopped-after-start`. With `--ram-console` the run fails with
    `flash.ram-failed`, because a program that stopped may not have come to its result.
  * `locked-up`: the run always fails with `flash.ram-failed`.
  * In a run that fails this way `ram.loaded` and `ram.started` are true. With `--ram-console` the text is
    still read, but without a `result`.
* A core that was reset after `go`, or that is still halted and shows no sign that it ran, fails the run with
  `flash.ram-failed`: the start is not proven.

These reads were not part of the hardware test above. They were recorded with J-Link V9.74 and V10.16
on an E1M-AEN803, for a good start and for a breakpoint at the entry, and with V10.16 for a core that locks up.

### The RAM console is cleared before the start (tan-cli#1693)

RAM keeps the text of the last program until the power goes off. Zephyr clears `ram_console_buf` early in its start,
when the buffer is in `.bss`, as in every AEN image that alp-sdk builds. It does not clear the buffer when the program
hangs before that, when the buffer has a memory region of its own (`zephyr,ram-console`), or with
`CONFIG_SKIP_BSS_CLEAR=y`. Then an old `RESULT PASS` could count for the new program.

So with `--ram-console` the load session has these lines after the load, while the core is halted:

```text
loadbin <zeros> <address of ram_console_buf>, noreset
mem8 <address of ram_console_buf>, <size>
```

* tan writes only to the buffer that the ELF names, at most 64 KiB, inside the DTCM or SRAM0 of the core. The
  check for a program on the A32 cores counts this buffer too. A part of it that the image itself fills stays as loaded.
* When the ELF gives `ram_console_buf` the size 0, tan clears nothing, because it does not know where the buffer ends.
  It still reads 0x600 bytes. A text then gives no `result`, and the run fails with `flash.ram-failed`.
* The text counts only when `mem8` shows zeros for the whole buffer. If not, the image still starts, but a text
  gives no `result`, and the run fails with `flash.ram-failed`. Run the command again.
* **A reset by J-Link when it reads the console.** When J-Link resets the board to connect, or may have reset it, the
  program in the flash memory starts and can print to the same address. So a text gives no `result` then either, and the
  run fails with `flash.ram-failed`; the text stays in the report. An empty console is only a warning, as before. A reset
  in a session before the load does not matter for the text, because tan clears the buffer after it.
* There is no further J-Link session. `--dry-run` shows the lines in `plan.jlinkScript`.
* **A program that keeps its console over a restart on purpose loses the old text.** The message says so (`RAM console
  (... B) cleared before the start`). To keep the text, run without `--ram-console`: tan then clears nothing. Read
  the buffer with `tan probe dump`.
* **What tan does not see: a program that restarts the board itself**, with a watchdog or `sys_reboot()`. Then the
  program in the flash memory runs and can print to the same address. J-Link reports no reset in that case, so tan
  takes that text for the text of the image.

Tested on one E1M-AEN803 with J-Link V10.16, on the M55-HE, one run per case: buffers of 16 KiB and 64 KiB, a program
that hangs before it prints, and a console in a memory region of its own. Tested with a simulated J-Link only: no proof
that the buffer was cleared, a reset by J-Link at the console read, and `tan model run --device`.

### A program that crashes after the start (tan-cli#1721)

With `--ram-console` the console read is the one J-Link session after the start. After the text it also
reads the state of the core, without a halt or a write:

| Command | What it shows |
|---|---|
| `mem32 0xE000ED04, 0x1` (ICSR), and again after `Sleep 100` | bits [8:0], `VECTACTIVE`: the exception that the core is in |
| `mem32 0xE000ED28, 0x2` (CFSR, HFSR) | details of the fault, for the message only: their bits stay set after older faults |

* The program crashed when both ICSR reads show a fault: 3 HardFault, 4 MemManage, 5 BusFault,
  6 UsageFault or 7 SecureFault. The run fails with `flash.ram-program-crashed` and exit code 1. The load was good,
  so `ram.loaded` and `ram.started` stay true, and the console text is still reported.
* After a kernel panic or a failed `__ASSERT` in a thread, Zephyr stays in the handler SVCall (11). When both reads show
  it and the console text has a `ZEPHYR FATAL ERROR` or `ASSERTION FAIL` line, the run fails in the same way.
  Without such a line tan says nothing about SVCall. The line counts only when the text is certainly from this program
  (see above); if not, the run fails with `flash.ram-failed`.
* The message quotes the last `ASSERTION FAIL` line of the console text, or else the last `ZEPHYR FATAL ERROR` line.
  It names `tan faultdecode` only when CFSR or HFSR is not 0. Both were 0 after a stack overflow on the board.
* `ram.coreAtConsoleRead` has `exception`, `exceptionName`, `crashed`, both `icsr` values, `cfsr` and `hfsr`. It is
  missing when the core could not be read, and when J-Link reset the board to connect. tan then cannot tell whether the
  program crashed. A core that was not read changes nothing else in the result. After a reset, a text gives no `result`
  (see above).
* A crash that both reads show is also reported when J-Link itself fails after them.
* Thread mode (0) and every other handler, such as an interrupt, are no crash. An NMI (2) can be a handler at work, so
  tan only mentions it.
* An error line in the text alone is no crash: tan quotes it and says what the core shows. When a fault is proven, but
  not that the RAM console was cleared, tan says that the line can be from an earlier program.

What tan does not see:

* **A run without `--ram-console`.** tan has no session after the start then, so it cannot tell a crash.
* **A crash after the last read.** Use a longer `--wait` for a program that crashes late. A crash
  between the two ICSR reads is missed too.
* **A kernel panic or a failed assert without its text**, for example when the program prints to the UART.
* **A fatal error that ends only one thread.** The other threads go on, and tan only quotes the line.

After a crash the core is still inside the exception, so run `tan reset` before the next load.

These reads were tried on an E1M-AEN803 with J-Link V9.74 and V10.16. Both versions gave the same values:

| Program | Both ICSR reads | CFSR, HFSR |
|---|---|---|
| Stack overflow | `0x0440F806` (UsageFault) | 0, 0 |
| `k_panic()` or a failed `__ASSERT` in `main` | `0x0440F80B` (SVCall) | 0, 0 |
| `k_panic()` in a timer handler | `0x0440F003` (HardFault) | 0, `0x40000000` |
| Busy, asleep for ever, returned from `main`, or printing | `0x00400000` (thread mode) | 0, 0 |
| A timer handler that is busy 9 of 10 ms | `0x0440F80F` (SysTick) | 0, 0 |

In 200 reads of a program that switches threads all the time, 189 showed thread mode, 11 PendSV and none SVCall. The
reads disturbed no program.

### A failed connect still resets the board (tan-cli#1661)

Every session of `tan flash --ram` and `tan probe` that uses `connect` sends `exec InhibitConnectRetries = 1` after the probe is selected and
before the access-port pin and `connect`. It does **not** prevent a reset: when the connect
fails, J-Link still connects under reset and the board resets. It only removes the second
attempt.

Measured on one E1M-AEN803 with J-Link V9.74, with the failure forced by selecting an access
port that has no CPU: one connect-under-reset with the setting (7 of 7 trials reset the
board), two without it (5 of 5). When the connect succeeded, there was no reset in 29 of 29
sessions with the setting. Sent before `SelectEmuBySN` it is accepted but has no effect. Other
causes of a failed connect, other boards and other J-Link versions are not tested.

The `--ram` DPIDR preflight reads the SW-DP ID without `connect` (tan-cli#1693), so J-Link has no
connect to fall back from. If J-Link reports a reset there all the same,
`jlink.resetFallbacks` counts it under `preflight`, and `flash.ram-reset-fallback` warns about
it even when the preflight then passes (tan-cli#1678).

An ordinary `tan flash` and `--raw` do not send this setting. They report such a reset with
`flash.reset-fallback`, see "[A reset by J-Link itself](#a-reset-by-j-link-itself)".

A stale alp-sdk checkout whose SoM presets are `schema_version: 1` now says so
(`unsupported SoM preset schema_version 1 (tan needs 2) -- update alp-sdk`) wherever
tan cannot read SoC metadata: the `--ram` aperture refusal and the `tan debug-config`
metadata notes (`tan size` keeps its own `size.som-schema-version-skipped`).

## `tan probe`: read-only J-Link identity and memory read (tan-cli#1406)

Two read-only questions that used to need raw `JLinkExe`. tan sends no write, erase or reset command,
and no halt or run command, except for `dump --halt` (below) and
[`regs`](#tan-probe-regs-halt-read-the-core-and-fault-registers-resume-tan-cli1642): the default `identify` script reads the DPIDR at DP level
(`SWDSelect`, `SWDReadDP 0`), and every other generated Commander script is `connect` plus
`mem32` reads (`savebin` for `dump`) and `exit` (a test scans for `w1`/`w2`/`w4`, `erase`, `loadbin`, `setpc`,
`go`, `reset` and `halt`). Probe selection, the trusted J-Link binary and the
`ShowEmuList` verification before each spawn are the ones `tan flash` uses, so a
probe-selection refusal reuses `flash.probe-ambiguous` / `-not-found` /
`-selector-conflict` / `-verify-failed` verbatim.

**A `connect` can reset the target (tan-cli#1606).** When J-Link fails to attach a CPU it
falls back on its own to connect under reset, which pulses nRESET and resets the board. So the default
`identify` attaches no CPU at all; `identify --attach`, `read`, `dump` and `boot-list` do, and a transcript that
shows the fallback is reported as the `probe.connect-under-reset` warning.

```sh
tan probe identify [--attach] [--core m55_he|m55_hp] [--probe-usb-path <bus-port>] [--jlink PATH] [--build-root DIR]
tan probe read <addr> [<words>] [--core m55_he|m55_hp] [--probe-usb-path <bus-port>] [--jlink PATH]
tan probe dump <addr> <length> --out FILE [--force] [--halt] [--core m55_he|m55_hp] [--probe-usb-path <bus-port>] [--jlink PATH]
```

* `identify` reads the DPIDR at DP level first: `[SelectEmuBySN <sn>]`, `si SWD`,
  `speed <khz>`, `SWDSelect`, `SWDReadDP 0`, `exit`, spawned as `JLinkExe -NoGui 1
  -CommanderScript` (no `-device`, `-if` or `-speed`, and no `device` or `connect` line). A
  `0x00000000` or `0xFFFFFFFF` answer means no SW-DP answered and counts as unread. The
  answer tan parses is J-Link's own `Read DP register 0 = 0x4C013477` line (bench-captured
  on 2026-12-18 with JLinkExe V9.74 on an E1M-AEN EVK; the tests pin that transcript). It
  reports `identity.{dpidr, expectedDpidr, dpidrMatch, apAddr, cpuid, core, itcmVerdict,
  apVerdict, attached, isolation, mode, mayReset}`. With a built project it compares the
  SW-DP ID with the selected slice's `expect_dpidr`; a difference (`probe.dpidr-mismatch`)
  or no ID (`probe.dpidr-unread`) exits 1 and **no further session runs**, with or without
  `--attach`.
* Without `--attach`, that is all: `identity.mode` is `dp-only`, `identity.mayReset` is
  `false`, `core` / `apVerdict` / `itcmVerdict` are `not-checked`, `apAddr` / `cpuid` /
  `attached` are `null`, and the info issue `probe.core-not-checked` names `--attach`.
* `--attach` (`identity.mode: "attach"`, `identity.mayReset: true`) then runs an attach
  script (`device`, `exec InhibitConnectRetries = 1`, `connect`,
  `exit`), plus the access-port pin when there is one. It connects once and tells the core from the
  banner, by the rules of the `--ram` core check above. `itcmVerdict` is always `not-checked`, and the
  info issue `probe.itcm-not-checked` says how the core was identified (tan-cli#1749). An attach
  that contradicts `--core` is `probe.core-mismatch` (exit 1).
  With no manifest, or no `expect_dpidr`, an info issue `probe.no-manifest` says the match was
  skipped, unless the ID was compared with the E1M-AEN's `0x4C013477` by the gate below; an existing but unparsable manifest is the `probe.manifest-unusable` warning.
* `read` returns `read.data` as hex words. `addr` is plain hex (`0x...`) or decimal, 4-byte
  aligned; `words` defaults to 4 and is at most 256 (`probe.read-too-large`). Anything else
  (including a range past 0xFFFFFFFF) is `probe.bad-argument`. It is one `mem32` session, and
  its own banner is checked: the SW-DP ID must match an armed `expect_dpidr`, and the
  Core-found AP (`read.attached`) must not contradict `--core`; otherwise the words are not
  returned.
* `read` refuses ANY overlap with `0x50000000`-`0x5FFFFFFF` on EVERY core
  (`probe.read-unsafe-region`), before a J-Link is spawned: from the HE that window is the HP ITCM
  alias (reading it leaves the core unhaltable until a PIN reset), and tan does not read it
  from any attach.
* <a id="tan-probe-and-a-halted-core"></a>**A core that a debugger has halted can run again after any
  `tan probe` command that connects to it.** tan sends no `go` for it, but J-Link can let it run when its
  session ends (seen with J-Link V10.16). If the core must stay halted, use a debugger, not `tan probe`.
* `dump` saves a region to a file (tan-cli#1670), for a backup or to compare flash before and
  after a run. `length` is in **bytes**, a multiple of 4, at most 64 MiB
  (`probe.read-too-large`). It has the probe selection, access-port pin, SW-DP ID check, core
  check and `0x50000000`-`0x5FFFFFFF` refusal of `read`, the last one for the whole range. The
  session is `connect`, one `savebin` between two reads of the state of the core, and `exit`, with
  `-ExitOnError 1`. J-Link must also confirm the `savebin` with the address and the length.
  * `--out FILE` appears only when the session passed every check and the file has the full
    length. After a failure (`probe.read-failed`) there is no partial file, and a file that
    was already there is unchanged.
  * An existing `FILE` is refused (`probe.out-exists`) unless `--force` is given.
  * The envelope reports `dump.{address, length, path, sha256}`.
  * `tan flash --raw FILE@ADDR` takes the file back. It writes whole 16 KiB sectors, so use an
    address and a length that are multiples of `0x4000`:
    `tan probe dump 0x80010000 0x4000 --out he_slot0.bin`.
  * `--halt` halts the core for the read. **The program on the board stops for that time** and runs on
    afterwards. The checks in front of the halt are those of [`tan probe regs`](#tan-probe-regs-halt-read-the-core-and-fault-registers-resume-tan-cli1642):
    the chip ID, and a core that you name with `--core`, or that the build decides. `--core m55_hp`
    needs a build. The file is written only when DHCSR proves the halt before and after the read
    (else `probe.halt-failed`) and shows no reset in between: a watchdog of the program can still
    reset the board. For a core that was halted already, tan sends no `go`
    (`probe.left-halted`), but J-Link may let it run when its session ends. When tan cannot
    prove that the core runs on, it says so (`probe.resume-unconfirmed`). `data.halt` has `halted`,
    `dhcsr` and `resume`.
  * A program that restarts all the time makes single halts fail. When only the halt failed, tan runs the
    session again, up to 3 times in all, as `tan flash` does. A failed try leaves no file. After a good
    dump `probe.jlink-retried` (info) says at how many tries the core did not halt; after 3 failed halts
    the error says it. `data.halt.tries` is there when tan ran the session more than once. tan does not
    try again after a reset of the halted core, on another board or core, when J-Link connected under
    reset, or when too little time is left.
  * In front of the halt tan reads the state of the core (DHCSR) twice, in a session without a halt. While a
    program restarted all the time, one of the two values was sometimes `0x00000000` (2 of 16 dumps on an
    E1M-AEN803 with J-Link V10.16), which is no real value. That fits a read that falls into a restart, but
    it is not proven. When only such a value is wrong, tan runs this session again, up to 3 times in all.
    `data.state.tries` is there when it ran more than once, and `probe.jlink-retried` (info) says at how
    many tries it did not work. After 3 tries the error is `probe.read-failed`: tan halts nothing, and an
    old file stays as it is. On another board or core, when J-Link failed or connected under reset, or
    when too little time is left, tan does not try again.
  * `--halt` was tested on an E1M-AEN803 with J-Link V10.16, on the M55-HE, with a running program, a
    crashed one, and one that restarts all the time: there 60 of 60 files were right, while 11 of 71 single
    halts failed. Not tested on a board: three failed halts in a row, other J-Link versions and the M55-HP.
* **A core that crashed can make a read wrong (tan-cli#1755).** While the core is in lockup, or while the
  board restarts all the time, single words read as `0x00000000`, and J-Link reports no error. On an
  E1M-AEN803 612 and 684 words of the whole flash memory were wrong. The flash memory itself was fine: with
  the 612 wrong words, a read that did not go through the core was equal to the expected content. So `read`, `dump` and `boot-list` read
  the state of the core (DHCSR) before and after, without a halt. The words count as unreliable when a
  sample shows a lockup, when the second one shows a reset, or when a sample is missing or no real value:
  * `dump` writes no file, leaves an existing one as it is and fails with `probe.dump-unreliable`.
    Repeat it with `--halt`. When J-Link is attached to another core than an M55-HE or M55-HP, tan cannot
    halt it, and says so.
  * `read` and `boot-list` give their result and exit code as before, with the warning
    `probe.read-unreliable`. Do not replace a boot list that is `damaged` only in such a read. When
    J-Link cannot read DHCSR at all, `boot-list` can count as not read (`probe.read-failed`, exit code 1).
  * `data.coreState` has the samples of each session. A `read` that includes DHCSR itself is not judged,
    because one more read in front of it would clear bits in it.
  * **What this does not find:** a lockup that starts and ends between the two samples, a restart that is
    over before the first one, and a wrong word with another cause. A restart between the samples is
    missed too if J-Link itself reads DHCSR after it, because each read clears the bit; nobody has seen
    that for a `savebin`. For a backup that you will write back, use `--halt`.
* **A read that fails can leave the debug port stuck (tan-cli#1749).** When `read`, `dump` or
  `boot-list` fails and the core was attached, the message says that the next connection may reset
  the board, also Linux. If it cannot connect, run `tan reset`, which freed a stuck port 5 of 5 times and
  restarts Linux too; a power cycle is not needed. Failed reads of `0x0`, SRAM0 and MRAM did not leave
  the port stuck on the board (7 failed reads).
* An access port
  that contradicts the claimed core (`--core`, else the manifest's selected slice) is
  `probe.core-mismatch`.
* **The core name picks the access port (tan-cli#1641).** On an attaching session
  (`identify --attach`, `read`, `dump`, `regs`) with a claimed core (`--core`, else the manifest's
  selected slice), tan pins that core's Ensemble E8 AHB-AP before `connect`: M55-HE
  `0x00300000`, M55-HP `0x00200000`. `data.apPin` is `{address, source, silicon}`:
  * `source: "silicon"` -- the manifest's part resolves to `alif:ensemble:e8`: pinned. The
    part comes from the alp-sdk metadata for the manifest's SKU, else from the manifest's own
    `hw_info.silicon`, so no alp-sdk checkout is needed (tan-cli#1679). If both name a part
    and they differ, tan refuses with `probe.part-conflict` before any spawn.
  * `source: "core-name"` -- there is **no** manifest: the core names are the Ensemble's,
    so the core alone picks the E8 AP. If it still lands on the other core, the
    `probe.core-mismatch` message names `--build-root`.
  * `source: "part-unresolved"` -- a manifest has no `hw_info.silicon` and names a SKU tan
    cannot resolve (no alp-sdk metadata found, `--sdk-root` names one): **no** pin, tan does
    not assume an E8. The
    `probe.core-mismatch` message names `--sdk-root`, and `regs` refuses
    (`probe.part-unresolved`) before any spawn.
  * `source: "scan"` -- a known other part: J-Link's own scan, `address: null`.

  Without the pin J-Link attaches to the first M55 it finds, which on an E1M-AEN803 running
  an HE image is the HP, and `--core m55_he` was refused with `probe.core-mismatch`.
* **A DP-level SW-DP gate before a risky attach (tan-cli#1641/#1642 review).** A core-name
  pin, any HP pin, and every `regs` first read the SW-DP ID at DP level (no `device`, no
  `connect`, no AP), and must see the manifest's `expect_dpidr`, else the E1M-AEN SW-DP
  `0x4C013477` (`data.dpGate: {dpidr, required, match}`; `identify --attach` uses its own
  DP-level read). Otherwise `probe.dpidr-mismatch` / `probe.dpidr-unread` and nothing
  attaches. **An HP pin can still reset the board:** with the HP powered off J-Link finds no
  core at `0x00200000`, and its own connect-under-reset fallback pulses nRESET, rebooting a
  board that runs an HE image (tan-cli#1606). The DP gate only proves the board is an AEN;
  use `--core m55_hp` only when the HP is known to be powered. With no manifest, the E8
  access-port map is **assumed** for any part whose SW-DP answers `0x4C013477`: the gate
  cannot tell an E8 from another Ensemble behind the same SW-DP ID.
* No `tan probe` session reads an address in `0x50000000`-`0x5FFFFFFF`, not for a check of its own
  either (tan-cli#1749), and `read` and `dump` refuse the whole range.
* `jlink_speed` is a number in kHz above 0 (default 4000), also for `tan flash`. tan refuses `0`, a negative
  number, `auto` and `adaptive` before it starts J-Link.
* The manifest's selected slice supplies `jlink_serial` / `jlink_speed` / `jlink_device`
  whether or not `expect_dpidr` is armed. Several slices that pin different serials need
  `--core`. A part-number `jlink_device` is replaced by `Cortex-M55` and the report says so
  (`jlink.device`, `jlink.deviceSubstitutedFrom`).
* The envelope's `scripts` hold the exact text sent for each probe session, including the
  `exec DisableAutoUpdateFW` first line; `guard.script` is the `ShowEmuList` verification
  that runs before each of them. The full transcript, each `ShowEmuList` verification
  included ahead of the session it guarded (tan-cli#1606), is written to
  `<build_root>/flash-logs/probe-<verb>-<ts>.log` (`$XDG_CACHE_HOME/tan/probe-logs`, else
  `~/.cache/tan/probe-logs`, when there is no build root; the oldest are pruned) and reported as `transcriptPath`. Temp scripts are `tan-probe-*.jlink`.

## `tan probe boot-list`: which programs a board starts (tan-cli#1696)

```sh
tan probe boot-list [--core m55_he|m55_hp] [--probe-usb-path <bus-port>] [--jlink PATH] [--build-root DIR] [--sdk-root DIR]
```

**It can restart a board whose M55 cores are off** (see below). It reads the boot list (ATOC) of an
E1M-AEN board from its MRAM and prints one line for each entry. With one board connected no option
is needed. tan sends no write, halt or reset. When the core crashed or restarted during the read, the
result can be wrong; then there is also the warning `probe.read-unreliable`
([details](#tan-probe-read-only-j-link-identity-and-memory-read-tan-cli1406)).

```
DEVICE: device configuration, not a program, stored at 0x8057FE50 (312 bytes)
ALP-HE: core M55_HE, stored at 0x80010000 (171292 bytes), runs from there, starts at boot
The boot list names 1 program to start at boot: ALP-HE.
tan found no damage, and the signatures of all entries are valid. Not checked: whether the chip accepts the signing key; the stored bytes of ALP-HE (outside the memory that tan read, compressed or encrypted).
```

**Why it can restart the board.** The memory can only be read with `connect`, which attaches a CPU. A
running program keeps running then. But when J-Link finds no core, for example because both M55
cores are off on a board that runs only Linux, it connects under reset: the board starts again and
a running Linux is cut off. tan reports that as `probe.connect-under-reset`. The first session has
no `connect`, so a board with another chip ID is never touched.

* **Sessions.** Three J-Link sessions, each after the usual check of the probe: the chip ID (no
  `connect`); the last 16 bytes of the region, which say where the package starts; then the package
  and the 16 bytes again. The chip ID is checked in each session. When the 16 bytes are not the same
  every time, the result is "could not be read reliably". Retries, time limits and `data.connection`
  are [those of `read`](#retries-time-limits-and-dataconnection-tan-cli1693).
* **Memory.** The package can start far below the `atoc` row: 475312 bytes were seen. Its start and
  size must end exactly at the end of the MRAM; other values are not read, and then tan reads only the
  `atoc` row (32 KiB) to say what is wrong. tan reads the whole package, not only the entries,
  because the certificates, which hold the addresses, are spread over it.
* **Which region.** From the alp-sdk metadata of the module that the build names. Without a build tan
  takes all E1M-AEN modules of the metadata, which must have the same region. No usable metadata is
  `probe.part-unresolved`, a build for another board is `probe.board-unsupported` (both exit 2, no
  J-Link is started), and another chip ID is `probe.dpidr-mismatch`.

| `bootList.state` | Exit code | Issue |
|---|---|---|
| `ok`: tan found no damage in what it checked | 0 | none |
| `empty`: the whole `atoc` row is `0x00` or `0xFF`. A failed read can look the same | 0 | none |
| `damaged`, also when there is no valid list: the last 16 bytes are blank, with other bytes before them | 1 | `probe.boot-list-damaged` |
| `unknown-format`: a value tan has not seen | 1 | `probe.boot-list-unknown-format` |
| `unreadable` | 1 | `probe.read-failed`, or the code of the failed session or chip ID check |

After `damaged`, run the command again to rule out a read error. If the result is the same, save the
memory with the `tan probe dump` command in the message. Then write a complete package with all
programs of this board. `tan flash` writes only the programs of your project, and others, for example
Linux, would no longer start. With `probe.read-unreliable` the list on the board may be fine: do not
replace it because of that result.

`data.bootList` has `state`, `reason` (`null` for `ok`), `region`, `packageAddress`, `packageSize` and
`entries`. A list that is `damaged` or `unknown-format` has entries only when the problem is in a
certificate or a stored program. `bootList` is absent when tan refused before the first session.
Each entry has:

* `name`, at most 8 characters: a longer name is cut in the list. `kind`: `program`,
  `device-configuration` or `unknown`. `core`: `null` when the list does not name one. `version`, `flags`.
* `start`: `boot`; `deferred` (another program starts it later); `load-only`; `none` (the list only
  says where it is stored; a boot loader can start it, as with a Linux image). A program that was
  disabled when the package was signed is not in the list at all.
* `address` and `size` of the stored program, `compressed`, `encrypted`. `runsInPlace`: `null` for an
  entry that the list neither loads nor starts.
* `loadAddressSecureEnclave`: where the program is copied to, **as the secure enclave sees the
  memory**. The M55 cores and J-Link use other addresses for the same memory. `null` when it runs in place.
* `imageCheck`: `match` or `mismatch` with the signed SHA-256, or `not-checked` for a program outside
  the bytes tan read, a compressed or an encrypted one.
* `signature`: `valid` when the signature of each certificate of the entry is valid and each key
  certificate names the key of the next one; `invalid`; or `not-checked` when a certificate has a
  header tan does not know (the list is then `unknown-format`). An entry without key certificates has
  only one signature.

**The checksum is not enough.** It covers only the header and the entries. A board with 150 wrong bytes
in a certificate of one entry had a right checksum, and both M55 cores stayed off. So tan also checks
the signatures, and that the stored bytes it read have the signed SHA-256. Each finding is `damaged`
with the name of the entry. Entries may be signed with different keys.

**The board can still refuse a list that is `ok`.** The first certificate of an entry must be signed
with a key that the chip accepts, and tan does not know which key that is. The image address after the
content certificate is not signed; tan finds a wrong one only when it read the stored program. The
output says what the list names, not what the board did start.

On an E1M-AEN803 with a healthy list of seven entries the command reported `ok` with J-Link V9.74 and
V10.16, with identical results and without a reset. Lists that are empty, damaged or in an unknown format
are tested with a fake J-Link and recorded data only.

## `tan probe regs`: halt, read the core and fault registers, resume (tan-cli#1642)

The `tan probe` verb that always halts (`dump` does it only with `--halt`). It replaces the raw OpenOCD / JLinkExe round-trip of an
M55 fault investigation: is the core asleep, locked up or halted, where is it, and what do
the fault registers say.

```sh
tan probe regs [--core m55_he|m55_hp] [--probe-usb-path <bus-port>] [--jlink PATH] [--build-root DIR] [--sdk-root DIR]
```

It takes the same probe selection, trusted J-Link, `ShowEmuList` verification and
access-port pin as `read`. Without `--core` it takes a core only when the build has one answer. Before
J-Link starts, a line on stderr says which core and why (`data.core` in the JSON output):

* a build with one M55 core that is not switched off: that core;
* a build with both: the one with a program of yours, when the other has only alp-sdk's stock program.

Otherwise it starts no J-Link and lists the cores (`probe.bad-argument`). That is also so without a build,
because then tan does not know which board to expect. A core that tan took is checked
like a named one: tan halts it only after J-Link is proven to be attached to it. To attach, J-Link may
reset the board, as with `--core` (`probe.connect-under-reset`).

`regs` also needs a part it can name (`probe.part-unresolved` for a
manifest SKU tan cannot resolve). `regs --core m55_hp` also needs a manifest whose part
resolves to `alif:ensemble:e8` (`--build-root`, plus `--sdk-root` if needed; with no
manifest it is `probe.bad-argument`): the HP's identity rests on the access-port pin
alone -- both M55s report CPUID `0x411FD220` -- so a pin merely assumed from the core name
is not enough to halt on. These refusals spawn nothing. Then three sessions:

0. **DP-level SW-DP gate, no attach.** `SWDSelect`, `SWDReadDP 0`: the ID must be the
   manifest's `expect_dpidr`, else `0x4C013477` (`data.dpGate`). Otherwise
   `probe.dpidr-mismatch` / `probe.dpidr-unread`, and nothing attaches.
1. **No halt.** `connect`, `mem32 0xE000EDF0, 0x1` twice (DHCSR), `exit`.
   Nothing is halted unless the banner shows the required SW-DP ID, CPUID `0x411FD220`
   (Cortex-M55), a Core-found AP on the claimed core and, for the HE, that J-Link used the access
   port that tan gave it. Any miss is
   `probe.core-mismatch` (or the DPIDR codes). A J-Link connect-under-reset fallback in
   this session, or S_RESET_ST (DHCSR bit 25) in either sample, is
   `probe.regs-reset-detected`: the core's state is no longer the one asked about, so
   nothing is halted. S_RESET_ST stays set until it is read, so one earlier reset or power-on is
   enough. The message names the next step: run `tan probe regs` again, and only if the message comes
   again, flash the board again or, on an Ensemble E8, run a program that is known to be good with
   `tan flash --ram`.
   Both destroy the state that you want to see. DHCSR not read twice is `probe.read-failed`.
   `state.dhcsr` reports both samples decoded (`halted`, `sleeping`, `lockup`, `retiredSinceLastRead`,
   `resetSinceLastRead`, `debugEnabled`) and `state.resume`.
2. **Halt, read, resume.** `connect`, `halt` (J-Link prints the register dump for it, so no
   `regs` is sent), DHCSR, then `mem32` of ICSR + VTOR
   (`0xE000ED04`), CCR (`0xE000ED14`), SHCSR + CFSR + HFSR + DFSR + MMFAR + BFAR
   (`0xE000ED24`), CPACR (`0xE000ED88`) and DTCMCR (`0xE001E014`). Only when both
   DHCSR samples showed the core running does the script end with `go` and one more DHCSR read; a
   core that was already halted gets no `go` (`probe.left-halted`, info), but J-Link may let it run when
   its session ends. This session's banner is checked
   again (SW-DP ID, CPUID, AP); a refusal returns no registers. The size of the DTCM is compared too
   (tan-cli#1756): with the size of the other core, tan returns no registers
   (`probe.core-mismatch`), and the core runs again only if it ran before. The sizes
   come from the SDK metadata of the manifest's SKU, and without a manifest from the values that were
   measured on an E8. A size that cannot be read or fits no core changes nothing.

`data.attached` is `{state: {dpidr, ap, itcmVerdict}, regs: {dpidr, ap, coreProof}}`: the banner of
each attaching session (`ap` is `attached_core`'s shape, as `read.attached`; `itcmVerdict` is
`not-checked`; `coreProof` as in "Which core was halted" above). The report:

* `regs.core`: every hex `NAME = value` of the `halt` dump except the FP registers, named
  as J-Link prints them, upper-cased (`SP(R13)` / `R14(LR)` become `SP` / `LR`): PC, LR,
  SP, R0-R12, XPSR, EPSR, IPSR, MSP, PSP, CFBP, CONTROL, FAULTMASK, BASEPRI, PRIMASK,
  MSPLIM, PSPLIM, the ARMv8-M `_S` / `_NS` banked copies, FPSCR and CYCLECNT.
* `regs.fp`: FPS0-FPS31. `regs.unparsed`: `NAME = value` pairs whose value is not a hex
  word (`APSR = nZcvQ`), verbatim. Nothing the dump prints is dropped.
* `regs.ipsr` and `regs.exception` (from XPSR bits 0-8), `regs.scb` (the ten SCB words,
  raw).
* `regs.fault`: CFSR/HFSR/DFSR decoded, the same shape as `tan faultdecode --format json`,
  with DFSR.HALTED (bit 0) masked -- tan's own `halt` sets it, so it would make every
  healthy core read as faulted. `regs.fault.dfsrMasked` names what was masked; the raw
  DFSR stays in `regs.scb.DFSR`, and any other DFSR bit (BKPT, DWTTRAP, ...) still counts.
* `regs.dhcsrAfterHalt`, `regs.resumed`, `regs.dhcsrAfterResume`, `regs.missing` /
  `regs.optionalMissing` (MSP, PSP) and `regs.trusted`.

* A halt that did not land (one of `CPU could not be halted`, `Failed to halt CPU`, `CPU
  is not halted` in the `halt` command's own output, or DHCSR without S_HALT) is
  `probe.halt-failed` and returns no registers.
* A dump missing PC, LR, SP, XPSR, CONTROL (or a banked CONTROL) or an SCB word is
  `probe.regs-incomplete`; what was read is still returned.
* A connect-under-reset fallback in the halt session, or S_RESET_ST in the first DHCSR
  after the halt (a reset between the sessions: watchdog, Secure Enclave, another tool), is
  `probe.regs-reset-detected` with `regs.trusted: false`: the registers are post-reset.
  S_RESET_ST clears on read, so a DHCSR read J-Link makes during `connect` can hide it.
* **Whenever the halt session was meant to resume** and no DHCSR after `go` shows S_HALT
  clear -- the session crashed after attaching, its banner was refused after the halt, the
  halt failed, or DHCSR still shows S_HALT -- `probe.resume-unconfirmed` (warning) says
  the core may be left halted and names the recovery: a J-Link Commander `go` on the same
  probe, or `tan reset --probe-usb-path <bus-port>`. It is skipped only when the session
  shows no attach evidence at all (no `Core found` / CPUID banner line, no output after the
  `halt` echo, no DHCSR sample). A connect-failure line alone does not skip it: J-Link
  retries a failed connect and may attach on the next try. A session that died after
  echoing `halt` also counts as attached: its output may be lost.
* **The halt session is repeated only after a crash that is proven to have ended before the
  target** (see "Retries, time limits and `data.connection`" below). After any other crash, and
  after a time limit, the halt may have run, so it is sent once.
* **A JLinkExe session that ends with no target output** (the bench saw a SIGSEGV, rc=139,
  inside the emulator open, right after `S/N:`) is `probe.jlink-crashed` when its last try ends
  that way too: no `Script processing completed.`, no `J-Link>si` echo and no attach evidence,
  so nothing reached the target unless its output was lost. Because that verdict rests on
  MISSING output, a `regs` halt session meant to resume the core also gets a hedged
  `probe.resume-unconfirmed` naming how to check DHCSR (`mem32 0xE000EDF0, 0x1`, bit 17
  S_HALT) and resume. A crash after target output was seen is `probe.read-failed`, plus
  `probe.resume-unconfirmed` when a halt may have run.
* A refusal before any J-Link spawn (`probe.bad-argument`, `probe.part-unresolved`)
  carries no `guard`, no `connection` and no `transcriptPath`: nothing ran.

The scripts are held to `halt` and `go` beyond `read`'s verbs: no write, reset, erase or
load; every `mem32` address is in the System Control Space. The register-dump parser is pinned by a
JLinkExe V9.74 capture of an
E1M-AEN803 M55-HE halt session (`python/tests/fixtures/jlink_halt_m55_he_v974.txt`). The
two attaching `regs` sessions send `exec InhibitConnectRetries = 1`, like every `tan probe`
session that uses `connect` (tan-cli#1661). After a failed connect J-Link then connects
under reset once instead of twice, and that still resets the board: `probe.connect-under-reset`
and `probe.regs-reset-detected` apply unchanged. See "A failed connect still resets the
board" above for what was measured (one E1M-AEN803, J-Link V9.74).

## Retries, time limits and `data.connection` (tan-cli#1693)

`tan probe`, `tan reset`, `tan doctor` and `tan flash --ram` run J-Link through one module, so they
have one set of rules. `tan doctor` has no `data.connection`; its `jlinkConnection` check reports
the result. An ordinary `tan flash` and `--raw` differ, see
"[An ordinary flash and `--raw`](#an-ordinary-flash-and---raw)" below.

| Session | Used by | Repeated after | Tries | Time limit |
|---|---|---|---|---|
| `identify` | the `ShowEmuList` check, the DP-level read, the preflight of `flash --ram` | a crash | 3 | 75 s |
| | | a time limit, a probe that is missing or that J-Link could not open | 2 | |
| `attach` | the attach of `identify --attach` | a crash proven to have ended before the target | 3 | 180 s |
| | | a hang proven to be before the target | 2 | |
| `read` | `read`, `dump`, both reads of `boot-list` (also before a RAM load outside the TCM, and the one with the core halted), the core check, both sessions of `regs` that attach, the halt check (a failed halt has its own 3 tries, tan-cli#1743, and so has the one of `dump --halt`, and the look at the core in front of it when a value of DHCSR is no real one), the release and the console read of `flash --ram` | the same as `attach` | 3 or 2 | 300 s (`dump`: 900 s or more) |
| `ram-load` | the load of `flash --ram` | the same as `attach` | 3 or 2 | 900 s, or more for a longer `--wait` with `--watch` or a hold |
| `reset` | the pulse of `tan reset` | never | 1 | 180 s and the length of the pulse |

* A session that sends `connect` can reset the board, so it is repeated only after a crash or a
  hang that is proven to have ended before the target. The proof needs a selected probe
  (`SelectEmuBySN` in the script) and the echo of `exec DisableAutoUpdateFW`.
* All sessions, probe checks and waits of one command together take at most 900 s (a `dump` with
  a longer limit of its own and a RAM load: that limit and 540 s). With less than 60 s left tan starts
  nothing. A reset pulse, a RAM load and an MRAM write are never cut short for that, so tan starts one only
  when its whole time limit still fits. The write of `tan flash` does not follow these rules: it has
  no time limit (see "[When tan is stopped during a write](#when-tan-is-stopped-during-a-write)").
* tan waits 2 s before it repeats, and checks the selected probe again each time.
* Nothing is repeated once the wrong SW-DP ID, the M55-HP's access port, another probe or a
  connect under reset was seen, after a J-Link error that is not a crash, or when J-Link could
  not be started.
* At the time limit, when J-Link has ended (on Linux and macOS also with exit code 0), and when tan
  itself gets Ctrl-C, SIGTERM, SIGHUP or SIGQUIT, tan stops every program that J-Link or a wrapper
  script left behind. When one of them stays, tan starts no other J-Link in that command, because
  the first may still hold the probe (cause `jlink-not-stopped`; beside a session that succeeded, and in `--ram` also beside a failed one,
  the warning `probe.jlink-not-stopped`). After an interrupt tan says on standard error whether it
  stopped J-Link, or that J-Link had not started or had already ended; the transcript has it too.
  An ordinary `tan flash` that had started no J-Link at that moment says nothing about J-Link.
* Stopping J-Link while it reads memory can restart the probe and reboot the board: in 3 of 4 trials
  the probe left USB for 1 to 2 s, and the slowest one could be used again after 5.5 s. SIGTERM was
  no better than SIGKILL. So after tan has stopped a J-Link, it starts the next one only when the
  probe has come back and been on USB for 3 s without a break, or has not left it for 10 s. After 16 s
  it goes on, or reports the probe as lost.
  Where tan cannot see the probe on USB it waits 10 s. The message says that the board may have been
  reset.
* An `identify` session (the probe list or the chip's ID) has 75 s in all, also when it works. The start of
  a wrapper and the start of J-Link together must stay below that. Such a session took at most 3.6 s in
  400 trials, and the slowest start of J-Link on record took 49 s, on a host with a USB fault. With such a slow start a
  wrapper that needs more than about 25 s itself gets a time limit, and tan repeats the session once.
  J-Link V9.74 also printed the `S/N:` line of such a session and then hung. One hang with its repeat takes
  less than 120 s where J-Link starts at normal speed. A `dump` is not started when less time is left
  than it needs.
* `attach`, `read` and `ram-load` also end when J-Link has started, shows no sign of the target (no command
  that needs it, no `Connecting to target`, no SW-DP ID) and has printed nothing for 75 s. tan looks every
  5 s, and the 75 s count from the last output, so a slow wrapper or one that starts J-Link again takes none
  of them. While the number of USB transfers of the probe changes (`urbnum` in Linux's sysfs), J-Link is
  still at work, and tan waits up to 180 s. The cause is `jlink-hung`. The message names the J-Link version
  and says to run `tan reset` first, because it is not proven that J-Link never reached the board. A RAM
  load that is cut off leaves nothing permanent behind. A session that shows the target keeps its whole time
  limit, and so does one without J-Link's own first line, because a wrapper may print the output only at the
  end. V9.74 hung like this twice, right after its `S/N:` line; no hang of V10.16 is on record, so only V9.74
  and older ones get the advice to update. On a loaded computer the slowest good session took 19.662 s in
  all. A reset pulse and an MRAM write are never ended early.
* The output proves that such a hang was before the target: its last line is a complete one that J-Link
  prints while it opens the probe, also after the stop. As an extra condition the number of USB transfers
  must be the same for 5 s before tan stops J-Link. That number proves nothing alone, because a good session
  that sleeps has no transfers either. With both the outcome is `hung-before-target`, and the session is
  repeated once. Windows and macOS do not show the USB transfers, so tan repeats nothing there after a
  hang except `identify` sessions, which have no `connect`. An `identify` session ends after 75 s in all;
  it counts as such a hang only when it also printed nothing for 49 s, else as `timed-out`.
* A wrapper script must wait for J-Link to end. When a wrapper starts J-Link in the background and
  ends first, tan stops that J-Link after about 2 seconds, and also any other program that such a
  wrapper leaves behind.
* On Linux tan puts a marker, `TAN_JLINK_RUN_ID`, into the environment of each J-Link start and so
  also finds a J-Link that a wrapper moved to another session (`setsid`). It does not find one that
  runs as another user, or without that variable and outside the process group. On macOS, and on Linux
  when `/proc` belongs to another PID namespace, tan sees only the process group, so after a time
  limit or an interrupt it says that a J-Link may still run. On macOS with Python older than 3.13 it
  does not stop what a wrapper left behind when it ended, only reports it.
* On Windows J-Link also ends when tan itself is killed. On Linux and macOS it does not (SIGKILL).
* Every repeat is reported as `probe.jlink-retried` (info), also when the command succeeds: those of a
  session, of the probe check before it (also in `tan reset`), and those a wrapper made by itself (it
  exits with 7 when all of them crashed, or its output shows several J-Link starts). When only the look at
  the USB list was repeated, the message says "tan checked USB again". One exception: when the repeats of
  `dump --halt` do not help, the error itself names them. The state of the core and the halt each count on
  their own.

**The same probe all the way.** Before each session tan reads the USB device list, lets J-Link list
its probes, and reads the USB device list again. With no probe listed it refuses. It keeps the serial
number of the first listing, selects that probe in every session, and compares it with the `S/N:` line
of the session and with `TAN_PROBE_ISOLATED_USB_PATH=` of a wrapper. Another probe is a failure
(`probe-changed`), also when J-Link itself succeeded. `tan reset` with a reserved place leaves out the
listing (see [reset.md](reset.md)), and nothing else. Other probes may come and go on USB, as long as the
selected one stays and no second one has its serial number. `data.probe.serial` is the serial number
that tan used.

A read without an `S/N:` line may go on. A reset pulse without one succeeds with the info
`reset.probe-not-confirmed`.

**Firmware of the probe.** The first line of every script is `exec DisableAutoUpdateFW`. tan stops when
J-Link refuses it. V9.74 and V10.16 answer a rejected `exec` with a line that starts with `ERROR:` and
still end with exit code 0. As a precaution, `(returned: N)` with a negative N, a line that starts with
`FAILED`, and `Unknown command` count as a refusal too. Any other answer with `(returned: N)` and N other than 0
gives the warning `probe.firmware-block-unconfirmed`: tan does not know what it means, so it cannot confirm
that the probe's firmware is protected. The command goes on and its exit code stays the same.

`data.connection` is there whenever tan selected a probe or looked for J-Link:

* `cause`: `null`, or why the last session failed: `no-probe`, `several-probes`, `probe-lost` (it
  was there, and USB or J-Link does not list it any more), `probe-not-opened` (it is there, but J-Link
  could not open it), `probe-changed`, `probe-busy`, `no-target-power` (the target voltage is below
  1.0 V), `chip-not-answering` (J-Link shows that the read of the SW-DP ID failed: no board, a board that
  is switched off, or the debug cable; when tan just finds no ID in the output it is `null`),
  `core-unreachable` (also when `identify --attach` ended well but shows no core),
  `wrong-chip`, `not-identified` (writes only), `jlink-crashed`, `timed-out`,
  `jlink-hung` (ended early, without a sign of the target), `firmware-block-failed`,
  `jlink-not-started`, `jlink-not-stopped` or `jlink-missing`. When tan does not know the reason it is `null`,
  for example for a probe on USB that J-Link does not list. It is also `null` when J-Link is too old to write
  the chip: no session failed, and the message names the version (see "J-Link versions" below).
  `probe-busy` means that another program, such as OpenOCD, holds the USB interface of the probe. Two
  J-Link programs of the same user share a probe, and J-Link prints nothing about it, so tan cannot
  notice that. A wrapper that fails before it starts J-Link gives no cause either: the message says
  that it stopped and quotes its first line, and the transcript has the rest.
* `attempts`: every J-Link start and probe check, in order, as `{session, kind, attempt,
  outcome, returncode}`. `returncode` is `null` in a row for which no J-Link ran: tan stopped at the
  USB list, J-Link could not be started, or an earlier J-Link may still run.
* `transcriptPath`: the file with every script and its output, or `null`. It is also kept after
  Ctrl-C. tan removes the oldest files of a command beyond 10, but none that is less than a day old.
  When the file cannot be written, `data.transcriptError` says why.

The error message states the cause and the next step, for example: "The probe works, but the
board has no power (target voltage 0.0 V). Switch the board on, check the debug cable and run the
command again."

**J-Link versions.** tan ignores lines of J-Link output it does not know, such as the result line that
V9.88 and later print after `exec`. A line it needs and does not find counts as "not proven",
never as a success. When J-Link crashes and its version is known to be bad, the message says what to
install (V9.74 crashes now and then when it opens the probe). `tan doctor` warns about such a version
before that happens.

tan refuses one thing: an ordinary `tan flash` or `--raw` to an Alif E4, E6 or E8 with a J-Link older than
V8.84. SEGGER's release notes name V8.84 as the first with internal flash programming for these chips.
tan reads the version from its first list of the probes and from every halt check before the first write
session of an entry, and stops with `flash.probe-verify-failed`. The halt check matters when tan sees no J-Link on this PC
and you select none, as with a wrapper to another PC: then there is no list. The flash loaders are in
J-Link's DLL, so its version counts (`DLL version`), and Commander's only when J-Link prints none for the
DLL. A newer version, or one that tan cannot read, is never refused. For the other
Ensemble chips the release notes name no first version, so tan refuses none there. Install V9.46 or newer:
it is the oldest version that worked on an Alif E8 at Alp Lab. Whether a version between V8.84 and V9.46 can
write the MRAM was not measured, so `tan doctor` only warns about it. `--ram`, `tan probe` and `tan reset` write no
MRAM and have no such limit.

### An ordinary flash and `--raw`

These start J-Link in the same way, but their write must never be cut off. So not all of the rules above fit.

* **`data.connection` lists every J-Link start** of the run, in the order they ran, also the lists of the probes
  and the write. The names are `probe check before <session>` (the first one: `probe check before flash`),
  `chip ID check`, `other core check`, `other core halt`, `other core release`, `halt check`,
  `boot list read`, `MRAM write` (kind `mram-write`), `boot check` and `read-back`. A session after one of the same
  name that did not end well has the next number in `attempt`. That is also so when old data had
  changed and tan writes a second time: the first write session wrote nothing. `cause` is about the last session. It
  can also be there beside `ok: true`, when a check after a good write failed. `transcriptPath` has all
  of them in one file; the other transcripts in `entries[].jlink` have one session each.
* **The list of the probes** follows the rules above: 75 s, 3 tries after a crash, 2 after the time limit or when the
  probe is missing on USB or J-Link could not open it. Another probe may come or go meanwhile. When all
  tries fail the code is `flash.probe-verify-failed`, and the message names the cause. When a session takes
  longer than 10 s, or tan tries again, it says so on standard error. A repeat is also in
  `jlink.sessionRetries`. Tries count for one entry.
  - **Another probe than in the list before** stops the run before its next session, also between two
    entries (`flash.probe-verify-failed`, cause `probe-changed`). Without a selected serial number, tan compares
    the lists, so this works also where tan cannot see the USB devices. A probe that comes back is fine.
  - **Behind a wrapper script** the list must show its end, as every other session. Without a proof (255 after a
    lost connection, output that was cut off, the time limit) tan does not read the list again and starts no
    other entry. After a crash it reads the list again only when the wrapper prints `TAN_JLINK_STARTS=<n>`
    and passes on J-Link's output, and that output breaks off before J-Link reached the board. The exit
    status does not count: 139 alone, or a crash whose output the wrapper hides, is no proof.
* **The chip ID check** has 75 s, and runs again only after a crash of J-Link, up to 3 times in total. A wrong chip, no
  ID, the time limit, or an end that is not proven stops the flash at once.
* **The halt check, the read of the boot list, the boot check and the read-backs** follow the rules of `read`
  above: 3 tries after a crash and 2 after a hang, each only when it is proven to be before the board, and
  300 s. A read-back has 900 s, because it can read all of the MRAM. A long read of the boot list at a low
  `jlink_speed` has more than 300 s. J-Link that prints nothing for 75 s and shows no sign of the board
  counts as hung (180 s while it still uses the probe on USB). "When J-Link crashes in a session that
  writes nothing" in [After a failed write](#after-a-failed-write) has the one exception.
* **The serial number is pinned:** where tan cannot see the USB devices, it takes the one that the list of
  the probes showed and sends `SelectEmuBySN` in the sessions that read. The script of the write stays as it is.
* **After a write that is not proven good** tan stops no J-Link, also none that only lists the probes. It
  starts the next one only when the end of the one before is proven. Otherwise it stops, and the next tan
  command says `flash.jlink-still-running`.
* **A write session is never repeated and has no time limit.** The flash as a whole has no limit
  either, only each session has. Before the write, a normal run needs some seconds. The longest wait there:
  about 3 minutes for each list of the probes, 75 s for the chip ID check, and 5 minutes for the halt check.
  With the lists before them that is about 15 minutes. A halt that fails can take three checks, and a boot
  list that is not good up to two more reads and a second halt check, each with its own list.
