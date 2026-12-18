<!-- SPDX-License-Identifier: Apache-2.0 -->
# Automation and JSON output

How to drive `tan` from scripts, CI and editors.


Add `--format json` for machine-readable output:

```sh
tan build --format json
```

The stable top-level envelope is:

```text
{command, ok, exitCode, project, data, issues}
```

plus an optional `sdk` object, present only on commands that resolved an
alp-sdk checkout -- absent, never null, when none was resolved.

**You do not need a flag for this.** tan already treats a run as
non-interactive when `stdin` or `stderr` is not a terminal — piped, redirected,
or a CI runner — and `--format json` settles it on its own, whatever the
terminal looks like. That rule is applied unasked (`tan/core/consent.py`'s
`can_prompt`, whose `not json_mode` is an unconditional term). It reads `stdin`
and `stderr` and deliberately never `stdout` — which matters more than it
sounds, because in text mode nothing is written to stdout at all
(`tan/env.py`). `stderr` is therefore both the report channel and half the
consent gate: `tan doctor --fix 2> log.txt` from a real terminal is treated as
unattended and the fix is suppressed (`doctor.fix-suppressed`), while
`> log.txt` leaves consent untouched and captures an empty file. Where a
command has a documented default it takes it; where it has none it fails rather
than asking.

`--ci` and `--non-interactive` exist as explicit "do not ask me" signals on top
of that, and **every registered command parses them**:
`tan/core/global_flags.py` holds the shared spec and injects it into any
command that does not already declare the flag itself. What keeps that true is
split in two. `tests/gates/test_global_flags_gate.py` fails the build for the
30 commands that reject an unknown option; it cannot speak for `lock`,
`migrate` and `quality`, which register `ignore_unknown_options`
(`west_forward_cmd.py`) and would swallow an undeclared flag into the `west`
passthrough rather than reject it — those three are held by
`test_west_forward_command.py`'s
`test_a_leading_global_flag_is_consumed_not_forwarded`. They are not ROOT
options either: a leading one is relocated across the subcommand boundary, so
`tan --ci doctor` and `tan doctor --ci` are the same run, while a bare
`tan --ci` with no subcommand is `No such option: --ci`.

`tan build` accepts all ten of the shared flags (`global_flags.py`'s
`_GLOBAL_FLAG_SPECS`) — zero of them refuse the invocation. Three —
`--project`, `--board-yaml`, `--sdk-root` — are already declared by `build`
itself and pass through untouched. The other seven — `--target`, `--all`,
`--verbose`, `--quiet`, `--no-color`, `--non-interactive`, `--ci` — are
accepted and dropped, the SAME `accept_global_flags` mechanism 17 other
commands already use: the oracle's own `cli.rs` declares them ONLY on the
shared `GlobalArgs` struct and `build`'s Rust handler never read them either,
so this is not a narrower stand-in for refusing them, it is the identical
oracle behaviour.

Separately, four flags LOCAL to `build` — never part of the shared set —
still refuse the invocation outright (tan-cli#427): `--plan`, `--manifest`,
`--manifest-from` and `--no-auto-bootstrap`. Each is RETIRED rather than
deferred or accepted — parsed (never a Click typo error) but refused with
`build.flag-retired` (exit 2), naming what to do instead directly in the
message: `--plan-from` (with `--materialise`/`--execute`) for `--plan`, a
native `tan build`'s own `build/system-manifest.yaml` for `--manifest`,
opening the file directly for `--manifest-from`, and running `tan bootstrap`
yourself for `--no-auto-bootstrap` — this port has no implicit "run
`tan bootstrap` on a missing Zephyr workspace" trigger for that one to
disable, and is not building one just to give the flag something to switch
off, so it is retired outright rather than left pending.
`--plan-from`, `--materialise`, `--native`, `--execute`, `--build-root`,
`--format` and `--pristine` are unaffected by either bucket:

```console
$ tan build --ci --plan-from plan.json --format json
{"command":"build","ok":true,"exitCode":0,"project":{...},
 "data":{"schemaVersion":1,...},"issues":[]}
$ tan build --no-auto-bootstrap --format json
{"command":"build","ok":false,"exitCode":2,...,"issues":[{"code":"build.flag-retired",
 "severity":"error","message":"`--no-auto-bootstrap` is retired: `tan build` never
 bootstraps implicitly, so there is nothing for it to disable -- run `tan bootstrap`
 yourself when a workspace needs preparing."}]}
```

So a script that adds `--ci` to every tan invocation no longer breaks on
`build` — none of the ten shared flags refuse. Of the four BUILD-local flags
that do refuse, each names itself and says what to run instead:
`--no-auto-bootstrap` is retired rather than pending (tan-cli#427), because
`tan build` never bootstraps implicitly. Elsewhere `--ci` does three separate
things, and only the first is consent:

* **Consent**, on the two commands that read the flag for it — `doctor --fix`
  (`doctor_cmd.py`'s `fix_allowed`) and `scaffold` (`scaffold_cmd.py`'s
  `interactive`), both through `can_prompt`. This is the half worth reaching
  for: it is what stops `tan doctor --fix` running unattended
  `winget install`s under a pty-allocating runner. It is NOT the whole
  prompting surface, though — `new-som` prompts too, gates on stdio alone
  (`stdin_is_tty() and stderr_is_tty()`, `new_som_cmd.py`) and `del`s both
  flags unread, so under that same pty-allocating runner `tan new-som --ci`
  blocks on `New SoM SKU (E1M-<UPPERCASE> shaped)` forever. Pass its required
  flags there instead.
* **Colour**, which has nothing to do with prompting. Inside `tan/env.py`'s
  `use_color` (`if no_color or ci or no_color_requested()`) `--ci` is a second
  spelling of `--no-color`, so on `doctor` and `size` — that helper's only two
  callers — it changes text output where no prompt was ever possible. It is not
  a synonym outside it: `faultdecode` colours through its own
  `_use_color(no_color)` and ignores `--ci`. `--non-interactive` changes colour
  nowhere.
* **The refusal message.** Where stdio is already non-tty the rule above has
  decided first, but `--ci` still names itself in `doctor`'s
  `doctor.fix-suppressed` reason list — an `issues[]` difference a JSON
  consumer sees.

Rely on the stdio rule for the consent half; reach for `--ci` on `doctor` and
`scaffold` when you want that refusal regardless of what stdio looks like —
`build` accepts and drops `--ci` (and `--verbose`, `--quiet`, `--no-color`,
`--target`, `--all`, `--non-interactive`) identically, doing nothing with any
of them.

