<!-- SPDX-License-Identifier: Apache-2.0 -->
# Installing tan

Moved from the root README. Back to the [README](../README.md).

## Installer (recommended)

**Prerequisites.** On Linux and macOS the installer needs a downloader --
`curl` **or** `wget`, either one -- plus `tar` and `sha256sum` (macOS:
`shasum`). Nothing else. `tar` and the digest tool are already present on a
stock Debian/Ubuntu and on macOS; a downloader is not. A pristine
`ubuntu:24.04` has neither `curl` nor `wget`, so the command below fails there
with `bash: curl: command not found` until you install one:

```sh
sudo apt-get update && sudo apt-get install -y curl   # or: wget
```

That also pulls `ca-certificates`, which `ubuntu:24.04` does not ship either
and which the download needs. On Windows, `install.ps1` uses only PowerShell
built-ins, so there is nothing to install first.

Linux and macOS:

```sh
curl -fsSL https://raw.githubusercontent.com/alplabai/tan-cli/main/install.sh | sh
```

The same install with `wget`, if that is the downloader the host has:

```sh
wget -qO- https://raw.githubusercontent.com/alplabai/tan-cli/main/install.sh | sh
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/alplabai/tan-cli/main/install.ps1 | iex
```

The installers download the release for your platform, verify its SHA-256
digest, and install it for the current user. Open a new terminal if `tan` is not
immediately on `PATH`.

That prerequisite list is the whole of it, and it is deliberately shorter than
the one a *build* needs: the release asset is a self-contained freeze, so the
installed `tan` runs on a host with no `python3`, no `git` and no compiler --
`tan --version` and `tan doctor` both work there. Building firmware needs more;
see [What a build needs](#what-a-build-needs) below.

For a system-wide install, pass `--system` (Unix) or `-System` (Windows)
through to the script -- piping straight into `sh` or `iex` swallows a bare
`--system`/`-System` before the installer ever sees it:

```sh
curl -fsSL https://raw.githubusercontent.com/alplabai/tan-cli/main/install.sh | sh -s -- --system
```

```powershell
&([scriptblock]::Create((irm https://raw.githubusercontent.com/alplabai/tan-cli/main/install.ps1))) -System
```

See [`docs/release-contract.md`](release-contract.md) for asset names,
manual verification, and OS support.

Every release from v0.5.0 on publishes four archives:

- Windows x64
- Linux x64 with glibc
- macOS x64
- macOS arm64

Linux arm64, Linux musl, and Windows arm64 do not have prebuilt archives.
Install from source on those hosts.

## From source

Python 3.12 or newer is required. Install into a virtual environment, not the
system interpreter: on a PEP 668 host (Debian/Ubuntu, including stock
`ubuntu:24.04`) a bare `python3 -m pip install ./python` refuses with
`error: externally-managed-environment` instead of installing anywhere.
Debian/Ubuntu's `python3` package also does not include `venv` itself --
`python3 -m venv` fails there until `python3-venv` is installed:

```sh
sudo apt-get install -y python3-venv   # Debian/Ubuntu only
git clone https://github.com/alplabai/tan-cli
cd tan-cli
python3 -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\Activate.ps1
python3 -m pip install ./python
tan --version
```

Two development builds can have the same version. When you work on tan, install it
with `python3 -m pip install -e ./python`: `tan doctor` and
`tan --version --format json` then also show the commit. Name it in a bug report,
and say if you changed files, because tan does not check that. An install from a
`git+https` address shows its commit too; a copy made by the command above does not.

For serial monitoring, install the optional dependency from the checkout:

```sh
python3 -m pip install "./python[monitor]"
```

`tan` is not on PyPI **yet**: `release.yml`'s `publish_pypi` job exists and is
opt-in, off until the repository variable `TAN_PYPI_PUBLISH` is `true` and a
pending publisher is configured on pypi.org (tan-cli#1054). PyPI is the
intended standalone channel; the npm shim that used to be advertised here is
retired, and the `alp-tan-cli` crate on crates.io is a stale v0.4-era Rust CLI,
no longer built from this repository and not the current program. Until the
first upload lands, use a GitHub release or a source checkout.

## What a build needs

Getting `tan` onto the host and building firmware with it are different sets
of tools, and only the first one is short. A build needs, on `PATH`:

- **Linux:** `git`, `cmake`, `python3`, `ninja`, `xz`, `wget`.
- **macOS:** `git`, `cmake`, `python3`, `ninja`.
- **Windows:** `git`, `cmake`, `python`, `ninja`.

Beyond that list: on Debian/Ubuntu `tan bootstrap` cannot create its workspace
virtual environment until `python3-venv` is installed. On native Windows, `west sdk
install` needs a 7-Zip-compatible archive tool on `PATH` instead -- west
delegates `.7z` extraction to `patoolib`, which shells out to an external
`7z`/`7za`/`7zr`/`7zz`/`7zzs`/`unar` binary and has no pure-Python fallback
(`winget install -e --id 7zip.7zip`). `tan doctor` has a dedicated `sevenZip`
check for this, on every native-Windows host: it warns when none of those
binaries is on `PATH` and names the same `winget` command. It does not wait for
the Zephyr SDK to be missing first — a host that already has the SDK and no
7-Zip is exactly the host whose next `west sdk install` dies with
`Zephyr SDK setup requires '7z'` (tan-cli#736). `tan bootstrap`'s own
cross-toolchain phase (below) extracts the Windows `.7z` archives itself and
checks for a 7-Zip before downloading anything, refusing cleanly instead.

Do not assemble any of these lists by hand. `tan doctor` reads its checks from
the SDK's own `metadata/bootstrap.json`, so it stays correct when the SDK
changes it, and it names what is missing on *this* host -- Windows included --
together with the command that fixes it:

```text
bootstrap.prerequisites-missing: missing from PATH: cmake, ninja
doctor.zephyr-sdk: Zephyr SDK toolchain not detected (ZEPHYR_SDK_INSTALL_DIR unset)
                   -- run `tan bootstrap`
doctor.west-resolved: west resolved neither through the workspace venv nor PATH
                   -- no build slice can be executed. Run `tan bootstrap`
```

`tan doctor` needs none of those tools itself, so run it first, on the bare
host, rather than guessing -- this holds on Windows exactly as it does on
Linux and macOS.

