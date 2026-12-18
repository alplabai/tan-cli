<!-- SPDX-License-Identifier: Apache-2.0 -->
# Development

Building and testing `tan` itself. Back to the [README](../README.md).


New implementation work belongs under `python/`:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -e "./python[monitor]"
.venv/bin/python -m pip install pytest
(cd python && ../.venv/bin/python -m pytest tests -q)
python3 python/scripts/version_check.py --selftest --self
```

**Always install into a venv you create — never a bare `pip install -e ./python`
or `pip install --user -e ./python`.** Run without an active venv, that writes
an editable install into your OS user site-packages, and from that moment
every bare `python3` process on the machine resolves `import tan` to
whichever checkout was installed last, regardless of which worktree it is
actually running in — including another developer's or another agent's
checkout, on a shared box (tan-cli#665). It costs nothing to notice while it
is happening: `tan --version` and `which tan` keep answering normally, so a
full `pytest tests -q` run can report hundreds of misleading failures (or,
worse, a false green) with no other symptom. `tests/conftest.py`'s
`tan_under_test` fixture refuses loudly at session start if `import tan`
resolves to anything outside this checkout's own `python/` — that is the
backstop, not a substitute for using a venv in the first place.

That run means the same thing on every machine, including a bench host with
real debug tooling installed. The suite neutralises the debug/flash probe
identities — `JLinkExe`, `openocd`, `pyocd`, `west` and friends —
for its own duration (`python/tests/conftest.py`, `PROBE_TOOLS`), so a
which()-gated branch answers the way it answers on a CI runner rather than the
way this host happens to be provisioned. Before that (tan-cli#603) seven
`test_flow_d_preflight_*` cases passed locally and failed on ubuntu, windows
and macos at once. Ordinary host tooling — `git`, `python3`, `sleep`, the
coreutils the installer-script tests execute — is left alone. A test that
needs a probe tool present seeds its own and points `PATH` at it, which is
what makes the inventory readable in the test.

Useful directories:

```text
python/tan/commands/   command orchestration, filesystem and subprocess work
python/tan/core/       domain logic and wire models
python/tan/planner/    in-process planner, mirrored from alp-sdk
python/tan/templates/  project templates included in the package
python/tests/          unit, conformance, parity, and repository gates
contract/              the JSON envelope goldens shared with alp-sdk-vscode
```

Release assets are PyInstaller freezes of `python/`. The Rust implementation
this program was ported from is deleted; the behaviour it was measured against
survives as the frozen captures under `python/tests/fixtures/oracle_captures/`.

