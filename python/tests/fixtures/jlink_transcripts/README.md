<!-- SPDX-License-Identifier: Apache-2.0 -->
# Recorded J-Link Commander transcripts, one directory per version

`tests/core/test_jlink_output.py` reads every `<version>/<scenario>.txt` here and checks it
against the facts it expects for that scenario, so that a new J-Link version needs a
recording and no new test. Example: `V10.16/connect.txt`.

Recorded on an E1M-AEN803 (M55-HE) with a J-Link V13. Older V9.74 recordings are in
`tests/core/jlink_crash_transcripts.py` and `tests/fixtures/jlink_halt_m55_he_v974.txt`.

| Scenario | Session | V9.74 | V10.16 |
|---|---|---|---|
| `open` | `ShowEmuList USB`, `ShowHWStatus`; no serial selected | yes | yes |
| `connect` | DP-level read, `connect` to the HE, `mem32`; no serial selected | yes | yes |
| `connect-wrong-ap` | the same with an access port that is not there: J-Link connects under reset | yes | yes |
| `unknown-device` | `device NO_SUCH_DEVICE_XYZ`, no `connect` | yes | yes |
| `flash-ram` | the load session of `tan flash --ram` | yes | yes |
| `ram-start` | the same with the start checks of tan-cli#1703: `Regs` and DHCSR around `go` | yes | yes |
| `ram-start-caches` | `ram-start` with the cache reset of tan-cli#1698, over a program that ran from MRAM with both caches on; the 1024 single writes from before tan-cli#1750 | yes | yes |
| `ram-start-cache-routine` | the same with the routine of tan-cli#1750 | to do | to do |
| `ram-start-core-pc` | `ram-start`, and the PC also read from the core (DCRSR, DCRDR) before `go` | yes | yes |
| `ram-start-halted` | the same with `BKPT` written over the entry, and `Sleep 200` and `Regs` after `go` | yes | yes |
| `ram-go-while-running` | `ram-start` with a second `go` and DHCSR read while the core runs | yes | yes |
| `ram-start-locked-up` | the same, started while the core was in a HardFault, and a second `go`: the core locks up | to do | yes |
| `ram-setpc-refused` | the same with `setpc nonsense`; `-ExitOnError 1` ends it there with exit code 1 | yes | yes |
| `halt-check` | the halt check of `tan flash --ram` (tan-cli#1743); a new session 5 s and 60 s later found the core still halted | yes | yes |
| `halt-release` | the session that lets that core run again, recorded with `-ExitOnError 1`, which tan leaves out | yes | yes |
| `core-size-he`, `core-size-hp` | `connect` to one core and `mem32 0xE001E014, 1` (DTCMCR, tan-cli#1756), without a halt | to do | yes |
| `core-proof-flash` | the halt check of a Flow D write with `mem32 0xE001E014, 1` as its last read, halted M55-HE | to do | yes |
| `core-proof-ram` | the same check of `tan flash --ram` | to do | yes |
| `watchdog-off` | the lines of tan-cli#1754 over a watchdog that ran, without a write; the two files have the names that tan uses | to do | yes |
| `watchdog-ctrl-set` | the same with the registers locked: J-Link ends the script at the check of CTRL, exit code not 0 | to do | yes |
| `watchdog-load-other` | the same with another value in LOAD: J-Link ends the script at the check of LOAD, exit code not 0 | to do | yes |
| `other-core-read`, `other-core-hold`, `other-core-read-held`, `other-core-release` | in this order: the M55-HP read, halted, read again and let go through its own debug port without `connect` (tan-cli#1825); the uptime, the model and the hardware version of the probe are taken out | not recorded yet | yes |
| `other-core-read-reset-mark` | the first `other-core-read` after a reset by J-Link (`RSetType 2`, `r`) of a board whose M55-HP was held: it runs again, and its DHCSR has the mark of the reset; the same parts are taken out | not recorded yet | yes |
| `other-core-read-no-answer` | `other-core-read` after a flash write and a reset, when the boot list on the board starts no program on the M55-HP: every read of its port fails, and J-Link ends with exit code 0; the same parts are taken out | not recorded yet | yes |
| `hang-flash-ram` | `ram-start`, hung after `S/N:` until SIGTERM ended it after 524 s | yes | never seen |
| `crash-open` | the `open` session, SIGSEGV after `S/N:` (exit 139) | yes | never seen |
| `crash-flash-ram` | a `tan flash --ram` session, SIGSEGV after `S/N:` (exit 139) | yes | never seen |
| `identify` | `tan probe identify`: the `dpidr` session | to do | to do |
| `attach` | `tan probe identify --attach --core m55_he`: the `attach` session | to do | to do |
| `halt` | `tan probe regs --core m55_he`: the `regs` session, with the read of tan-cli#1756 | to do | yes |
| `no-power` | `tan probe identify` with the board switched off | yes | yes |
| `unknown-exec` | `exec` with an unknown command and with bad values | yes | yes |
| `probe-busy` | DP-level read while OpenOCD holds the probe's USB interface | yes | yes |
| `wrong-serial` | DP-level read, `SelectEmuBySN` with a serial number that is not there | yes | yes |

J-Link ended with exit code 0 in the last four, too.

Copy the standard output of J-Link, or the text below `## stdout` of the session from the file in
`data.transcriptPath`. Replace every digit of the probe serial number by `0`, and remove host names,
user names, paths and the lines of a wrapper script; change nothing else. Only real recordings
belong here, never a transcript written by hand.
