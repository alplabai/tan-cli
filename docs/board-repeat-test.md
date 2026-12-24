<!-- SPDX-License-Identifier: Apache-2.0 -->
# The board repeat test

`python/scripts/board_repeat_test.py` runs `tan` many times against one real board and says
whether connecting and flashing are reliable. Run it on **Linux and on Windows**. It does not run
on macOS, where it is untested. A pass on both is [required before every tan
release](release-contract.md#the-board-repeat-test-must-pass-before-every-tan-tag).

| Stage | Command | Runs | Writes |
|---|---|---|---|
| `connections` | `tan probe identify` | 300 | nothing |
| `ram` | `tan flash --ram --ram-console` | 50 | the board's RAM |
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

Replace `board.yaml` in each project with this. Keep the last two lines **only in `ram-a` and
`ram-b`**: they make a program that runs from RAM.

```yaml
som:
  sku: E1M-AEN803
  hw_rev: r2
cores:
  m55_he:
    os: zephyr
    app: .
diagnostics:
  link: itcm
```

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

The build also makes a program for the other core, which this test does not use. `--core m55_he`
below leaves it out.

## Run it

Linux:

```sh
python3 python/scripts/board_repeat_test.py --core m55_he --confirm --write-flash \
  --flash-arg=--atoc-unqueryable \
  --ram-project ram-a --ram-project ram-b --flash-project flash-a --flash-project flash-b
```

Windows (PowerShell):

```powershell
py -3.12 python\scripts\board_repeat_test.py --core m55_he --confirm --write-flash `
  --flash-arg=--atoc-unqueryable `
  --ram-project ram-a --ram-project ram-b --flash-project flash-a --flash-project flash-b
```

tan 0.9.0-rc4 needs `--confirm` and `--atoc-unqueryable`. The second one accepts that the boot list
is replaced.

`tan flash` must also find alp-sdk. After `tan bootstrap` it does. If it reports
`flash.sdk-root-not-found`, add `--ram-arg=--sdk-root=SDK --flash-arg=--sdk-root=SDK`.

* `--tan PATH` tests another `tan` than the one on `PATH`.
* Without `--write-flash` nothing is written to flash memory. With it, the script first prints
  what it will write and where, and then starts without asking. It refuses to start when the two
  flash projects write different addresses or the same data.
* `--stage connections` runs one stage alone. `--connections N`, `--ram N` and `--flash N` change
  the counts. The summary then says "PARTIAL, not a release test".
* On a bench with several probes, add `--probe-serial`, or on Linux `--probe-usb-path`. tan cannot
  find probes by USB path on Windows.
* Other tan options go through `--connections-arg`, `--ram-arg` or `--flash-arg`.
* `--help` lists the rest, such as the time limits. They are derived from tan's own limits in the
  checkout that holds the script, not from the program given with `--tan`. Use the checkout of the
  version that you test.

The summary names every option and changed limit, because such a run does not show that one board
works without options.

**How long it takes.** On an E1M-AEN803 and a busy Linux computer, 300 connections took about 12.5
minutes and 50 RAM runs about 9.5 minutes. The flash stage has not been measured yet. Try
`--stage connections --connections 10` first to see the time on your bench. The board and the probe
must not be used for anything else meanwhile. The script does not start
while another board repeat test of the same user runs on this computer, also when that one uses
another board. It does not notice other users, other computers or other programs.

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
* At most 3 hidden retries in all runs, at most 1 in the RAM stage and none in the flash stage. A
  hidden retry is a J-Link session that did not end well in a run that succeeded, or that tan or a
  wrapper script repeated by itself.
* The chip ID, the probe's serial number or USB path, the J-Link version and the probe firmware
  stayed the same.

A value that is not known is not a pass. **tan up to 0.9.0-rc4 does not list its J-Link sessions
in `data.connection.attempts`, so with those versions the best result is "incomplete".**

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

When tan is installed from a git checkout, the summary names the commit. An install from source tests
the source, not the released file.

## What a failure means

Find the cause before you run the test again. Another run that passes does not prove a fix. Start
with the transcripts of the failed run, listed in `results.json`.

| Result | What it means and what to do |
|---|---|
| `failed` | tan reported an error, or success without the proof for it. The issue code names the error. After a failed connection or RAM run the stage goes on, up to 10 failures, to measure the rate. The flash stage does not start after an earlier failure. After a failed flash nothing more is started. |
| `failed: the program was loaded, but it did not print its name` | The program did not start, or stopped before it printed. |
| `failed: the program in RAM crashed` | tan found the core in a fault, or the program printed its name and then a Zephyr fatal error. Reset the board and correct the program. |
| `failed: the reset after the flash was not confirmed` | The image is in the flash memory, but nothing shows that the board started it. |
| `failed: J-Link had to reset the board to connect` | `flash.ram-reset-fallback` in the first RAM run can come from a sleeping program that was on the board. Reset the board and start again. |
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

## The board boot list test

`python/scripts/board_boot_list_test.py` checks another thing: whether `tan flash` judges the boot
list on the board right. It decides whether tan can do without `--confirm` and `--atoc-unqueryable`
([tan-cli#1712](https://github.com/alplabai/tan-cli/issues/1712)). One wrong `nothing-lost` fails
it. It is not part of the test before a release. It needs a tan-cli checkout with tan installed
from it (`pip install -e ./python`), and runs on Linux and Windows. It refuses a chip on which the
size of a flash sector was not measured; that is every chip except the Ensemble E8.

**The test has two steps: the run, which writes, and `--compare`, which only reads.** Only a good
`--compare` of a run with `--flags none` and all five groups says "PASS".

| Exit code | Meaning |
|---|---|
| 0 | `--compare`: PASS |
| 1 | a failure |
| 2 | the script could not run, or the run is incomplete |
| 3 | `--compare`: the run was good, but it had other options or not all groups |
| 4 | the run was good and the old content is written back; the compare is still open |

| Group | Runs | With `both` | The list on the board | tan must say |
|---|---|---|---|---|
| B1 | 20 | 4 | the program that is flashed again, or its old version | nothing is lost |
| B2 | 20 | 4 | two programs; one of them alone, then both two times | the other one is lost; nothing |
| B3 | 5 | 1 | the reference with Linux; the new list has no Linux | exactly what is lost |
| B4 | 10 | 2 | made up: empty | the list cannot be read |
| B5 | 15 | 5 | made up: damaged in four ways, or an unknown format | the list cannot be read |

**B4 and B5** write only to `--area`, a free part of the flash memory of at least three 16 KiB
sectors. tan looks there because it gets a changed copy of the alp-sdk metadata. Before the first
write the script checks that the board's own list names nothing in the area, and that the area is
blank or equals the file given with `--area-content`. It cannot see data that no list names, so
choose an area that you know:

```sh
python python/scripts/board_boot_list_test.py --sdk-root SDK --project flash-a \
  --area 0xSTART-0xEND
```

**B1, B2 and B3 replace the programs and the boot list on the board.** They run only with
`--replace-programs` and with `--reference`, a copy of the whole flash memory that the board must
hold at the start (`tan probe dump` makes one). They need SETOOLS and two projects that differ, for
example `flash-a` and `flash-b` from above, each built for both cores. The projects must not start a
watchdog: it could reset the board in the middle of a write. You must also name the probe, with
`--probe-serial` or `--probe-usb-path`. Shut Linux down before you start:

```sh
python python/scripts/board_boot_list_test.py --sdk-root SDK --project flash-a --project flash-b \
  --area 0xSTART-0xEND --replace-programs --reference FILE --probe-serial NUMBER
```

* `--group B4` runs one group alone.
* `--flags` chooses the options of the counted flashes. With `both` (the default) tan writes in
  every run, and the script judges only what tan says about the list, one run for each case. With
  `none` tan must stop by itself where something is lost, and the script reads the board to see
  that nothing changed. Use it with a tan that no longer needs the options; an older tan fails.
  `confirm` is the step between.
* `--session-limit 25` stops the test when a J-Link session can have taken longer than 25 seconds.
  tan does not report that time, so the script takes the longest time in which no session ended.
  tan's own work counts too, so this can stop too early, but never too late.
* `--tan`, `--probe-serial`, `--probe-usb-path` and `--output` work as above.

The script saves the whole flash memory as `before.bin` in the output folder. It compares the whole
memory after each group. A read of a running board can have wrong words, so sectors that differ are
read once more; the summary has their number, and the number of failed reads.

**The way back is part of the run.** The script writes the old content back once after B4 and B5 and
once after the other groups: always all the memory that these groups may write, the boot list last.
It also does that when you stop it with Ctrl-C, when a session took too long, or when tan judged a
list wrong. Then it prints the command of the second step. **After B1, B2 or B3, first switch the
board off, wait 10 seconds and switch it on again.** A core whose program was replaced has crashed,
`tan reset` does not always bring it back, and a read of such a core has wrong words. Use Linux on
the board only after that. The second step looks like this:

```sh
python python/scripts/board_boot_list_test.py --compare --reference FILE --results DIR \
  --sdk-root SDK --project flash-a --probe-serial NUMBER
```

`DIR` is the output folder of the run, and `FILE` its `before.bin`. The script reads the whole flash
memory and names the sectors that differ in two reads. A read can also be wrong while a program
starts again: then wait a minute and compare once more.

**When the script says that the old content is not back, leave the board switched on and do not
reset it.** A write failed, or the memory could not be read or is not what the test wrote. With a
damaged boot list the board may not start again, so that J-Link cannot reach it. The script writes
nothing more then and offers no command. The old content is in `before.bin`.

The next run on this probe starts only after a good `--compare` of the last one. The notes about
open runs are in the folder `board-boot-list-tests` in tan's state folder. `--despite-open-run`
starts anyway. Use it only when you have made sure yourself that the flash memory is right.

The gate needs no hidden retry, the same J-Link version, probe firmware, chip and probe in all
runs, and an equal memory after each group. The second read of a list that is not good is no hidden
retry: tan has to do it. A value that is missing or unknown is never a pass.

What a pass does not show:

* that a program started after a flash in B3, B4 or B5: these do not reset the board;
* how the board starts with a damaged list, because the damaged lists are never the real one;
* that `tan flash` made no other J-Link starts: it reports only its own repeats, and a wrapper
  script those of the wrapper.

`summary.md` is for a public issue. Do not publish the rest of the folder: it holds the content of
the board.
