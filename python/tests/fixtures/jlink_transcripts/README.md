<!-- SPDX-License-Identifier: Apache-2.0 -->
# Recorded J-Link Commander transcripts, one directory per version

`tests/core/test_jlink_output.py` reads every `<version>/<scenario>.txt` here and checks it
against the facts it expects for that scenario, so that a new J-Link version needs a
recording and no new test. Example: `V10.16/identify.txt`.

There are no files yet. The V9.74 recordings are older and live in
`tests/core/jlink_crash_transcripts.py` and `tests/fixtures/jlink_halt_m55_he_v974.txt`.
V9.50 and V10.16 are to be recorded on the bench.

| Scenario | Session to record (E1M-AEN803, M55-HE) |
|---|---|
| `identify` | `tan probe identify`: the `dpidr` session |
| `attach` | `tan probe identify --attach --core m55_he`: the `attach` session |
| `halt` | `tan probe regs --core m55_he`: the `regs` session |
| `no-power` | `tan probe identify` with the board switched off |

Copy the text below `## stdout` of the session from the file in `data.transcriptPath`.
Replace the probe serial number by `600000000` and remove host names, user names and paths;
change nothing else. Only real recordings belong here, never a transcript written by hand.
