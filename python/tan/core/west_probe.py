# SPDX-License-Identifier: Apache-2.0
"""What a build says to `west flash` with Zephyr's `jlink` runner (tan-cli#1693). Pure. From `domains.py`,
`run_common.py` and the runners `core.py` and `jlink.py` of Zephyr 4.4.1 and 4.5.0: the arguments of the build
come before those of the command line, and the last `--dev-id` counts."""
from __future__ import annotations

import re
from typing import Any

#: Each can name another probe than `--dev-id` does, or say that its value is no serial number.
_NAMES_A_PROBE = ("--tool-opt", "-O", "--pre-script-cmd", "--flash-script", "--dev-id-type")
#: `-USB 0` to `-USB 3` can mean a place in J-Link's list, so one digit is no serial number.
_SERIAL = re.compile(r"0*[1-9][0-9]+")


def _mapping(text: str) -> dict[str, Any]:
    import yaml  # noqa: PLC0415 -- `import tan.cli` must not pay for it (tan-cli#810)

    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}
    return doc if isinstance(doc, dict) else {}


def names_a_probe(runners_yaml: str) -> str | None:
    """The first argument of the build for `jlink` that can name a probe beside `--dev-id`."""
    args = _mapping(runners_yaml).get("args")
    ours = args.get("jlink") if isinstance(args, dict) else None
    for word in map(str, ours if isinstance(ours, list) else ()):
        name = "-O" if word.startswith("-O") else word.partition("=")[0]
        if name in _NAMES_A_PROBE:
            return name
    return None


def flashed(domains_yaml: str, folders: list[str]) -> list[str]:
    """Those of `folders`, one for each domain, that `west flash` writes: a `BUILD_ONLY` image is not in
    `flash_order`."""
    doc = _mapping(domains_yaml)
    order = doc.get("flash_order")
    if not folders or not isinstance(order, list):
        return folders
    return [folder for domain, folder in zip(doc["domains"], folders) if domain.get("name") in order]


def is_serial(text: str) -> bool:
    return _SERIAL.fullmatch(text.strip()) is not None
