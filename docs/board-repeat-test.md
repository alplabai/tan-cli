<!-- SPDX-License-Identifier: Apache-2.0 -->
# The board repeat test

`python/scripts/board_repeat_test.py` runs `tan` many times against one real board and says
whether connecting and flashing are reliable. Run it on **Linux and on Windows**. It does not run
on macOS, where it is untested. A pass on both is [required before every tan
release](release-contract.md#the-board-repeat-test-must-pass-before-every-tan-tag).

| Stage | Command | Runs | Writes |
|---|---|---|---|
| `connections` | `tan probe identify` | 300 | nothing |
| `ram` | `tan flash --ram --ram-console --confirm` | 50 | the board's RAM |
| `flash` | `tan flash --readback` | 20 | **the board's flash memory** |

Four more runs are not counted: one `tan probe identify` before and one after the test, one RAM run
before the first counted one, and one flash before the first counted one.

The flash stage writes two different images in turn. J-Link can skip a write when the flash memory
already holds the same data, so 20 flashes of one image would prove only one write.

The RAM stage uses two programs in turn for a similar reason. Each prints its own name into RAM,
and tan reads it back. The text of an earlier program can still be there, so one program alone
would prove nothing. With two, the name that is read back can only come from the program that was
just started.

## What you need

* Python 3.12 or newer. The script needs no packages.
* The `tan` you want to test and SEGGER's J-Link software.
* One E1M-AEN801 or E1M-AEN803 module on its carrier board, with power and connected through its
  J-Link. Disconnect other J-Link probes. The RAM stage does not work with other modules: alp-sdk
  refuses to build a RAM program for them.
* For the flash stage, Alif's SETOOLS, with `SETOOLS_DIR` set (see [SETOOLS setup](setools.md)).
* A checkout of tan-cli, which holds the script. It uses files beside it.
* A checkout of alp-sdk that is set up with `tan bootstrap`, to build the projects.
* Four built projects: two that run from RAM and two for the flash memory.

**The flash stage replaces the program on the board and can replace its boot list.** The old
content is not saved. Use a board whose content you do not need.

**Use only the RAM projects described below. On a board that runs Linux, Linux can run from the
memory called SRAM0. A RAM program that uses SRAM0 crashes it, and such a crash has damaged the boot
data in the flash memory, so that the board no longer started
([tan-cli#1699](https://github.com/alplabai/tan-cli/issues/1699)).** The script therefore refuses a
RAM project with any part outside the core's own memory (ITCM and DTCM). It sees only the parts that
the ELF file lists. **It cannot see a buffer that a program puts at a fixed SRAM0 address**, such as
an address written in the code. That is why your own application is not suitable here.

First check that tan finds the board. This must end without an error and print the chip ID, for
example `dpidr=0x4C013477`:

```sh
tan probe identify
```

With several probes connected, tan lists them and stops. Disconnect the others, or add
`--probe-serial`, or on Linux `--probe-usb-path`, here and in every command below. If your bench
starts J-Link through a wrapper script, set `TAN_JLINK_WRAPPER` first (see
[One spawn, and what it proves](reset.md#one-spawn-and-what-it-proves)).

## Create the projects

Run this for each of `ram-a`, `ram-b`, `flash-a` and `flash-b`. `SDK` is your alp-sdk folder; use
E1M-AEN801 if that is your module.

```sh
tan init --template minimal-app --name ram-a --som E1M-AEN803 --sdk-root SDK
```

Replace `board.yaml` **in `ram-a` and `ram-b`** with this. The last two lines make a program that runs
from RAM.

```yaml
som:
  sku: E1M-AEN803
  hw_rev: r2
cores:
  m55_he:
    os: zephyr
    app: .
  m55_hp:
    os: "off"
  a32_cluster:
    os: "off"
diagnostics:
  link: itcm
```

Replace `board.yaml` **in `flash-a` and `flash-b`** with this. It builds the same source for both
Cortex-M55 cores:

```yaml
som:
  sku: E1M-AEN803
  hw_rev: r2
cores:
  m55_he:
    os: zephyr
    app: .
  m55_hp:
    os: zephyr
    app: .
  a32_cluster:
    os: "off"
```

**The flash projects need a program for both Cortex-M55 cores.** J-Link halts only one of them for a write,
and tan must hold the other one (tan-cli#1825). Without a program that core does not answer, tan has nothing
to hold, and the flash stage ends as "not tested". See
[The flash stage says "not tested"](#the-flash-stage-says-not-tested).

`os: "off"` switches a core off, so tan builds and writes no program for it. tan says in each flash which
cores are off (`flash.slice-skipped`); that is expected. Do not leave `m55_hp` out in a flash project: the
build then makes alp-sdk's stock program for it. Each flash would write that same data again, which proves
no write, and the test fails.

`hw_rev` is the hardware revision of your module, `r1` or `r2`. It is the last part of Alp Lab's
board number: `E1M-AEN-2626-R2` is `r2`. We have not checked whether this number is printed on every
module. If you cannot find it, ask the person who gave you the module or Alp Lab, and do not guess.
A programmed module also stores it in its EEPROM; alp-sdk's `docs/board-id.md` describes how a
program reads it.

Replace `src/main.c` in each project with this, and write **the name of the project's own folder**
in the text: `ram-a`, `ram-b`, `flash-a` or `flash-b`. The RAM stage looks for that name, and it makes
the two flash images differ. The program must not sleep: a sleeping chip cannot be read back.

```c
#include <zephyr/kernel.h>

int main(void) {
  printk("ram-a\n"); /* the name of this project's folder */
  while (1) {
    k_busy_wait(1000000);
  }
}
```

Then build each one:

```sh
tan build --project ram-a --sdk-root SDK
tan build --project ram-b --sdk-root SDK
tan build --project flash-a --sdk-root SDK
tan build --project flash-b --sdk-root SDK
```

## Run it

Linux:

```sh
python3 python/scripts/board_repeat_test.py --confirm --write-flash \
  --ram-project ram-a --ram-project ram-b --flash-project flash-a --flash-project flash-b
```

Windows (PowerShell):

```powershell
py -3.12 python\scripts\board_repeat_test.py --confirm --write-flash `
  --ram-project ram-a --ram-project ram-b --flash-project flash-a --flash-project flash-b
```

`--confirm` is only for the RAM stage. **The flash stage runs without `--confirm` and without
`--atoc-unqueryable`,** and tan must not have a question in any of its runs. A run with a question
stops with `flash.atoc-replacement-unacknowledged`, and the test does not pass. That happens when the
board starts another program that the flash projects do not have, such as Linux. Use a board without one.
With tan up to 0.9.0-rc5 the flash stage of this script always fails, because those versions do not hold the
other Cortex-M55. Test them with the script of their own version.

`tan flash` must also find alp-sdk. After `tan bootstrap` it does. If it reports
`flash.sdk-root-not-found`, add `--ram-arg=--sdk-root=SDK --flash-arg=--sdk-root=SDK`.

* `--tan PATH` tests another `tan` than the one on `PATH`.
* Without `--write-flash` nothing is written to flash memory. With it, the script first prints
  what it will write and where, and then starts without asking. It refuses to start when the two
  flash projects write different addresses or the same data.
* `--without-other-core` goes on with the flash stage when tan did not hold the other Cortex-M55. A result with
  this option never counts for a release, also when every flash held that core.
* `--stage connections` runs one stage alone. `--connections N`, `--ram N` and `--flash N` change
  the counts. The summary then says "PARTIAL, not a release test".
* On a bench with several probes, add `--probe-serial`, or on Linux `--probe-usb-path`. tan cannot
  find probes by USB path on Windows.
* Other tan options go through `--connections-arg`, `--ram-arg` or `--flash-arg`.
* `--help` lists the rest, such as the time limits. They are derived from tan's own limits in the
  checkout that holds the script, not from the program given with `--tan`. Use the checkout of the
  version that you test.

The summary names every option and changed limit, because such a run does not show that one board
works without options. When `--confirm` is the only option passed to tan, the summary says so. It adds
that nothing named a probe only when tan started J-Link itself in every run, and when `--tan`,
`--stage`, the numbers of runs and the time limits are the defaults. Otherwise it names what was
changed, or says that a wrapper script on `PATH` may have chosen the probe.

**How long it takes.** On an E1M-AEN803 and a busy Linux computer, 300 connections took about 12.5
minutes and 50 RAM runs about 9.5 minutes. The flash stage has not been measured yet. Try
`--stage connections --connections 10` first to see the time on your bench. The board and the probe
must not be used for anything else meanwhile. The script does not start
while another board repeat test of the same user runs on this computer, also when that one uses
another board. It does not notice other users, other computers or other programs.

**The RAM and flash stages do not start while an earlier `tan flash` of the board may be incomplete** (exit code 2).
tan could stop them with a question, in the flash stage also after the first write. `results.json` names the folder and
what to do; see [Restarting a board with an incomplete flash](setools.md#restarting-a-board-with-an-incomplete-flash-tan-cli1731).

**After the RAM stage the test program still runs on the board.** Reset or power-cycle the board to
start its own program again.

**Do not log off, shut down or let the computer sleep during the flash stage.** Closing the
terminal window does not stop a running flash, but logging off does.

**Ctrl-C** lets the current run finish, writes the summary and marks it incomplete. A second
Ctrl-C stops a connection or RAM run at once. A flash is never stopped.

## The result

| Exit code | Meaning |
|---|---|
| 0 | Pass: the full release test |
| 1 | Fail |
| 2 | Could not run, or incomplete: something needed for a pass is missing or not known |
| 3 | Partial: what you chose passed, but it was not the full release test |

The results are in a new folder, `board-repeat-test-<time>`, or the one named with `--output`:

* `summary.md` is for a public issue. It holds no serial number, path, user name, host name or
  USB path.
* `results.json` holds every run and is saved after each one. **Do not publish it or the `runs`
  folder**: they can hold paths and user names, and `runs` also holds serial numbers.
* `runs` holds tan's output for each run and copies of the J-Link transcripts, because tan itself
  keeps only the newest 10.

A pass needs all of these:

* No run failed, and all planned runs were done.
* tan reported no error beside a success, and J-Link never had to reset the board to connect.
  No program crashed after its flash (`flash.program-crashed`): these programs are known to be good.
  Other warnings do not fail the test; the summary lists each with the number of runs that had it.
* Every RAM run printed the name of its own program.
* Every flash wrote exactly what tan's preview named, was read back in a new J-Link session after
  the reset, matched the image, and differed from the flash before it. The reset was confirmed.
* tan held the other Cortex-M55 during each write (`jlink.otherCore`). The list of sessions must show it, too:
  before each write session the halt, then a good check, and no halt or release after that check. A
  board without a program for that core also passes when no core answers at its debug port, which tan has to see
  in three checks. The summary has a line with the number of flashes for each case.
* On a module whose other Cortex-M55 tan can hold (E1M-AEN801 and E1M-AEN803), tan held it **and let it run
  again** in every counted flash (`state` is `held`, `released` is `true`). Otherwise the flash stage is "not
  tested" and the exit code is 2, although the flashes were good. **On other modules the flash stage cannot pass
  yet:** tan cannot hold that core there (`state` is `not-known`), so the first flash fails.
* That core was not left halted, with or without a warning. tan must say clearly what became of it: it runs again
  (`released`), which a check after the reset must show, or no core answers after the reset
  (`silentAfterReset`) and the boot list starts none (`startedByList` is `false`). `startedByList` is about the
  list before the flash. So in the first flash, which can replace the list of another program, it may have any value.
* At most 3 hidden retries in all runs, at most 1 in the RAM stage and none in the flash stage. A
  hidden retry is a J-Link session that did not end well in a run that succeeded, or that tan or a
  wrapper script repeated by itself. A second read-back with the core halted is one too, also when it
  is right (`haltedRead` in tan's result); the summary also shows these on a line of their own. The
  `other core check`, `other core halt` and `other core release` sessions that each flash needs are none: a usual
  flash has three checks and one halt. Each one more is a hidden retry, also when it ended well.
* The chip ID, the probe's serial number or USB path, the J-Link version and the probe firmware
  stayed the same.
* The source of tan and of this script stayed the same until the end. Do not switch branches, pull or
  edit in the checkout while the test runs; otherwise the result is "incomplete". When the source cannot
  be read again at the end, the script tries up to three more times, and then says that instead. This is
  checked only when the commit is known at the start.

A value that is not known is not a pass. **tan up to 0.9.0-rc4 does not list its J-Link sessions
in `data.connection.attempts`, so with those versions the best result is "incomplete".** Later versions
list them for every way to flash. A flash must list its `halt check`, `MRAM write` and `read-back` by
name: another session of the same kind does not stand for a missing one.

**With a wrapper script for JLinkExe** a pass also needs the line `TAN_JLINK_STARTS=<n>` from every
call of the wrapper: how often it started J-Link. Starts after the first one of a call count as
hidden retries. When the line is missing in one call or does not fit what J-Link and tan report, the
retries of that run are "not known". The rules for the line are in
[What a wrapper prints](reset.md#what-a-wrapper-prints).

tan reports which program it started as JLinkExe. When that file is a script and not a compiled
program, the board repeat test takes it for a wrapper. When tan does not name the file, or it cannot
be read, the retries are "not known". **A compiled wrapper that never prints the line is not
noticed**, and its repeats are not counted.

**Which probe.** The script compares the probe's serial number over all runs. It takes the number
from tan and from the `S/N:` line of the J-Link transcript. Where neither names a probe, the summary
says "probe identity not known" and the result is "incomplete". Otherwise it says what was compared:
the serial number, the USB path or both. The number itself is never shown or
written to `results.json`; tan's own output and the transcripts in `runs` do hold it.

**Probes that share one serial number cannot be told apart this way.** On a bench with such probes,
pass `--probe-usb-path`, so that the script compares the USB path as well. That works on Linux only.
Another board on the same probe is noticed only when its chip type differs, because the chip ID is
the same for every chip of one type.

**For a release,** `python/scripts/board_proof.py post` stores the result on the tested commit on GitHub.
The release workflow refuses a tag without it. The script reads `results.json` and sends only the numbers of
runs, the J-Link version, the tan version and the commit. The steps are in the
[release contract](release-contract.md#the-board-repeat-test-must-pass-before-every-tan-tag).

When tan is installed from a git checkout, the summary names the commit. An install from source tests
the source, not the released file. It also says when the script has local changes or is not from that
commit. Use the script of the checkout that you test.

**Read what the script prints before its first run.** When the source is not exactly one commit without
local changes, it says that the result cannot be stored for a release and why, and then goes on without
asking. Press Ctrl-C to stop and correct it. On Windows an editor can save a file with other line endings:
`git status --short` then shows the file with ` M`, and `git diff` shows nothing for it. Only in that case
`git add` with that file corrects it.

## What a failure means

Find the cause before you run the test again. Another run that passes does not prove a fix. Start
with the transcripts of the failed run, listed in `results.json`.

| Result | What it means and what to do |
|---|---|
| `failed` | tan reported an error, or success without the proof for it. The issue code names the error. After a failed connection or RAM run the stage goes on, up to 10 failures, to measure the rate. The flash stage does not start after an earlier failure. After a failed flash nothing more is started. |
| `failed: the program was loaded, but it did not print its name` | The program did not start, or stopped before it printed. |
| `failed: the program in RAM crashed` | tan found the core in a fault, or the program printed its name and then a Zephyr fatal error. Reset the board and correct the program. |
| `failed: the reset after the flash was not confirmed` | The image is in the flash memory, but nothing shows that the board started it. |
| `failed: tan did not hold the other Cortex-M55 during the write` | `flash.other-core-not-held`. A program on that core could have restarted the chip in the middle of the write. See [The other Cortex-M55 during a write](setools.md#the-other-cortex-m55-during-a-write). |
| `failed: after the flash the other Cortex-M55 may still be halted, or run its old program` | `flash.other-core-left-halted`. The write was good and tan ended with exit code 0, but it did not see that the reset reached that core. The message of tan says what to do. |
| `failed: the list of sessions does not show that the other Cortex-M55 was held at each write`, or `... runs again` | tan says that it held that core, or let it go on, but its list of J-Link sessions does not fit to that. Do not trust the write. This is a fault of tan. |
| `failed: tan did not say how it left the other Cortex-M55` | None of the good answers above is there, or two of them, or the core stays halted without a warning. This is a fault of tan. |
| `failed: J-Link had to reset the board to connect` | `flash.ram-reset-fallback` in the first RAM run can come from a sleeping program that was on the board. Reset the board and start again. `flash.reset-fallback` is the same for the flash stage: J-Link could not connect to the core in one of its sessions. A sleeping program can cause that, so check the program too. |
| `a flash may still be writing` or `a J-Link may still use the board` | tan ended late or without its result, or could not stop J-Link. The test stops at once. See below. |
| `failed: the flash was not confirmed by a read-back in a new session` | The data matched only inside the write session, where J-Link can answer from its cache. The new program probably put the chip to sleep. Use another program. |
| `read-back mismatch` | The board does not hold the image. The test stops. Do not release. |
| `another board or probe` | The chip ID or the probe changed. The test stops. Check the cables, then start again. |
| `time limit` | A connection or RAM run took too long. tan and everything it started were stopped. The limit is one minute more than the longest time that tan itself allows, so tan did not end a hanging J-Link in time. |
| `state unknown` | A flash took longer than `--flash-limit` (300 s). See below. |
| `too many hidden retries` | The user saw no error, but the connection is not reliable. |
| `the probe firmware changed` | Something updated the probe during the test. Find out what, then start again. |

**A flash over its time limit.** Stopping a flash half-way can leave a board that does not start,
so the script does not stop it. It reports "state unknown", starts no other run and waits up to one
more hour for tan to end. Ctrl-C during that wait ends the script and leaves tan running.
`--flash-limit` can be at most 900 s. tan itself has no time limit for a write. Do not
unplug the board while tan or J-Link runs, see the next paragraph. Afterwards read the flash back or
flash again by hand before you trust the board.

**A J-Link that may still run.** tan can end during a flash while the J-Link it started goes on
writing. While a flash runs, the file `.cache/tan/board-repeat-test-flash.json` in your home folder
holds tan's process number. The script removes it only when tan printed its complete result within
`--flash-limit`, and the flash either was ok or failed within the first
800 s. While the file exists, no test starts.

**Do not stop tan or J-Link, and do not unplug or reset the board.** Look at the list of running
programs and wait until no `tan` and no `JLinkExe` (`JLink.exe` on Windows) is left. Only then delete
the file. If J-Link has not ended after more than an hour, treat the board as half written and flash
it again by hand. If a connection or RAM run reports a J-Link that may still use the board, wait in
the same way; there is no file then.

### The flash stage says "not tested"

The flashes were good, but in at least one of them tan did not both hold the other Cortex-M55 and let it run
again. So nothing shows that tan can do that. The usual cause is a flash project without a program for the
M55-HP: the first flash then takes that core out of the boot list, and after its reset no core answers there.

The script says it as early as it can, to save flashes:

* Before the first run, when tan's preview names a boot list without both cores. This is only a warning, and the
  test goes on. For a package that you supply, tan does not name the programs, so there is no warning.
* After the first flash, which is not counted, or after a counted one. The stage ends there.
  `--without-other-core` goes on, but its result never counts for a release.

To correct it, build both flash projects for both cores, as in [Create the projects](#create-the-projects).
To see that both programs are in the list, run this before the test:

```sh
tan flash flash-a --dry-run --format json
```

`plan.atoc.entries` of the first entry in `data.entries` must name `m55_he` and `m55_hp`. After a flash,
`tan probe boot-list --format json` shows the list on the board. Both programs must be there with `start` =
`boot`.

## The board boot list test

`python/scripts/board_boot_list_test.py` checks whether `tan flash` judges the board's boot list
right ([tan-cli#1712](https://github.com/alplabai/tan-cli/issues/1712)). It is not part of the
release test, needs tan installed from this checkout, and runs only for the Ensemble E8. `--help`
lists all options and exit codes. Its two steps are the run, which writes, and `--compare`, which
only reads. Only a good `--compare` of all five groups says "PASS". It needs a tan that asks by
itself: each case first runs without `--atoc-unqueryable`, and tan must stop only when it has to.

```sh
python python/scripts/board_boot_list_test.py --sdk-root SDK --project flash-a --project flash-b \
  --area 0xSTART-0xEND --replace-programs --reference FILE --probe-serial NUMBER
```

* **B4 and B5** (an empty and a damaged list) write only to `--area`: at least three free 16 KiB
  sectors. The script cannot see data that no boot list names, so choose an area that you know.
  Without `--replace-programs` only these two groups run.
* **B1, B2 and B3 replace the programs and the boot list on the board.** They need SETOOLS, two
  different projects built for both cores and without a watchdog, and `--reference`, a copy of the
  whole flash memory from `tan probe dump --halt`. Shut Linux down before you start.
* The script reads the flash memory with `tan probe dump --halt`, so the program on the M55-HE stops for
  each read. This also works when the program has crashed.
* Each run ends with the way back: it writes the old content again, the boot list last. Exit code 4
  means that this is done and the script has printed the `--compare` command. **After B1, B2 or B3,
  first switch the board off, wait 10 seconds and switch it on again.** If the compare finds other
  data, wait a minute and compare once more: a read can be wrong while a program starts again.
* **After a read that is not good, or one that finds other data two times, the script stops and writes
  nothing more**, in every group: the board can be another one of the same type. The message names the
  read, and what was read until then is in the folder `runs`. A person has to look first.
* **When the script says that the old content is not back, leave the board switched on and do not
  reset it.** With a damaged boot list J-Link may not reach it again. The script then writes nothing
  more. The old content is in `before.bin` in the output folder.
* Almost all flashes of this test have `--no-reset`, so tan leaves the M55-HP halted (`flash.other-core-left-halted`), and
  the test expects that, with the warning. A flash after it that stops before its write must leave the core halted,
  too, and say so (`halted-by-earlier-tan`). That answer counts only when the flash before it in this run left the
  core halted. When tan had halted the core itself in that flash, it must let it go on, or the test fails. The list
  of sessions must show the halt and the check before each write here, too. Switching the board off and on starts
  the core again, but tan does not see that: the next tan command can still say that the core is halted. After a
  good `--compare`, `tan reset` ends that.
* The next run on this probe starts only after a good `--compare`. Use `--despite-open-run` only
  when you have made sure yourself that the flash memory is right.
* The script does not start while an earlier `tan flash` of the board may be incomplete, or when tan cannot read the
  record of one: `tan reset` would refuse to run in the middle of the test, and the old content would not come back.
  `--despite-open-run` does not change that. `results.json` names the folder and what to do; see
  [Restarting a board with an incomplete flash](setools.md#restarting-a-board-with-an-incomplete-flash-tan-cli1731).
* The script does not read its source again at the end, and a change in `board_boot_list_*.py` does not
  count as a local change in the summary. Leave the checkout as it is until the compare is done.
* `summary.md` is for a public issue. Do not publish the rest: it holds the content of the board.
