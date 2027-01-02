<!-- SPDX-License-Identifier: Apache-2.0 -->
# Commands, SDK selection and Alp Platform releases

Reference for the commands in the [README](../README.md#common-commands), how `tan` finds an SDK, and Alp Platform pinning.


| Task | Command |
| --- | --- |
| Create a project | `tan init --name my-app` |
| Check a project | `tan validate` |
| Build firmware | `tan build` |
| Build and run or flash | `tan run --flash` (some flash methods also need `--confirm`; see the quickstart) |
| Show what a flash would write | `tan flash --dry-run` |
| Flash an existing build | `tan flash` (some flash methods also need `--confirm`; before an Alif Flow D write that can stop another program on the board from starting, tan asks; `--atoc-unqueryable` says yes in advance, for a run without a terminal and for every chip other than the Ensemble E8; a Flow A slice refused by the `alif_flash` runner's ATOC guard takes `--replace-atoc` instead — see [SETOOLS setup](setools.md)) |
| RAM-run an AEN image over J-Link (no MRAM write) | `tan flash --ram --confirm` (see the note below on `DEMCR.TRCENA`) |
| Read the attached SW-DP / core, or a few words of memory (read-only J-Link) | `tan probe identify`, `tan probe read 0x80010000 4` (see [`tan probe`](setools.md#tan-probe-read-only-j-link-identity-and-memory-read-tan-cli1406)) |
| Save a memory region to a file (read-only J-Link) | `tan probe dump 0x80010000 0x4000 --out he_slot0.bin` (the length is in bytes; `tan flash --raw he_slot0.bin@0x80010000` puts it back). When the core crashed or restarts all the time, tan writes no file: add `--halt`, which stops the program for the read and tries up to 3 times to halt the core |
| Show which programs an E1M-AEN board starts (read-only J-Link) | `tan probe boot-list` (see [`tan probe boot-list`](setools.md#tan-probe-boot-list-which-programs-a-board-starts-tan-cli1696)) |
| Halt a core, read PC/LR/SP/xPSR/CONTROL and the SCB fault registers, resume it | `tan probe regs --core m55_he` (see [`tan probe regs`](setools.md#tan-probe-regs-halt-read-the-core-and-fault-registers-resume-tan-cli1642)) |
| Pulse nRESET once through J-Link (no flash, no halt) | `tan reset --probe-usb-path 3-4.2` (see [`tan reset`](reset.md)) |
| Inspect firmware size | `tan size` |
| Create an image | `tan image` |
| Remove build output | `tan clean` |
| Generate configuration files | `tan generate` |
| Check the host setup | `tan doctor` |
| Start a serial monitor. Without `--port`, tan uses the only USB serial port and names it; with none or several it lists them and stops. `--send` and `--break-uboot` always need `--port` | `tan monitor`, `tan monitor --port COM7` (see [which port is used](monitor.md#which-port-is-used-without---port-tan-cli1693)) |
| Record the serial console headlessly, with input and baud change | `tan monitor --capture --port rfc2217://gw:4001 --send v --reopen-at 23040 --on STOP` (see [monitor capture](monitor.md)) |
| Generate debugger settings | `tan debug-config` |
| List examples and presets | `tan examples`, `tan presets` |
| Explain resolved project settings | `tan inspect` |
| Explain a template or generation target | `tan explain` |
| Show help | `tan <command> --help` |

`tan generate` checks `board.yaml` first. If the board is wrong, it exits 2 with
the diagnostics `tan validate` reports and writes nothing. The targets
`ipc-contract-h` and `os-topology` skip this check, and `carrier-netlist` and
`composed-route-table` run only its first stage. If the check cannot run on your
alp-sdk, the files are still generated, with the warning
`generate.board-not-validated`. Validator warnings are not shown; run
`tan validate` for those.

`tan build` and `tan run` make the same check before they write a file or start a
tool, `tan build --materialise` included. A wrong board exits 2 with the
`validate.*` codes `tan validate` reports, each finding led by
`path:line:column` where the validator names one, with the path as given or
relative to the current directory. Boards that used to stop
at exit 1 with `build.plan-unavailable`, such as an unknown key, SKU, `preset:` or
`hw_rev`, now stop there instead. A `diagnostics.link: itcm` board keeps its
`build.link-itcm-*` code. If the check cannot run on your alp-sdk, the
build goes on with the warning `build.board-not-validated`, which stays in the
result even if the build fails later; an error shown beside it comes from a
later step, not from the validator. `tan build --plan-from` and
`tan build --board` skip the check, because they do not plan a `board.yaml`.

If tan's validator refuses a board that your alp-sdk's own validator accepts, set
`TAN_VALIDATE_ENGINE=subprocess` for `tan build`, `tan run` or `tan validate`: the
check then runs that alp-sdk's `scripts/validate_board_yaml.py`. A refusal says so
with the warning `validate.sdk-validator-newer` when the two may differ. For
`tan build` and `tan run`, that alp-sdk's refusal of every `diagnostics.link` board
is not counted: only tan's planner implements the link, and judges it.

When a project's `build/system-manifest.yaml` names more than one debug
target class (e.g. a `yocto` A-cluster slice beside a `zephyr` M-core slice),
`debug-config` exits 2 with `debug-config.target-kind-ambiguous`; pass
`--target-kind <zephyr-mcu|baremetal-mcu|yocto-userspace|native-host>`, or
`--core <core_id>` to narrow to one slice. A multi-core SoM whose cores all
share one target class (e.g. two Zephyr cores) is unaffected -- the classes
fold to one and no flag is needed.

`tan --help` is the authoritative list. Beyond the commands above, the surface
includes `bootstrap`, `doctor`, `validate`, `generate`, `examples`, `sdk`,
`monitor`, `probe`, `reset`, `scaffold`, `completion`, `diff`, `pinmux`,
`inspect`, `trace`, `support-bundle`, `kconfig`, `faultdecode`, `model`, and
`new-som`. `tan probe identify` / `tan probe read ADDR [WORDS]` /
`tan probe dump ADDR LENGTH --out FILE` / `tan probe boot-list` is a read-only J-Link inspector (tan sends no write, erase, halt, reset or run; only
`tan probe dump --halt` halts the core for the read and lets it run on). J-Link can let a
halted core run when its session ends, see [setools.md](setools.md#tan-probe-and-a-halted-core). `tan probe regs
[--core m55_he|m55_hp]` halts the core, reads its core and SCB fault registers and
resumes it only if it was running; it writes and resets nothing. `identify` reads the
SW-DP ID at DP level with no CPU attach; `identify --attach`, `read`, `dump`, `boot-list` and `regs` attach a CPU,
and if that attach fails J-Link may fall back to connect under reset, which pulses
nRESET (`probe.connect-under-reset`). `migrate`, `lock`, and `quality` forward to their
corresponding `west alp-*` commands: `migrate` requires `--check`,
`--preview`, or `--apply`; `quality` requires `--profile`. The other
commands run directly in `tan`.

`tan model` has nine subcommands: `build` (compile `board.yaml` `models:` into
`.alpmodel` packages), `doctor` (NPU-compiler toolchain availability), `check`,
`list` (declared models next to what is already built), `zoo` (the SDK's model
zoo; `--sku` filters to a SoM), `add <id>` (add a zoo model to the project),
`prep <model.onnx>` (INT8-quantize with an accuracy report), and `run
<model.onnx>` / `ab <model.onnx>` (time a host reference run, or compare two
models). `run` and `ab` take `--device` to also report the on-device tier,
from `--capture FILE` or live (a RAM-run of the built `diagnostics.link: itcm`
project; the live form replaces the running image and needs `--confirm`). Run `tan model
--help` for every flag.

`tan model ab --device` also compares the measured energy.
`comparison.energyDeltaMjPerInference` is measured B minus measured A in mJ per
inference, so a positive number means that A measured lower.
`comparison.energyDeltaResolved` says whether that difference is above the measurement
noise, and the text output names the model that needs less energy only when it is `true`:

- `true`: the difference is larger than 3 standard errors, that is
  `3 * sqrt(spreadA^2 / pairsA + spreadB^2 / pairsB)`. The spread is `energy.spreadMj` and
  the pairs are the entries of `diagnostics.energyWindows` of each side.
- `false`: the difference is not larger than that, so it can be noise.
- `null`: not known. Either there is no difference to check, or a side has only one
  measurement pair; at least 2 pairs on both sides are needed.

`comparison.energyDeltaReason` says why a field is `null`. tan reports no difference (`null`) when a
side has no energy value, a value below the measurement noise or a value that is not above
zero, or when the two were measured on different supply rails. Without `--device` no energy is
measured, so the difference is always `null`.

`tan clean --build-root PATH` takes the same PATH as `tan build --build-root` (the
project tree, relative to the current directory) and removes `PATH/build`; it
refuses a target that holds a `board.yaml`.

`tan flash`, `tan size` and `tan image` accept `--build-root PATH` to read the
`system-manifest.yaml` from a build root other than `<project>/build`, the same
root `tan build --build-root` wrote to.

With `tan build --build-root PATH`, the generated files (`alp_sysbuild.conf`,
each core's `alp.conf`) are written under `PATH/build` and the `west build`
arguments that name them point there too; the app sources still come from the
project. The plan names these paths with the `${BUILD_ROOT}` token, which
stands for the plan's `buildRoot` under PATH, or under the project when no
`--build-root` is given.

tan never moves a path in a plan. A plan file (`--plan-from`) from an older
alp-sdk names the generated files as `${PROJECT_ROOT}/build/...`, or as an
absolute path in the project. It builds in the project as before. With a PATH
that is not the project, the build stops with `build.plan-literal-build-root`
before anything is written: create the plan again with a newer alp-sdk, or
build without `--build-root`. A plan with the token stops with
`build.plan-mixed-build-root` in the same case when the project uses a file of
your own in its build folder, for example `key_file: build/keys/k.pem`. The
message names the file: move it out of the build folder, change its path in the
project and create the plan again, or build without `--build-root`. An older plan whose `buildRoot`
is `.`, or one with absolute build paths whose project cannot be found, is
refused too. A `buildRoot` that is rooted, drive-qualified or climbs out with `..` gives
`build.plan-invalid`; for an older plan only when PATH is not the project.

`tan build --plan-from FILE --execute` (and a plain `tan build` or `tan run`)
writes `build/system-manifest.yaml` from the plan's `boardYaml`. A relative
`boardYaml` is looked up under the SDK root, the build root and the current
directory. It must be the same file as the board.yaml the build uses (from
`--board-yaml`, `--project` or the current directory), else the build stops
with `build.plan-board-yaml-mismatch`. If the lookups find several different
files, the one that is the build's own board.yaml is used. If it names no
file, the build's own board.yaml is used. With neither, or with several files
none of which is the build's own, it stops with
`build.plan-board-yaml-unresolved`. Both stop before anything is written.

Every build that runs its slices (`tan build`, `tan build --board`,
`tan build --plan-from FILE --execute` and `tan run`) must write
`build/system-manifest.yaml`. If it cannot, the build fails with
`ok: false`, exit 1 and the error `build.manifest-write-failed`, even when
every slice built. This happens when no alp-sdk root resolves, when the plan
has no `boardYaml`, when the planner cannot emit the manifest, or when the
file cannot be written. The previous run's `system-manifest.yaml` is removed,
so `tan flash`, `tan size` and `tan image` cannot use a stale one. If that file
cannot be removed either, the error says it is stale. `data.slices` still
reports each slice. `tan build --plan-from FILE` alone and `--materialise` run
nothing and write no manifest. For `tan run`, this error replaces the
`run.manifest-stale` that `tan run --flash` on a hardware target used to
report for the same failure (also exit 1). A `native_sim` `tan run` whose
manifest write fails now stops at the build and does not run the executable.

After a Zephyr slice builds, `tan build` compares every `CONFIG_*` symbol passed
with `-D` or `--core-define` with the slice's final `zephyr/.config`. Zephyr's
Kconfig drops a symbol whose dependencies are not met; the build still succeeds
(`ok: true`, exit 0), and the warning `build.define-not-applied` names the core,
the requested value and the value it got. It adds Kconfig's unsatisfied
dependencies when this run's configure printed them; a rebuild that reuses the
existing `.config` does not print them again, and a sysbuild project with several
images leaves them out, because the output does not say which image they belong
to. In a sysbuild project a plain
`CONFIG_X` is checked in the main application's `.config`, and
`<image>_CONFIG_X` (for example `mcuboot_CONFIG_X`) in that image's. Not checked:
`SB_CONFIG_*`, a prefix that names no image, a slice that failed to build, and a
slice whose build directory is redirected with `-d`/`--build-dir`.

`tan build --board` does not run sysbuild. A project with a `sysbuild.conf` file
or a `sysbuild/` folder may use sysbuild to build more images, such as a boot
loader. The build still succeeds (`ok: true`, exit 0) but holds only the
application, so the warning `build.sysbuild-not-run` says not to flash it and
gives a `west build --sysbuild` command:

- It runs in the west workspace tan resolved and writes to its own folder there,
  `build-sysbuild-<app folder>`.
- It carries your `-D` args and the `EXTRA_ZEPHYR_MODULES` list tan passed to its
  own build.
- On Windows it is written for PowerShell. A value that PowerShell versions pass
  differently, such as one with a `"`, is left out and named in the warning; add
  it to the command before you run it.
- `-p auto` lets `west` empty that folder first when it holds a build of another
  board or project.

There is no warning when the west workspace sets `build.sysbuild`, because west
then runs sysbuild itself.

`tan flash` does not program the output of that command. How to program it
depends on the board. For E1M-AEN modules that carry the factory MCUboot,
alp-sdk's `docs/aen-provisioning.md` (section 0.5, Option B) writes the signed
application with J-Link; read its warnings first. It is for the M55-HE program,
at the address given there: do not write an M55-HP build to that address.
That section also names the signing key
such a module accepts. The command tan prints names no key, so add
`-D SB_CONFIG_BOOT_SIGNATURE_KEY_FILE=...` as that section says.

`diagnostics.console:` in `board.yaml` accepts `auto`, `ram`, `uart` and `alp`;
`alp` is an alias of `uart` and produces identical output.

`tan model check` statically screens a declared model's NPU eligibility with
no NPU toolchain installed. It reports `npu-eligible` | `cpu-certain` |
`undetermined` -- deliberately never `fits`, which is reserved for a real
compile or a bench measurement. For what those words do and do not claim, and
for the MAC-weighted `computeOnNpuPctMax` figure, see
[`docs/model-check-static-screen.md`](model-check-static-screen.md).

`tan flash --ram` (AEN Flow C) needs `--confirm`: it stops the program that runs now, and without the
flag tan loads nothing. It loads an ITCM-linked image over J-Link and runs it
without touching MRAM and without a reset: peripherals keep the state the previous
firmware left. The caches are the exception: tan switches them off and empties them before the load, as
after a reset, so an image built with `CONFIG_DCACHE=n` runs without the data cache. For that the core runs a small routine
of tan in its ITCM, which tan checks first. `ram.caches` has the
CCR register before and after that. When J-Link reports no cache size, or one that tan does not support, tan
leaves this out and warns with `flash.ram-caches-not-reset`. If the core is inside an exception when tan halts it, the run fails; run
`tan reset`, then retry (see [`docs/setools.md`](setools.md)). When tan's J-Link session ends it clears `DEMCR.TRCENA`
(bit 24), which stops the DWT cycle counter (`CYCCNT`) and ITM trace in the
running image about 10 ms after start, while the envelope still reports
`ok: true`. Firmware that reads `CYCCNT` or emits trace must set `TRCENA` again
after start, or the cycle counts it prints are wrong. Every successful `--ram`
run (and its `--dry-run`) carries the info issue
`flash.ram-debugger-detach-clears-trcena` as a reminder.

`--ram` works only on a part whose M55-HE access port was proven on a real module. Today that is the
Ensemble E8 (E1M-AEN801 and E1M-AEN803). For every other part, and when tan cannot tell the part, it is
refused with `flash.ram-port-unproven` before J-Link starts, with `--dry-run` too, because J-Link could
stop or overwrite the M55-HP. This also holds for `tan model run --device` and `tan model ab --device`;
`ab` checks both projects before it runs the first. No option passes it. Use `tan flash` without `--ram`
where it supports the part; that writes the flash memory. See "Which parts can be RAM-run" in [`docs/setools.md`](setools.md).

Without `--core`, `--ram` takes the program of the M55-HE, the only core that tan can RAM-run. One line
on standard error, before J-Link starts, and `data.ramSlice` (`core`, `app`, `artefact`, `stockProgram`,
`leftAlone`) name it, and the other cores and helper MCUs, which it leaves alone. When the M55-HE has
only alp-sdk's stock program and your own program is on another core, tan loads nothing and names both.

An image that needs memory outside the core's own ITCM and DTCM, for example a `.bss` in SRAM0, can
overwrite the memory of a Linux that runs on the A32 cores. For such an image tan reads the boot list
of the board before the load. When the list has a program for an A32 core, nothing is loaded and the
run fails with `flash.ram-memory-used-by-a32`. When the list does not tell, tan reads it again with the
core halted, and only that answer counts. When this one does not tell either, tan loads the image and
warns with `flash.ram-a32-unknown`. When the read itself fails or J-Link resets the board, nothing is
loaded. Memory that a program uses only by its address, such as the RPMsg buffers of `aen-alp-rpc`, counts
when the build's `zephyr.dts` names it (`zephyr,ipc-shm`, or the `memory-region` of an enabled node).
`ram.sharedMemory` has the details; see "Memory that Linux can use" in [`docs/setools.md`](setools.md).

With `--ram-console`, the console's verdict is reported as `ramConsole.result` (`pass`,
`fail` or `null`, with the deciding line in `ramConsole.resultLine`). A verdict line
starts with `RESULT PASS` or `RESULT FAIL`, optionally after one `[tag]` and one
`word:` tag, and is followed by the end of the line, white space, `:` or `(`. So
`RESULT FAIL: ...`, `[se] RESULT FAIL: ...`, `f2: RESULT FAIL (no buffer)` and
`[evkdemo] ENCODER: RESULT PASS -- ...` match; `RESULT PASSED` and a mention inside a
sentence do not. A Zephyr log-subsystem line (`[00:00:01.000,000] <inf> app: RESULT
FAIL ...`) is not a verdict either: print the verdict with `printk`. A `RESULT FAIL` line anywhere in the console fails the run with
`flash.ram-console-result-fail` and a non-zero exit, although the image was loaded and
ran (`ram.loaded: true`); otherwise the last `RESULT PASS` line makes it `pass`.
`result` reports what `ram_console_buf` holds when it is read: a ring buffer that
wrapped or was cut short can have lost the verdict (`null`). `tan model run --device` reads
the verdict itself and is not failed by it.

So that the text is from this image, tan clears `ram_console_buf` while the core is halted, directly
before the start, and reads it back. When this is not proven and the buffer has text, there is no
`result` and the run fails with `flash.ram-failed`. The same holds when J-Link had to reset the board to
read the console: the text can be from the program in the flash memory then. This also holds for
`tan model run --device`. Without `--ram-console` nothing is cleared; see
"The RAM console is cleared before the start" in [`docs/setools.md`](setools.md).

With `--ram-console` tan also checks whether the program crashed. When the core is in a fault while
the console is read, or in a kernel panic or a failed assert that the console text shows, the run
fails with `flash.ram-program-crashed` and exit code 1, although the load was good
(`ram.loaded: true`); `ram.coreAtConsoleRead` has the exception and the fault registers. This also
holds for `tan model run --device`, which saves the console text and names the file in the message
and in `flash.consolePath`. Without `--ram-console` and for a crash after the read tan cannot tell; see "A program that crashes after the start" in
[`docs/setools.md`](setools.md).

If the RAM console is read but holds no text, the run keeps `ok: true` and carries the
warning `flash.ram-console-empty`: the image was started, but its output was not seen. The
usual cause is an image that prints to the UART. A `board.yaml` project uses the UART
console unless `diagnostics.console: ram` is set; when the build's `.config` has
`CONFIG_UART_CONSOLE=y`, the warning names that setting.

A `--ram` run that needs no repeat has up to five J-Link sessions: the DPIDR preflight, the core
check, the halt check, the load and, with `--ram-console`, the console read. For an image outside
the ITCM and DTCM two short reads of the boot list come before the halt check. When nothing
was loaded, one more session can let the program on the board run on. They follow the rules
of `tan probe` and `tan reset` (see "Retries, time limits and `data.connection`" in
[`docs/setools.md`](setools.md)):

* The preflight always runs. It reads the chip's SW-DP ID without `connect`, so it cannot
  reset the board, and it is tried up to 3 times after a crash and twice after a time limit
  or a probe that J-Link lost. `jlink.preflightAttempts` counts these tries.
* All other sessions send `connect`, which can reset the board. They are repeated only after a crash
  that is proven to have ended before the target (below), up to 3 tries, and never after a time
  limit. So the image is never loaded twice. The halt check is also repeated when the core did not
  halt (see "The core is halted before the load session" in [`docs/setools.md`](setools.md)).
* When J-Link shows no sign of the target and prints nothing for 75 s, tan ends one of these
  sessions (after 180 s while J-Link still uses the probe on USB). The message names the J-Link version. Run `tan reset`, then run the command again. On Linux tan can prove
  that the hang was before the target; then it runs the session once more, also the load, and lists it in
  `jlink.preTargetHangRetries[]` (`session`, `attempt`, `jlinkVersion`).
* Nothing is repeated once another SW-DP ID or the M55-HP access port 0x00200000 was seen. An HP
  access port named by any attempt refuses with `flash.ram-core-mismatch`.
* The expected SW-DP ID is the build's `expect_dpidr`, else for an Alif Ensemble E8 the ID
  measured on that part, `0x4C013477`. When tan knows no ID for the part, it warns with
  `flash.dpidr-preflight-unarmed`, and the load must show the ID that the preflight read.
  `jlink.expectedDpidr` has the ID and `jlink.expectedDpidrSource` says `manifest`, `part` or
  `measured`.
* The output of the load must name the probe (`S/N:`) and the SW-DP ID, otherwise the run fails:
  without them tan cannot tell which board was loaded.

`data.connection` has the cause of a failure and every attempt. Its session names are `preflight`,
`coreCheck`, `trailer` and `bootList` (the boot list), `haltCheck`, `bootListHalted` (the boot list again, when
the first read did not tell), `ram-load`, `read` and, when
nothing was loaded, `release` (docs/setools.md, tan-cli#1743).
`ram.coreCheck.attempts[]` reports every core check (rc, verdict, access port, session error,
crash stage). `jlink.wrapperInUse` says that
`TAN_JLINK_WRAPPER` or `JLINK_RUN_PLACE` is set; tan makes the same retries with or without such a
wrapper (`jlink.crashRetriesBy: tan`).

tan places a crash before the target
only when JLinkExe's stdout shows it processing the script, every echoed command just
opens the emulator (`exec DisableAutoUpdateFW`, `SelectEmuBySN`, `USB`), no line shows
target access (`Connecting to target`, a SW-DP ID, an access port, a `Device "..."
selected` line), and the last line is a complete, newline-terminated line J-Link prints
while opening the emulator (`S/N:`, `Firmware:`, `Hardware version:`, `J-Link uptime`,
`Connecting to J-Link ...O.K.`, `License(s):`, `USB speed mode:`, `VTref=`). The bench's
JLinkExe V9.74 segfault right after the `S/N:` line is that case. A crash tan cannot
place counts as after the target. A load or console
read whose retry then fails in another way is not reported as passed on a retry. Each
retry of a crash before the target is listed in `jlink.preTargetCrashRetries[]`, and every failed attempt in
`jlink.failedSessions[]` and `ram.coreCheck.attempts[]` carries `crashStage`
(`before-target`, `after-target` or `null`). When the preflight's last attempt crashed
(a signal exit such as rc 139 or 134, or the wrapper's 7) and named no SW-DP ID, the run
fails with `flash.jlink-crashed`: the message names the rc, before or after target
access, and the kept transcript, with no wiring advice, and `jlink.crash` carries the
same facts.

All sessions of a run, failed attempts included, are in one transcript,
`<build>/flash-logs/ram_run-<core>-<UTC>.log` (`jlink.transcriptPath`). A refusal names it, and
a run that passed only on a retry warns with `flash.ram-session-retried`. tan does not print
J-Link's output while it runs.

Experimental (tan-cli#1372, off by default, pending a bench A/B): with `--ram-console`,
setting `TAN_FLASH_RAM_HOLD=1` keeps the load session open for the `--wait` window
(`... go; Sleep <wait_ms>; exit`, no halt after `go`, no DEMCR/DWT write) and the
following `ram_console_buf` reread session does not wait again. The session timeout
covers the wait, the envelope reports `ram.holdSession: true`, and the TRCENA info
issue then says the clear happens at session close, after the wait.

`--watch <addr>[:<words>][@<period-ms>]` (repeatable, `--ram` only) samples target
memory in the same J-Link session that starts the image, for the `--wait` window,
for example `tan flash --ram --confirm --wait 5 --watch 0x42002000@50`.
Reads are `mem32` only, spaced by J-Link `Sleep <ms>` (read-only on memory, but a register read -- FIFO, clear-on-read status, clock-gated block -- may have side effects); `words` defaults to 1 (max 64)
and the period to 100 ms (10..60000). The samples land in `data.watch[]` as
`{address, words, index, elapsedMs, values}`. J-Link prints no timestamps, so
`elapsedMs` is the scheduled offset after `go`, not a measurement (each read adds SWD
latency). A watched run does not sleep again before `--ram-console`. Refused before
any spawn, `--dry-run` included: an unaligned address, zero or more than 64 words, a
period outside 10..60000 ms, more than 8 watches or 2000 samples
(`flash.ram-watch-invalid`), and `0x50000000..0x5FFFFFFF`, the global addresses of the TCMs
(`flash.ram-watch-unsafe-address`): a live read there can leave the debug port stuck, or the core
unhaltable until a PIN reset. Use the local addresses of the M55-HE: its ITCM is at `0x0` and its DTCM at
`0x20000000`. Samples missing from the transcript come back
with `values: null` and a `flash.ram-watch-incomplete` warning (a distinct message when NO sample returned data). `ram.watch.spawnMs` is the wall-clock of the whole load J-Link spawn, including connect/halt/loadbin and any `--jlink` wrapper overhead (the board-farm shim adds about 45 s): an upper bound on the watch span, NOT a drift measure (J-Link prints no timestamps).

For Alif Ensemble MRAM flashing with SETOOLS, see
[`docs/setools.md`](setools.md). `tan flash` keeps the data beside the images in the 16 KiB
sectors that it writes, and saves the old data of these sectors on the PC first:
[The data beside the images](setools.md#the-data-beside-the-images). After an interrupted flash, run
the same command again: if the board has lost data, tan asks whether to put it back. A run that cannot
ask (`--non-interactive`, `--ci`, `--format json`, no terminal) writes nothing and prints the options
for the next run, for example `--old-data restore:1a2b3c4d`. Use that option for one run and not in a
fixed script: tan cannot see that another board is on the same probe
([Old data after an interrupted flash](setools.md#old-data-after-an-interrupted-flash)).
Until then, `tan reset`, `tan flash --ram` and a live `tan model run --device` or `ab --device` ask once before
they touch the board, because it may not start again after a restart. A run that cannot ask stops with
`flash.earlier-flash-open`;
`--allow-incomplete-flash` says yes in advance
([Restarting a board with an incomplete flash](setools.md#restarting-a-board-with-an-incomplete-flash-tan-cli1731)).
The write goes on when tan is stopped, for example with Ctrl-C or a closed terminal, but not when a
container or a service is stopped or the power goes away:
[When tan is stopped during a write](setools.md#when-tan-is-stopped-during-a-write).

With several J-Link probes, name the one of your board with `--probe-serial`, also when `tan flash` runs
[`west flash` with its `jlink` runner](setools.md#west-flash-with-the-jlink-runner-tan-cli1693). Without it, tan
lists the probes that it sees and writes nothing, and `--dry-run` ends with exit code 1.

### The JSON result of `tan flash --dry-run`

With `--format json`, an entry that `--dry-run` only previewed has `status: "ok"` and `rc: 0`, the same
as an entry of a real write, and the envelope has `ok: true` for both. There is no `dryRun` field. So do
not take `status: "ok"` as proof that something was written: look at the command that you started. When it
had `--dry-run`, nothing was written. The text in `message` (`would run ...`) is for people and can
change.

```json
{"kind": "slice", "id": "c1", "method": "zephyr_west_flash", "status": "ok", "rc": 0,
 "message": "would run west flash --build-dir <app>/./build --runner openocd"}
```

Without `--dry-run`, a write that needs a confirmation and did not get it has `status: "planned"`.

### Other writes: no time limit, and Ctrl-C ends them

This is for each write that is not J-Link's: an SD card or eMMC (`bmaptool`, `dd`), `west flash` with a runner
other than `jlink`, a CMake `flash` target, and the erase and write of `linux_mtd`.

- **tan does not end a write because of the time.** It cannot tell a slow write from a stuck one. After a bit more
  than a minute, and then every 5 minutes, it says on stderr that the write still runs, and for how long. With `dd`
  it also names the bytes written, when tan can see them.
- **A CI job needs its own time limit.** On a stuck device `tan flash` can wait for ever.
- **Ctrl-C, SIGTERM and SIGHUP end the write.** tan ends the tool that writes, says which device may be incomplete
  and what to do, and starts no other entry. It never repeats the write by itself. If the tool does not end, tan
  gives its process number: wait until it has ended before you run the command again.
- **A program that `west` or CMake started can go on writing.** On Linux tan ends it too, or names it with its process
  number when it runs in a session of its own. On macOS and Windows tan cannot see all of them, and says so. Make sure
  that none of them writes to the board before you run the command again.
- **With `--format json` the tool gets no input**, because nobody would see its question. Give the answer in
  `flash_args`, or run without `--format json`.
- **Exit codes:** after Ctrl-C 130, after SIGTERM 143, after SIGHUP 129. With `--format json` the exit code is 1 and
  the output has the issue `cli.interrupted`. After SIGTERM and SIGHUP it is the complete output, with
  `data.interrupted`.

## Which J-Link tan uses

`tan flash`, `tan probe`, `tan reset` and `tan doctor` find SEGGER's J-Link Commander
in the same way. The first match wins:

1. `--jlink PATH` (`tan doctor` has no such option).
2. `TAN_JLINK`.
3. `PATH`: `JLinkExe` first, then `JLink`.
4. The SEGGER install folders, newest version first (`JLink_V1016` before
   `JLink_V974`, `JLink_V968a` before `JLink_V968`): `Program Files\SEGGER`,
   `/Applications/SEGGER` or `/opt/SEGGER`. For a folder without a version in its name
   (`JLink`), tan reads the version from the files in it: the version information of
   `JLink.exe` or SEGGER's DLL on Windows, the name of SEGGER's library
   (`libjlinkarm.so.9.74.0`) elsewhere. When that fails, the folder comes last, and
   `tan doctor` says that it was passed over. Set `TAN_JLINK` to use it.

So an older J-Link on `PATH` is used although a newer one is installed. `tan doctor` then warns with both
versions and paths. To use the newer one, set `TAN_JLINK` to it or put its folder first on `PATH`. There
is no such warning for a wrapper script on `PATH`, because its J-Link can run on another PC.

A Java JDK ships a program with the same name on Windows, `jlink.exe`. tan never uses
it: on `PATH` it is skipped and the search goes on, and with `--jlink` or `TAN_JLINK`
the command stops with a message that names the JDK. `tan flash` then fails even with
`--skip-missing-tools`: the tool is not missing, the wrong one was named. `tan probe`,
`tan reset` and `tan doctor` also name a path that is a folder or no file.

A `JLink` on `PATH` counts as SEGGER's when SEGGER's library is in the same folder. A
`JLink.exe` without it, such as a package manager's shim, is skipped. `tan doctor` and
the "No J-Link binary was found" message name it; use `--jlink` or `TAN_JLINK` to run it
anyway. A wrapper script on `PATH` is accepted when it is named `JLinkExe`, or `JLink`
in exactly this spelling.

`tan doctor` starts Commander to read its version, which opens no probe, and to test the
connection to the board (the `jlinkConnection` check). It switches the automatic probe
firmware update off first. The test uses the probe and can disturb another program on it,
such as a debug session, so it does not always run: text output tests the connection;
`--format json`, `--ci` and `--non-interactive` do not and report `unknown`. Choose with `--connection` or
`--no-connection`. The test has not been tried beside another open debugger on the same
probe, so it is better to close that program first.
While a `tan flash` writes on this PC, doctor does not start Commander for the version and reports the info
`doctor.jlink-version-skipped`.

The test opens the probe and reads the target voltage and the chip's SW-DP ID, as
`tan probe identify` does: no connect to a core, no halt, no reset, no write. When the
project's build has a `jlink_serial` or an `expect_dpidr`, that probe is used and the ID is
compared. No probe, no power, a busy probe or another chip is a warning. With several
probes connected, tan lists them and tests none; choose one with `--probe-serial SN` or
`--probe-usb-path BUS-PORT`, which work as in `tan probe`. Either option also asks for the
test with `--format json`, `--ci` and `--non-interactive`, unless `--no-connection` is given. The core and the console are
not tested.

When the chip does not answer, tan also prints the target voltage that J-Link measured. It
does not prove that a board is connected or switched on: about 1.8 V was measured on a probe
without a board.

## Choosing an SDK

Most project commands find alp-sdk in this order:

1. `--sdk-root <path>`
2. the project's `.alp/sdk-path` pin
3. the user's default SDK pointer
4. a nearby `alp-sdk` checkout

Step 3 is one pointer shared across every project on the host and is
last-writer-wins: another project's `tan bootstrap` can repoint it. `tan`
warns (`sdk.global-default-foreign-project`) rather than resolving silently;
use `--sdk-root` or the project pin to be explicit.

Use `--sdk-root` when more than one checkout is nearby or when you want a
one-off override:

```sh
tan build --sdk-root /path/to/alp-sdk
```

For `tan build` and `tan run`, a relative `--sdk-root` or `--project` is
resolved against the directory you run `tan` in, not against each other:
`tan build --sdk-root alp-sdk --project alp-sdk/examples/peripheral-io/hello-world`
uses `./alp-sdk`. Paths written inside `board.yaml` (such as
`cores.<id>.app`) resolve against the project directory.

`tan build` records the selected alp-sdk in the build directory's CMake cache, as
the last entry of `EXTRA_ZEPHYR_MODULES`. Running `cmake <build-dir>` by hand
afterwards keeps that SDK, for every sysbuild image, even when the west workspace
holds another alp-sdk checkout. Building again with another `--sdk-root` replaces it.

To add your own Zephyr modules, set `EXTRA_ZEPHYR_MODULES` in the environment or pass
`tan build -D "EXTRA_ZEPHYR_MODULES=/path/one;/path/two"`. The older spelling
`ZEPHYR_EXTRA_MODULES` works in both places too. tan combines them into the one
recorded list. The SDK selected for the build is always last, so it wins over any
other alp-sdk in your lists; use `--sdk-root` to build with a different one. The
one exception is a `--plan-from` plan that sets its own list without that SDK: the
plan's list is kept as written.

If your application's `CMakeLists.txt` adds a module, use
`list(APPEND ZEPHYR_EXTRA_MODULES ...)` before `find_package(Zephyr)`. Do not set
the cache variable `EXTRA_ZEPHYR_MODULES` there: tan has already set it, so a plain
`set(... CACHE ...)` has no effect, and one with `FORCE` replaces the recorded list,
including the SDK.

Every `tan build` writes this list again. A value set by hand with
`cmake -DEXTRA_ZEPHYR_MODULES=...` or `cmake -DZEPHYR_EXTRA_MODULES=...` lasts only
until the next `tan build`. If a shell that runs `cmake` by hand exports either
variable naming a different alp-sdk, Zephyr uses that one.

`tan sdk list`, `tan sdk current` and `tan sdk remove <version|path>` work
today (`remove` refuses the active or pinned install, or a path outside the
cache root, unless `--force`). `tan sdk install` and
`tan sdk switch` are not implemented yet, so clone the SDK yourself and use
`--sdk-root` or let `tan init` write the project pin.

## Alp Platform releases

An Alp Platform release (`Alp Platform 26.11`, full version `26.11.0`) is a
dated, bench-validated set of component versions: alp-sdk, tan-cli,
alp-sdk-vscode and the GD32 and CC3501E bridge firmware. Each is defined by one
`platform.yaml` (schema `alp-platform-v1`) published as a release asset of
`alplabai/alp-platform`. Versions are `YY.M.MICRO[-rcN]` with the month never
zero-padded: `27.2.0` is accepted, `27.02.0` is refused and the message names
`27.2.0`. The first line is 26.11 (November 2026); a new line ships every one
to two months. Pinning is optional; a workspace without a pin behaves as before.

```sh
tan platform use 26.11         # latest GA MICRO of the 26.11 line
tan platform use 26.11.1       # an exact release (an -rcN is named in full)
tan platform use --manifest ./platform.yaml   # a local file, no network
tan platform list              # published releases, newest first (--include-rc for pre-releases)
tan platform show              # the pinned platform and each component's status
tan platform clear             # remove the pin
```

`list` prints the published releases of `alplabai/alp-platform`, newest first and
grouped by line, marking the pinned one; with `--format json`, `data` is
`{"releases": [{"version", "line", "prerelease", "published"}], "pinned": <version or null>}`.
A 403 or 404 while that repository is private means a `GITHUB_TOKEN` with read
access is needed.

`use` validates the manifest, then writes it byte-for-byte to
`<west topdir>/.alp/platform.yaml` (`<west topdir>` is the directory holding
`.west/`). It refuses an unknown `schema`, unknown top-level keys, and a
CC3501E `gpe_stamp` at or below its `gpe_floor` (flashing such a stamp
permanently bricks the bridge). `GITHUB_TOKEN`, when set, is sent with the
GitHub requests. `use` never writes firmware to a board, and never updates tan
itself: tan has no SDK-switching mechanism yet, so when the pinned alp-sdk
differs from the checkout, it reports the version to check out
(`git checkout v<version>`, then `tan bootstrap`) as a next step, and reports a
tan mismatch as a warning (`platform.tan-off-manifest`).

`tan doctor` reports the pin as `data.platform` (`null` when there is no pin)
and a `platform` check: `warn` when a component whose installed version tan can
read (alp-sdk, tan-cli) differs from the pin, `fail` when the pin is
unreadable or invalid. The other components report `status: "unknown"`.

