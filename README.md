<!-- SPDX-License-Identifier: Apache-2.0 -->
# tan

[![ci](https://github.com/alplabai/tan-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/alplabai/tan-cli/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/alplabai/tan-cli?sort=semver)](https://github.com/alplabai/tan-cli/releases/latest)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

`tan` is the Alp Lab command line for building, flashing and monitoring
[Alp SDK](https://github.com/alplabai/alp-sdk) boards (E1M and E1M-X modules).
Describe the board in one `board.yaml`, then let `tan` plan and run the build,
program the hardware and open the serial console. It runs on Linux, macOS and
Windows; VS Code is optional.

## Install

Linux and macOS (needs `curl` or `wget`, plus `tar` and `sha256sum`/`shasum`):

```sh
curl -fsSL https://raw.githubusercontent.com/alplabai/tan-cli/main/install.sh | sh
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/alplabai/tan-cli/main/install.ps1 | iex
```

The installer downloads the release for your platform and verifies its SHA-256.
Then check it with `tan --version` and `tan doctor`.

Other options (`wget`, system-wide, a pinned version, installing from source)
and what a build needs on the host are in [docs/install.md](docs/install.md).

## Quickstart

From an empty directory, to a flashed board:

```sh
git clone https://github.com/alplabai/alp-sdk
tan bootstrap --sdk-root ./alp-sdk   # one-time: west, Zephyr, toolchain
tan init --name my-app               # scaffold a project
cd my-app
tan build                            # build every core
tan run --flash                      # flash the board (some flash methods also need --confirm)
tan monitor                          # open the serial console
```

`tan validate` checks `board.yaml` before a build and `tan size` reports the
firmware footprint. The step-by-step version, with what each command writes, is
in [docs/quickstart.md](docs/quickstart.md).

## Common commands

| Command | What it does |
| --- | --- |
| `tan init` | Scaffold a project from a template or an SDK example |
| `tan validate` | Check `board.yaml` |
| `tan build` | Build every core of the project |
| `tan run --flash` | Build, then flash (or run a `native_sim` build) |
| `tan flash` | Flash an existing build; `--dry-run` only shows what it would write |
| `tan monitor` | Serial console to the board |
| `tan size` | Firmware size against the module memory budget |
| `tan image` | Assemble a flashable image bundle |
| `tan clean` | Remove build output |
| `tan doctor` | Diagnose whether this host can build and flash |
| `tan bootstrap` | Set up west, Zephyr, Python deps and the toolchain |
| `tan probe`, `tan reset` | J-Link probe (read-only identify/read/dump/boot-list; `regs` halts, reads and resumes); one nRESET pulse |
| `tan model` | Build and screen AI models for the NPU |

`tan --help` lists everything, and `tan <command> --help` documents the flags.
Flash variants (RAM-run, ATOC replacement), probe, reset and monitor capture are
covered in [docs/commands.md](docs/commands.md).

## Choosing an SDK version

Commands find alp-sdk from `--sdk-root`, then the project's `.alp/sdk-path`
pin, then your default SDK, then a nearby `alp-sdk` checkout. Pass
`--sdk-root /path/to/alp-sdk` to be explicit. Details in
[docs/commands.md](docs/commands.md#choosing-an-sdk).

## Alp Platform releases

An Alp Platform release is one dated, tested set of tan, alp-sdk, the VS Code
extension and bridge firmware. `tan platform use 26.11` pins a workspace to one,
and `tan platform show` reports it. Pinning is optional and never flashes
firmware. See [docs/commands.md](docs/commands.md#alp-platform-releases).

## More

- [Installing tan](docs/install.md) and [quickstart in detail](docs/quickstart.md)
- [Commands, SDK selection, Alp Platform](docs/commands.md)
- [Automation and JSON output](docs/automation.md) for scripts, CI and editors
- [How tan fits with alp-sdk](docs/architecture.md)
- [Development and contributing](docs/development.md)
- [Release assets and verification](docs/release-contract.md)
- [The board repeat test](docs/board-repeat-test.md)
- [SETOOLS setup](docs/setools.md), [roadmap](docs/ROADMAP.md), [changelog](CHANGELOG.md)

Licensed under [Apache-2.0](LICENSE).
