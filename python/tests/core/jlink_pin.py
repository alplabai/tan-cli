# SPDX-License-Identifier: Apache-2.0
"""What J-Link prints when the script gives it the access port, in the words of the recorded
session `V10.16/connect.txt`."""
from __future__ import annotations

import re

_PIN = re.compile(r"^exec CORESIGHT_AddAP = .*Addr=(0x[0-9A-F]{8})$", re.M)
ACCEPTED = "AP map detection skipped. User specified AP map and usage.\n"


def honour_pin(script: str, text: str) -> str:
    """`text`, the banner of a scan, as the answer to `script`. A core at another port than the
    one of the script stays a scan: that is a J-Link that did not use the port."""
    pin = _PIN.search(script)
    if pin is None:
        return text
    found = re.compile(
        rf"^AP\[(\d)\] \(APAddr {pin.group(1)}\): .*\nAP\[\1\]: Core found\n", re.M)
    return found.sub(f"J-Link>{pin.group(0)}\n{ACCEPTED}AP[0]: Core found\n", text)
