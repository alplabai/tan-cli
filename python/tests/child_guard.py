# SPDX-License-Identifier: Apache-2.0
"""Keeps the J-Link software and the probes of the host away from the child processes of the tests
(tan-cli#1712). `conftest.py` does the same inside the test process, and takes J-Link off `PATH` for
both. Without this, a `tan reset` or `tan doctor` that a test starts finds `/opt/SEGGER` (or the
folder of macOS or Windows) and starts the real J-Link.

Not covered: a child that Python starts with `-E`, `-I` or `-S`; a frozen tan; and a child that gets its
own `env` without `PYTHONPATH` and whose program is not `sys.executable`."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

FOLDER = str(Path(__file__).with_name("no_host_jlink"))


@pytest.fixture(scope="session", autouse=True)
def children_do_not_find_the_host_jlink():
    """In `Popen`, because many tests build the environment of the child themselves."""
    real = subprocess.Popen.__init__

    def start(self, *args, **kw):
        env = dict(os.environ if kw.get("env") is None else kw["env"])
        old, command = env.get("PYTHONPATH"), args[0] if args else kw.get("args")
        # tan starts some programs without `PYTHONPATH` on purpose (`labgrid-client`).
        cleaned = old is None and kw.get("env") is not None and not (
            isinstance(command, (list, tuple)) and str(command[0]) == sys.executable)
        if len(args) <= 10 and not cleaned:  # `env` is the 11th
            env["PYTHONPATH"] = f"{FOLDER}{os.pathsep}{old}" if old else FOLDER
            kw["env"] = env
        real(self, *args, **kw)

    subprocess.Popen.__init__ = start
    try:
        yield
    finally:
        subprocess.Popen.__init__ = real
