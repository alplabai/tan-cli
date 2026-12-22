<!-- SPDX-License-Identifier: Apache-2.0 -->
# The board repeat test

`python/scripts/board_repeat_test.py` runs `tan` many times against one real board and says
whether connecting and flashing are reliable. Run it on **Linux and on Windows**. It does not run
on macOS, where it is untested.

| Stage | Command | Runs | Writes |
|---|---|---|---|
| `connections` | `tan probe identify` | 300 | nothing |
| `ram` | `tan flash --ram` | 50 | the board's RAM |
| `flash` | `tan flash --readback` | 20 | **the board's flash memory** |

Three more runs are not counted: one `tan probe identify` before and one after the test, and one
flash before the first counted one.

The flash stage writes two different images in turn. J-Link can skip a write when the flash memory
already holds the same data, so 20 flashes of one image would prove only one write.

## What you need

* Python 3.12. The script needs no packages.
* The `tan` you want to test and SEGGER's J-Link software.
* One E1M-AEN801 or E1M-AEN803 module on its carrier board, with power and connected through its
  J-Link. Disconnect other J-Link probes. The RAM stage does not work with other modules: alp-sdk
  refuses to build a RAM program for them.
* For the flash stage, Alif's SETOOLS, with `SETOOLS_DIR` set (see [SETOOLS setup](setools.md)).
* Three built projects: one that runs from RAM and two for the flash memory.

**The flash stage replaces the program on the board and can replace its boot list.** The old
content is not saved. Use a board whose content you do not need.

First check that tan finds the board. This must print one probe and one chip:

```sh
tan probe identify
```

## Create the projects

Run this for each of `ram-app`, `flash-a` and `flash-b`. `SDK` is your alp-sdk folder; use
E1M-AEN801 if that is your module.

```sh
tan init --template minimal-app --name ram-app --som E1M-AEN803 --sdk-root SDK
```

Replace `board.yaml` in each project with this. Keep the last two lines **only in `ram-app`**: they
make a program that runs from RAM.

```yaml
som:
  sku: E1M-AEN803
cores:
  m55_he:
    os: zephyr
    app: .
diagnostics:
  link: itcm
```

Replace `src/main.c` in each project with this, and write the project's own name in the text, so
that the two flash images differ. The program must not sleep: a sleeping chip cannot be read back.

```c
#include <zephyr/kernel.h>

int main(void) {
  printk("flash-a\n");
  while (1) {
    k_busy_wait(1000000);
  }
}
```

Then build each one:

```sh
tan build --project ram-app --sdk-root SDK
tan build --project flash-a --sdk-root SDK
tan build --project flash-b --sdk-root SDK
```

The build also makes a small helper program for the other core. `--core m55_he` below leaves it out.

## Run it

Linux:

```sh
python3 python/scripts/board_repeat_test.py --core m55_he --confirm --write-flash \
  --flash-arg=--atoc-unqueryable \
  --ram-project ram-app --flash-project flash-a --flash-project flash-b
```

Windows (PowerShell):

```powershell
py -3.12 python\scripts\board_repeat_test.py --core m55_he --confirm --write-flash `
  --flash-arg=--atoc-unqueryable `
  --ram-project ram-app --flash-project flash-a --flash-project flash-b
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
* `--help` lists the rest, such as the time limits.

The summary names every option and changed limit, because such a run does not show that one board
works without options.

**How long it takes.** There is no measurement on a board for the whole test yet. The time is the
number of runs times the median time in the summary; at 3 seconds per connection, 300 connections
take 15 minutes. Try `--stage connections --connections 10` first to see the time on your bench.
The board and the probe must not be used for anything else meanwhile.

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
* Every flash wrote exactly what tan's preview named, was read back in a new J-Link session after
  the reset, matched the image, and differed from the flash before it.
* At most 3 hidden retries in all runs, at most 1 in the RAM stage and none in the flash stage. A
  hidden retry is a J-Link session that tan repeated by itself.
* The chip ID, the probe, the J-Link version and the probe firmware stayed the same.

A value that is not known is not a pass. **tan up to 0.9.0-rc4 does not list its J-Link sessions
in `data.connection.attempts`, so with those versions the best result is "incomplete".** The same
is true when a wrapper script for JLinkExe is set with `TAN_JLINK_WRAPPER` or `JLINK_RUN_PLACE`.

**Which probe.** The script compares the probe's serial number over all runs. It takes the number
from tan and from the `S/N:` line of the J-Link transcript. Where neither names a probe, the summary
says "probe identity not known" and the result is "incomplete". The number itself is never shown or
written to `results.json`; tan's own output and the transcripts in `runs` do hold it.

**Probes that share one serial number cannot be told apart this way.** On a bench with such probes,
pass `--probe-usb-path`, so that the script compares the USB path as well. That works on Linux only.
Another board on the same probe is noticed only when its chip type differs, because the chip ID is
the same for every chip of one type.

The summary names the tan commit when tan is installed from source. That tests the source, not the
released file.

## What a failure means

Find the cause before you run the test again. Another run that passes does not prove a fix. Start
with the transcripts of the failed run, listed in `results.json`.

| Result | What it means and what to do |
|---|---|
| `failed` | tan reported an error, or success without the proof for it. The issue code names the error. After a failed connection or RAM run the stage goes on, up to 10 failures, to measure the rate. The flash stage does not start after an earlier failure. |
| `failed: the flash was not confirmed by a read-back in a new session` | The data matched only inside the write session, where J-Link can answer from its cache. The new program probably put the chip to sleep. Use another program. |
| `read-back mismatch` | The board does not hold the image. The test stops. Do not release. |
| `another board or probe` | The chip ID or the probe changed. The test stops. Check the cables, then start again. |
| `time limit` | A connection or RAM run took too long. tan and everything it started were stopped. |
| `state unknown` | A flash took longer than `--flash-limit` (300 s). See below. |
| `too many hidden retries` | The user saw no error, but the connection is not reliable. |
| `the probe firmware changed` | Something updated the probe during the test. Find out what, then start again. |

**A flash over its time limit.** Stopping a flash half-way can leave a board that does not start,
so the script does not stop it. It reports "state unknown", starts no other run and waits up to one
more hour for tan to end. Ctrl-C during that wait ends the script and leaves tan running. tan's own
time limit for a J-Link session (900 s) still applies. Do not unplug the board while tan runs.
Afterwards read the flash back or flash again by hand before you trust the board.

The process number of a running flash is in `.cache/tan/board-repeat-test-flash.json` in your home
folder. While that process runs, the script refuses to start again. If the script itself was
stopped at the wrong moment, the file can stay without a process number; the script then names the
file, and you can delete it once you are sure that no tan runs.
