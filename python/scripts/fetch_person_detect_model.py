#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Download the real int8 model the Vela proof compiles (tan-cli#1682).

The model is TFLite Micro's "person detect" MobileNet: 44 operators, int8
throughout, Apache License 2.0, (c) The TensorFlow Authors. It is fetched, not
vendored, from the tflite-micro fork Zephyr uses, at a fixed commit. The sha256
is checked before anything is written.

    python scripts/fetch_person_detect_model.py /tmp/person_detect_int8.tflite
    TAN_REAL_INT8_MODEL=/tmp/person_detect_int8.tflite \\
      python -m pytest -v tests/model/test_vela_yolo_internal.py
"""

from __future__ import annotations

import hashlib
import sys
import time
import urllib.request
from pathlib import Path

URL = (
    "https://raw.githubusercontent.com/zephyrproject-rtos/tflite-micro/"
    "fcc760af130f3a595b5802cdebcc77461e54f382/"
    "tensorflow/lite/micro/models/person_detect.tflite"
)
SHA256 = "808cfdfc0cf3a6fa6f6fa26bfa379ea97c16d5db7334637766e39c3408502e9d"
ATTEMPTS = 4


def download(url: str) -> bytes:
    """The body of `url`, retried: this runs in CI, where one failed request
    must not fail the job."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read()
        except OSError as exc:  # URLError and timeouts are OSErrors
            if attempt == ATTEMPTS:
                raise
            print(f"attempt {attempt} failed ({exc}), retrying", file=sys.stderr)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def fetch(dest: Path) -> None:
    data = download(URL)
    digest = hashlib.sha256(data).hexdigest()
    if digest != SHA256:
        raise SystemExit(f"refusing {URL}: sha256 is {digest}, expected {SHA256}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    print(f"{dest}: {len(data)} bytes, sha256 ok")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: fetch_person_detect_model.py DEST")
    fetch(Path(sys.argv[1]))
