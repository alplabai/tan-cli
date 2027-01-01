<!-- SPDX-License-Identifier: Apache-2.0 -->
# `tan reset`: one bare nRESET pulse (tan-cli#1452)

```sh
tan reset [--pulse-ms 100] [--probe-usb-path 3-4.2 | --probe-serial SN] [--jlink PATH] \
          [--confirm-console PORT --expect REGEX [--confirm-baud 115200] [--confirm-timeout 30] [--confirm-window 3]] \
          [--allow-incomplete-flash] [--non-interactive] [--format json]
JLINK_RUN_PLACE=aen-evk-02 tan reset --probe-usb-path 3-4.2
```

The recovery from a non-waking STOP on the AEN bench is one clean pin pulse.
`tan reset` sends exactly this J-Link Commander session and nothing else (the one
extra line is a leading `exec DisableAutoUpdateFW`, which keeps the probe's firmware
from being rewritten mid-bench; it is in `data.script` and the temp Commander file,
exactly as for `tan flash` and `tan probe`):

```
exec DisableAutoUpdateFW
SelectEmuBySN <serial>      (only when a probe is selected)
r0
sleep <pulse-ms>
r1
q
```

JLinkExe is started as `JLinkExe -NoGui 1 -ExitOnError 1 -CommanderScript <file>` (the argv
of the bench-proven invocation): no `-if`, no `-autoconnect`, no `-device`, no `-speed`, no
`connect`. Commander toggles the reset pin without
attaching to the target; a `connect` against an Alif target in STOP either fails
(the debug domain is gated) or disturbs the evidence this verb exists to keep.
The script matches the bench-proven one (`r0`, `sleep 100`, `r1`, `q`).

It is **not** the pin reset `tan flash` runs (`RSetType 2; r; g`, retried): no
`connect`, no halt, no `RSetType`, no `g`, no connect-under-reset, no retry. Nothing is
written, erased or flashed. A test holds the generated script to that verb list.

* `--pulse-ms` is how long nRESET is held low: default 100, range 1 to 10000
  (outside it is `reset.bad-argument`, exit 2, nothing spawned).
* Probe selection, the trusted J-Link binary and the `ShowEmuList` check before
  the spawn are `tan flash`'s: `--probe-usb-path` / `--probe-serial` pick the
  probe, `TAN_PROBE_USB_PATH` is exported to the spawn, and a refusal reuses
  `flash.probe-ambiguous` / `-not-found` / `-selector-conflict` / `-verify-failed`.
* `JLINK_RUN_PLACE` is read from the environment of the invocation and inherited
  by the `JLinkExe` spawn (always pair it with `--probe-usb-path`, so the place's
  probe is the one verified), so a board-farm shim picks the place per command, as
  for `tan flash`. The envelope reports it in `data.place` (`null` when unset).
* Envelope `data`: `pulseMs`, `place`, `writes` (always `false`), `jlink`
  (`binary`, `binarySource`), `probe` (selection echo), `script`
  (the exact lines sent). Success needs the Commander's
  `Script processing completed.` and none of `FAILED`, `Cannot connect`,
  `Could not open` in the output; otherwise `reset.failed` (exit 1).
* The pulse is sent at most once: tan never repeats the pulse session, whatever happened to
  it. When it fails, the message says whether a reset command was seen in the output. The
  `ShowEmuList` check before it only reads and is tried up to 3 times (`probe.jlink-retried`). When it
  lists no probe, no pulse is sent. After 180 s and the length of the pulse tan stops J-Link with
  every program it started (tan-cli#1693).
* While an earlier `tan flash` of this board may be incomplete, tan asks once before it starts J-Link,
  because the board may not start again after a reset. Keep the board switched on and repeat that
  `tan flash` first. Only `yes` sends the pulse. A run that cannot ask (no terminal, `--non-interactive`,
  `--ci`, `--format json`) stops with `flash.earlier-flash-open` and exit 1, unless you add
  `--allow-incomplete-flash`. `data.earlierFlash` has the question and the answer. See
  [Restarting a board with an incomplete flash](setools.md#restarting-a-board-with-an-incomplete-flash-tan-cli1731).
* When the pulse session is interrupted or reaches its time limit, **the board may still be held in
  reset**. tan says so: run `tan reset` again, which ends with the release, or switch the board off
  and on. While an earlier flash may be incomplete, tan does not say to switch the board off, and the
  second `tan reset` needs `yes` or `--allow-incomplete-flash`, too.
* A pulse whose output has no `S/N:` line succeeds with the info `reset.probe-not-confirmed`.
* A board without power (target voltage below 1.0 V) is `reset.failed`, although J-Link succeeds.
* When the session names another probe than the checked one (its `S/N:` line), the result is
  `flash.probe-verify-failed`, and the pulse may have reached the wrong board.
* `data.connection` has the `cause` of a failure, every attempt and the path of the J-Link
  transcript (`$XDG_CACHE_HOME/tan/probe-logs/reset-<ts>.log`, else below `~/.cache`). See
  "Retries, time limits and `data.connection`" in [setools.md](setools.md).
* `reset.internal-failure` (exit 5) is a tan bug.

## One spawn, and what it proves

* With `JLINK_RUN_PLACE` set, `--probe-usb-path` given AND the J-Link program being
  the board-farm wrapper, `tan reset` makes ONE J-Link spawn
  (`data.singleSpawn: true`) and does not run the `ShowEmuList` verification pass
  first: on a host with a USB fault each pass can cost tens of seconds, longer than
  a STOP window. "Being the wrapper" means its realpath equals that of the absolute path
  in `TAN_JLINK_WRAPPER`, which must be outside the cwd and owned by root or you,
  with no world- or foreign-group-writable node on either path chain (the rule
  `tan flash --raw` uses; `data.wrapper` says whether it held, see below). A real
  SEGGER `JLinkExe` (from `--jlink`, `TAN_JLINK`, PATH or `/opt/SEGGER`) never
  qualifies, even with `JLINK_RUN_PLACE` set, because it would pulse whichever
  probe enumerates first: it takes the guarded two-pass path with `SelectEmuBySN`.
  The wrapper itself refuses a `TAN_PROBE_USB_PATH` that is not its place's port
  (exit 96) before it opens any probe, and tan checks afterwards that the output carries
  `TAN_PROBE_ISOLATED_USB_PATH=<that path>` (`data.probe.isolation:
  wrapper-attested:<path>`); a missing or different handshake is
  `flash.probe-verify-failed`, saying the pulse already ran. In that mode the
  script has no `SelectEmuBySN` line (the wrapper's mask leaves one emulator).
  Without a place, the `tan flash` guard runs first as before.
* Exit 0 means **the pulse was sent**, not that the board rebooted (a target in
  STOP can ignore it). `data.resetObserved` is `"unknown"` and the info issue
  `reset.boot-not-confirmed` says so, unless you pass `--confirm-console PORT
  --expect REGEX`: the console (a local tty or `rfc2217://`) is opened before the
  pulse; after J-Link exits its queue is dropped and it is read for up to
  `--confirm-timeout`. A matching line gives `resetObserved: true` and
  `data.console`; none gives `reset.boot-not-observed` (exit 1). Only bytes
  arriving after J-Link exits count, so pick a banner printed some time after
  reset. `--confirm-console` needs pyserial: install it with
  `pip install "./python[monitor]"` from a checkout (tan-cli is not on PyPI; a
  bare editable install lacks it and the error says so).

## Confirmation window, and what an nRESET pulse cannot do

* The FIRST `--expect` match must arrive within `--confirm-window` (default 3 s)
  of J-Link exiting; `data.console.matchLatencySeconds` records it. A later match
  is **not** a reset: it is recorded as `data.console.lateMatchAtSeconds` and the
  run is `reset.boot-not-observed` (exit 1). `--confirm-timeout` is only the
  overall read limit. `--confirm-console` is validated up front: a malformed URL
  (empty or non-numeric port, no host, unknown scheme) is `reset.bad-port`, exit 2.
* **Hardware fact:** on an Alif E8 in a correctly configured STOP, an nRESET pulse
  does not reboot the SoC; use a power cycle. Bench evidence (alp-sdk #2798 U8,
  e1m-aen-evk-02, 2026-10-09): the raw bench script `r0`, `sleep 100`, `r1`, `q`
  behaves the same, and a 30 s confirm window falsely accepted the RV-3028
  alarm-wake banner that arrived 9.4 s after J-Link exit, which is why the window
  exists.
* `data.timing` records `prepSeconds` and `jlinkSpawnSeconds`. J-Link reads
  all USB devices of the host when it starts. On a host with a USB port that failed again
  and again this took 40-49 s before the pulse, longer than a STOP window; with that port
  hidden by the wrapper it took under 1 s (#1462). That time is not tan's.
* Under a wrapper the script relies on the wrapper's USB mask (and the
  `TAN_PROBE_ISOLATED_USB_PATH` handshake) instead of a `SelectEmuBySN` line.

* While J-Link runs, one background reader takes the console and time-stamps what
  it reads. When J-Link exits it is joined (never abandoned, never run beside a
  second reader) and only chunks stamped at or after the exit are handed to the
  confirmation, so stale `rfc2217://` lines in flight before the pulse cannot
  confirm it. Nothing is flushed afterwards, and there is no fixed discard: a real
  banner has been seen 0.088 s after J-Link exit. If the reader cannot be stopped
  the console is not read at all (`reset.console-read-failed`).
* A console that fails while being read is `reset.console-read-failed` (exit 1,
  `resetObserved: "unknown"`), not "the board did not reboot".
* `--confirm-console` accepts a local device path or one of pyserial's built-in
  URL schemes only (`rfc2217://`, `socket://`, `loop://`, `spy://`, `alt://`,
  `hwgrep://`, `cp2110://`); `rfc2217://` and `socket://` need `HOST:PORT`.

## `data.wrapper` and what the wrapper trust means

`data.wrapper` is `{"trusted": bool, "reason": string | null}`; `reason` is null when
trusted, else one of `wrapper-env-unset` (`TAN_JLINK_WRAPPER` not set),
`wrapper-path-unsafe` (not absolute, under the cwd, not an executable file, or a
node on the path chain is foreign-owned or world/group-writable),
`wrapper-not-resolved-binary` (the J-Link program tan resolved is not that file),
`unsupported-platform` (no `pwd`/`grp`, e.g. Windows: single-spawn mode is never
used there). No paths appear in it.

The trust is **operator-asserted**: `TAN_JLINK_WRAPPER` attests a path, not that the
file really masks the other probes. tan checks that the path is safe and that the
resolved program is that path; after the pulse it checks the wrapper's
`TAN_PROBE_ISOLATED_USB_PATH` handshake, which a wrapper that does not mask could
also print. Point the variable only at the board-farm shim.

## What a wrapper prints

These lines are for the author of a wrapper around JLinkExe. Each stands alone on its line, on
stdout or stderr. Put no space before or after the text; tan accepts spaces after `<path>`, but the
board repeat test accepts none after `<n>`.

| Line | When | Who reads it |
|---|---|---|
| `TAN_PROBE_ISOLATED_USB_PATH=<path>` | in every call that hides all probes but one | `tan reset`, `tan flash`, `tan probe` |
| `TAN_JLINK_STARTS=<n>` | exactly once in every call, also when the wrapper gives up or refuses | [the board repeat test](board-repeat-test.md); `tan flash`, as the proof that J-Link has ended |

`<n>` is a plain decimal number: how often the wrapper started J-Link in this call. It is `1` when
the wrapper repeats nothing, and `0` when it refused before it started J-Link. Count every start,
also one that crashed and one whose output the wrapper does not pass on. Print the line after the
last start. Use stderr: a J-Link that crashed can leave an unfinished line on stdout, and then the
number would not stand alone on its line.

When the wrapper refuses, let it also print the reason, on a line of its own: tan shows that line. With
`0` and no other line, tan can only say that the wrapper refused and gave no reason, and points to the
wrapper's own log or its reservation.

The board repeat test reads the line in tan's J-Link transcripts. `tan probe` and `tan flash --ram`
save both streams of every call there. A `tan flash` that writes flash memory does not do so for
every call yet; where a call is missing, the
repeats of that run count as not known. The same holds for a wrapper that is stopped from outside,
for example at tan's time limit, because it cannot print the line.

## A named place requires the wrapper

When `JLINK_RUN_PLACE` is set, the only J-Link program `tan reset` will spawn is
the trusted wrapper. With no `--jlink`, a trusted `TAN_JLINK_WRAPPER` is used ahead
of `TAN_JLINK`, PATH and `/opt/SEGGER`; an explicit `--jlink` still wins but must
resolve to that same file. If the wrapper is unset, unsafe or not the resolved
program, the run is refused as `reset.wrapper-required` BEFORE any spawn, because a
raw `ShowEmuList` would enumerate every probe on the host, including other places'.

A named place also requires the per-session lease (tan-cli#1457), checked by the very
helper `tan flash --raw` uses (`flash_raw._reservation_refusal`) before any spawn: this
shell must have run `eval "$(scripts/bench/tan-lease.sh acquire <place>)"` so
`TAN_LEASE_NONCE` matches the 0600 lease file for exactly that place, `labgrid-client`
must show you as the holder of the same acquisition (`changed:`), and
`--probe-usb-path` must equal the place's `swd` port (so a place run without
`--probe-usb-path` is refused). labgrid's holder name is `<host>/<user>`, the same for
every session of one user, so without the nonce a second session could pulse nRESET on
a board the first is using and destroy its VBAT/BKRAM evidence. Any failure is
`reset.reservation-required` (exit 1), nothing spawned. When the probe is not on USB because
an earlier J-Link was stopped, tan first waits for it and then makes this check (tan-cli#1745).
labgrid can see the probe later than tan. So when only the USB path of the `swd` port is missing,
tan repeats the whole check for up to about 8 s; `tan flash --raw` does the same. Every other
failure is refused at once.

Plain `tan-lease.sh acquire` refuses a place that is already acquired, including by
you. A bench flow that must keep the place reserved throughout (for example to read
the board before the reset) holds it at the start and adopts it for the reset
(tan-cli#1646), so the place is never released in between:

```sh
eval "$(scripts/bench/tan-lease.sh hold <place>)"            # start of the flow: TAN_HOLD_NONCE
# ... read the board ...
eval "$(scripts/bench/tan-lease.sh acquire --adopt <place>)" # TAN_LEASE_NONCE
JLINK_RUN_PLACE=<place> tan reset --probe-usb-path <path> ...
scripts/bench/tan-lease.sh release <place>   # removes the adopted lease only
scripts/bench/tan-lease.sh release <place>   # releases the hold and the place
```

`hold` acquires the place and writes a 0600 hold record with a private hold nonce.
`--adopt` writes the lease only when `TAN_HOLD_NONCE` matches that record, the record's
`changed:` is still the place's current one, and `labgrid-client show` names you
(`<host>/<user>`) as the single holder. A place held with a plain
`labgrid-client acquire` has no hold record and can never be adopted: release it and
use `hold` (or plain `acquire`) instead. The adopted lease records `adopted=1`.

labgrid refuses a place while one of its resources is missing, for example when the
serial adapter is unplugged. The script then names the resource. To take the place
without it, use `acquire --allow-unmatched` (tan-cli#1707):

```sh
eval "$(scripts/bench/tan-lease.sh acquire --allow-unmatched <place>)"
```

A place that somebody already holds stays refused, and tan checks the lease, the
holder and the probe as before. Without the place's `swd` resource, tan still refuses.
`hold` and `acquire --adopt` do not take the option.

A session that died without `release` leaves its records behind, and `hold`/`acquire`
then refuse with `... exists`. After checking with `labgrid-client -p <place> show` that
no live session of yours still uses the place, clear it by hand:

```sh
rm -f ~/.cache/alplab-leases/<place>.lease ~/.cache/alplab-leases/<place>.hold
labgrid-client -p <place> release
```

Without a place, the guarded two-pass path with a real JLinkExe is unchanged.
Timing seen on evk-02: about 47 s from start to pulse single-spawn and about 96 s
two-pass; that is the wrapper's latency (#1462), not tan's.
