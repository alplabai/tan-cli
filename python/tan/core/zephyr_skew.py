# SPDX-License-Identifier: Apache-2.0
"""`tan build`'s Zephyr pin-vs-workspace check (tan-cli#1606). Pure: the caller reads
the two files and passes their text.

An alp-sdk tree pinned to one Zephyr (`west.yml`, `- name: zephyr` / `revision: v4.5.0`)
built in a workspace checked out at another (`zephyr/VERSION`) failed deep in devicetree
(`undefined node label 'lptimer0'`) and the envelope said only `slice ... terminated with
exit code: 1`. This is the comparison `tan doctor`'s `zephyrVersion` check makes
(`doctor_cmd.zephyr_version_preflight_check`): the same two parsers, compared as full
`MAJOR.MINOR.PATCH` strings, never a `MAJOR.MINOR` truncation (tan-cli#159), made before
anything is built:

* any difference -> `MISMATCH` (`build.zephyr-version-mismatch`, an error; the build is
  refused). A patch-level skew is as much a different Zephyr as a minor one.
* either side unreadable -> `UNCHECKED` (`build.zephyr-version-unchecked`, info: the
  check did not run).

Like doctor, the comparison ignores pre-release suffixes: `parse_version_tag` drops
`-rc1` from the pin and `parse_zephyr_version_file` does not read `EXTRAVERSION`, so an
rc workspace against the matching release pin compares equal.
"""
from __future__ import annotations

from tan.core.bootstrap import parse_west_zephyr_pin, parse_zephyr_version_file

MISMATCH = "mismatch"
UNCHECKED = "unchecked"


def _unchecked_reason(west_yml: str | None, pin: str | None, workspace: str) -> str:
    if west_yml is None:
        return "the SDK's west.yml is missing or unreadable"
    if pin is None:
        return "the SDK's west.yml names no tagged `zephyr` revision"
    return f"{workspace}/zephyr/VERSION is missing or unreadable"


def zephyr_skew(
    west_yml: str | None, version_file: str | None, workspace: str
) -> tuple[str, str] | None:
    """`(kind, message)`, or `None` when the workspace Zephyr equals the SDK pin.

    `west_yml` is the SDK's `west.yml` text and `version_file` the workspace's
    `zephyr/VERSION` text; `None` means the file could not be read."""
    pin = parse_west_zephyr_pin(west_yml) if west_yml is not None else None
    have = parse_zephyr_version_file(version_file) if version_file is not None else None
    if pin is None or have is None:
        return (UNCHECKED,
                f"the Zephyr version check did not run: "
                f"{_unchecked_reason(west_yml, pin, workspace)}, so the SDK pin and the "
                "workspace Zephyr were not compared")
    if have == pin:
        return None
    return (MISMATCH,
            f"the SDK's west.yml pins Zephyr v{pin} but the workspace {workspace} has "
            f"Zephyr v{have}; a build against the wrong Zephyr fails deep in devicetree or "
            f"Kconfig. Nothing was built. Fix: run `tan bootstrap` (or `west update` in "
            f"{workspace}) to move the workspace to v{pin}, or check out the alp-sdk revision "
            f"that pins v{have}.")
