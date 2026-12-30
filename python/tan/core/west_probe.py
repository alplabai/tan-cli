# SPDX-License-Identifier: Apache-2.0
"""Which J-Link probe a `west flash` with Zephyr's `jlink` runner takes (tan-cli#1693). Pure.

Read in `scripts/west_commands/runners/jlink.py` and `run_common.py` of Zephyr 4.4.1: without `--dev-id` the
runner names no probe to J-Link. The arguments in the build's `runners.yaml` come before those of the command
line, and the last `--dev-id` counts."""
from __future__ import annotations

import re
from dataclasses import dataclass

#: J-Link's own options, in `--tool-opt`, and its script command, in `--pre-script-cmd`.
_OTHER_WAY = re.compile(r"(?:^|[\s=])-(?:USB|IP)\b|SelectEmuBySN", re.IGNORECASE)
#: `-USB 0` to `-USB 3` can mean a place in J-Link's list, so one digit is no serial number.
_SERIAL = re.compile(r"0*[1-9][0-9]+")


@dataclass(frozen=True)
class Choice:
    """What the build says about the probe."""

    #: `--dev-id` or its old name `--id`
    dev_id: bool = False
    #: in a way that a later `--dev-id` does not replace
    other: bool = False
    #: `--dev-id-type` is there, so this runner knows it, and it can say that a number is no serial number
    typed: bool = False

    @property
    def made(self) -> bool:
        return self.dev_id or self.other


def choice(runners_yaml: str) -> Choice:
    """From the text of `<build dir>/zephyr/runners.yaml`."""
    import yaml  # noqa: PLC0415 -- `import tan.cli` must not pay for it (tan-cli#810)

    try:
        doc = yaml.safe_load(runners_yaml)
    except yaml.YAMLError:
        return Choice()
    args = doc.get("args") if isinstance(doc, dict) else None
    ours = args.get("jlink") if isinstance(args, dict) else None
    if not isinstance(ours, list):
        return Choice()
    words = [str(word) for word in ours]
    dev_id, typed = "", False
    for word, after in zip(words, [*words[1:], ""]):
        name, equals, value = word.partition("=")
        if name in ("--dev-id", "--id"):
            dev_id = value if equals else after
        elif name == "--dev-id-type":
            typed = True
        elif word.startswith("-i"):
            dev_id = word[2:] or after
    return Choice(bool(dev_id), any(map(_OTHER_WAY.search, words)), typed)


def is_serial(text: str) -> bool:
    return _SERIAL.fullmatch(text.strip()) is not None


def options(serial: str, typed: bool) -> tuple[str, ...]:
    """For the command line of `west flash`."""
    return ("--dev-id", serial, *(("--dev-id-type", "serialno") if typed else ()))
