<!-- SPDX-License-Identifier: Apache-2.0 -->
# The board repeat test

`python/scripts/board_repeat_test.py` runs `tan` many times against one real board and says
whether connecting and flashing are reliable. It is a required step before every tan release
(see [the release contract](release-contract.md#the-board-repeat-test-must-pass-before-every-tan-tag)).
Run it on **Linux and on Windows**. **macOS is untested:** the script has code for macOS, but
nobody has run it there with a board.

| Stage | Command | Runs | Writes |
|---|---|---|---|
| `connections` | `tan probe identify` | 300 | nothing |
| `ram` | `tan flash --ram` | 50 | the board's RAM |
| `flash` | `tan flash --readback` | 20 | **the board's flash memory** |

One more `tan probe identify` runs before and after the test, to compare the J-Link version and
the probe firmware.

## What you need

* Python 3.12. The script needs no packages.
* The `tan` you want to release and SEGGER's J-Link software.
* One board, with power and connected through its J-Link. Disconnect other J-Link probes.
* Two built projects: one that runs from RAM and one for the flash memory. The flash image must
  not put the chip to sleep, or it cannot be read back after the reset.

**The flash stage replaces the program on the board and can replace its boot list.** The old
content is not saved. Use a board whose content you do not need.

## Run it

Linux:

```sh
python3 python/scripts/board_repeat_test.py --write-flash --ram-project ~/ram-app --flash-project ~/flash-app
```

Windows (PowerShell):

```powershell
py -3.12 python\scripts\board_repeat_test.py --write-flash --ram-project C:\work\ram-app --flash-project C:\work\flash-app
```

* `--tan PATH` tests another `tan` than the one on `PATH`.
* Without `--write-flash` nothing is written to flash memory. With it, the script first prints
  what it will write and where, and then starts without asking.
* `--stage connections` runs one stage alone. `--connections N`, `--ram N` and `--flash N` change
  the counts. The summary then says that this was only part of the release test.
* `--help` lists the other options, such as the time limits.

**tan up to 0.9.0-rc4 also needs `--confirm` and, to flash an Alif board over J-Link,
`--flash-arg=--atoc-unqueryable`.** The second one accepts that the boot list is replaced.

One board should need no more options than these. When tan refuses because it needs one, the
script stops and names it. On a bench with several probes, `--probe-usb-path`, `--probe-serial`,
`--core` and `--confirm` are passed on to tan. Anything else goes through `--connections-arg`,
`--ram-arg` or `--flash-arg`. The summary names every option used, because such a run does not show that
one board works without options.

**How long it takes.** There is no measurement on a board for the whole test yet. The time is the
number of runs times the median time in the summary; at 3 seconds per connection, 300 connections
take 15 minutes. Try `--stage connections --connections 10` first to see the time on your bench.
The board and the probe must not be used for anything else meanwhile.

**Ctrl-C** lets the current run finish, writes the summary and marks it incomplete. A second
Ctrl-C stops a connection or RAM run at once. A flash is never stopped.

## The result

| Exit code | Meaning |
|---|---|
| 0 | Pass. If you chose fewer runs or stages, only those passed; the summary says so. |
| 1 | Fail |
| 2 | Could not run, or incomplete: something needed for a pass is missing or not known |

The results are in a new folder, `board-repeat-test-<time>`, or the one named with `--output`:

* `summary.md` is for a public issue. It holds no serial number, path, user name, host name or
  USB path.
* `results.json` holds every run and is saved after each one. **Do not publish it or the `runs`
  folder**: they can hold serial numbers, paths and user names.
* `runs` holds tan's output for each run and copies of the J-Link transcripts, because tan itself
  keeps only the newest 10.

A pass needs all of these:

* No run failed, and all planned runs were done.
* Every flash was read back in a new J-Link session after the reset, and matched.
* At most 1 hidden retry in 100 runs, counted over the whole test. A hidden retry is a J-Link
  session that tan repeated by itself.
* The J-Link version and the probe firmware were the same before and after.

A value that is not known is not a pass. **Hidden retries of `tan flash` are "not visible" up to
tan 0.9.0-rc4**, because tan does not report them, so the flash stage cannot pass with those
versions. The same is true for `connections` before 0.9.0-rc3, and for every stage when a wrapper
script for JLinkExe is set with `TAN_JLINK_WRAPPER` or `JLINK_RUN_PLACE`.

## What a failure means

Find the cause before you run the test again. Another run that passes does not prove a fix. Start
with the transcripts of the failed run, listed in `results.json`.

| Result | What it means and what to do |
|---|---|
| `failed` | tan reported an error, or success without the proof for it. The issue code names the error. After a failed connection or RAM run the stage goes on, up to `--max-failures` (10), to measure the rate. The flash stage does not start after an earlier failure. |
| `failed: the flash was not confirmed by a read-back in a new session` | The data matched only inside the write session, where J-Link can answer from its cache. The new program probably put the chip to sleep. Use another program. |
| `read-back mismatch` | The board does not hold the image. The test stops. Do not release. |
| `time limit` | A connection or RAM run took too long. tan and everything it started were stopped. |
| `state unknown` | A flash took longer than `--flash-limit` (300 s). See below. |
| `too many hidden retries` | The user saw no error, but the connection is not reliable. |
| `the probe firmware changed` | Something updated the probe during the test. Find out what, then start again. |

**A flash over its time limit.** Stopping a flash half-way can leave a board that does not start,
so the script does not stop it. It reports "state unknown", starts no other run and waits up to one
more hour for tan to end. Ctrl-C during that wait ends the script and leaves tan running; its
process number is in `results.json`. tan's own time limit for a J-Link session (900 s) still
applies. Do not unplug the board while tan runs. Afterwards read the flash back or flash again by
hand before you trust the board.
