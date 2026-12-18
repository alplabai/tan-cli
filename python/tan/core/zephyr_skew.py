# SPDX-License-Identifier: Apache-2.0
"""`tan build`'s Zephyr pin-vs-workspace check (tan-cli#1606). Pure: the caller reads
the two files and passes their text.

An alp-sdk tree pinned to one Zephyr (`west.yml`, `- name: zephyr` / `revision: v4.5.0`)
built in a workspace checked out at another (`zephyr/VERSION`) failed deep in devicetree
(`undefined node label 'lptimer0'`) and the envelope said only `slice ... terminated with
exit code: 1`. Same comparison as `tan doctor`'s `zephyrVersion` (full
`MAJOR.MINOR.PATCH`, the same two parsers), made before anything is built:

* `MAJOR.MINOR` differs -> `MISMATCH` (`build.zephyr-version-mismatch`, an error; the
  build is refused).
* only `PATCH` differs -> `PATCHLEVEL` (`build.zephyr-patchlevel-mismatch`, a warning; the
  build runs). alp-sdk's `docs/zephyr-version-policy.md` records a patch release within
  one line as "no API change, no recompile needed beyond a `west update`".
* either side unreadable -> `UNCHECKED` (`build.zephyr-version-unchecked`, info: the
  check did not run).
"""
from __future__ import annotations

from tan.core.bootstrap import parse_west_zephyr_pin, parse_zephyr_version_file

MISMATCH = "mismatch"
PATCHLEVEL = "patchlevel"
UNCHECKED = "unchecked"


def zephyr_skew(
    west_yml: str | None, version_file: str | None, workspace: str
) -> tuple[str, str] | None:
    """`(kind, message)`, or `None` when the workspace Zephyr equals the SDK pin.

    `west_yml` is the SDK's `west.yml` text and `version_file` the workspace's
    `zephyr/VERSION` text; `None` means the file could not be read."""
    pin = parse_west_zephyr_pin(west_yml) if west_yml is not None else None
    have = parse_zephyr_version_file(version_file) if version_file is not None else None
    if pin is None or have is None:
        why = (
            "the SDK's west.yml names no tagged `zephyr` revision" if pin is None
            else f"{workspace}/zephyr/VERSION is missing or unreadable"
        )
        return (UNCHECKED,
                f"the Zephyr version check did not run: {why}, so the SDK pin and the "
                "workspace Zephyr were not compared")
    if have == pin:
        return None
    fix = (f"run `tan bootstrap` (or `west update` in {workspace}) to move the workspace "
           f"to v{pin}, or check out the alp-sdk revision that pins v{have}")
    if have.split(".")[:2] != pin.split(".")[:2]:
        return (MISMATCH,
                f"the SDK's west.yml pins Zephyr v{pin} but the workspace {workspace} has "
                f"Zephyr v{have}; a build against the wrong Zephyr fails deep in devicetree or "
                f"Kconfig. Nothing was built. Fix: {fix}.")
    return (PATCHLEVEL,
            f"the SDK's west.yml pins Zephyr v{pin} but the workspace {workspace} has "
            f"Zephyr v{have} (patch level only); building anyway. Fix: {fix}.")
