# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: the boot-list parser against real packages and memory dumps.

`TAN_ATOC_DUMPS=<folder>` names them; without it this test skips. Real dumps, certificates
and vendor output are never committed. Every `*.bin` below the folder must end at the end
of MRAM (`TAN_ATOC_END`, the end address, is required with it); a file as long as the whole
MRAM is a dump, a shorter one a package. An `app-package-map.txt`
beside a file must agree on names, addresses and size, and one app-gen-toc `*.json` must
agree on names, cores, flags, versions and addresses. `pytest -s` prints the entries.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tan.core.atoc_region import AtocRegion
from tan.core.atoc_table import (
    FLAG_BOOT,
    FLAG_COMPRESSED,
    FLAG_DEFERRED,
    FLAG_ENCRYPTED,
    FLAG_LOAD,
    OK,
    parse_atoc,
    parse_package,
)
from tan.core.setools_scratch import parse_atoc_report

# Read at import time: an autouse fixture may clear the environment before the test runs.
FOLDER = os.environ.get("TAN_ATOC_DUMPS")
END = os.environ.get("TAN_ATOC_END")
#: The Ensemble MRAM and its atoc row, only to place the test files.
MRAM_SIZE, ATOC_SIZE = 5632 * 1024, 32 * 1024
FILES = sorted(Path(FOLDER).rglob("*.bin")) if FOLDER else []
FLAGS = {
    "load": FLAG_LOAD, "boot": FLAG_BOOT, "compress": FLAG_COMPRESSED,
    "encrypt": FLAG_ENCRYPTED, "deferred": FLAG_DEFERRED,
}


@pytest.mark.skipif(not FOLDER, reason="TAN_ATOC_DUMPS names no folder of real dumps")
def test_the_folder_holds_dumps_and_the_end_address_is_given():
    assert FILES and END


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(FOLDER)))
def test_a_real_dump_reads_as_it_was_configured(path):
    data = path.read_bytes()
    end = int(END, 0)
    region = AtocRegion(end - MRAM_SIZE, end - ATOC_SIZE, end)
    table = (
        parse_atoc(data, end - len(data), region)
        if len(data) == MRAM_SIZE
        else parse_package(data, region)
    )
    assert table.state == OK, table.reason
    for e in table.entries:
        print(f"{e.name:8} {e.core} flags={e.flags:#x} v{e.version} image={e.image_address:#x}"
              f"+{e.size:#x} load={e.load_address_raw or 0:#x} hash-ok={e.image_matches}")
        assert e.image_matches is not False

    report = path.with_name("app-package-map.txt")
    if report.is_file():
        # An install's own map file collects every run: the last block is this package.
        blocks = report.read_text("latin-1").split("END of APP Package")
        parsed = parse_atoc_report(blocks[-2] if len(blocks) > 1 else blocks[-1])
        assert [(n, int(a, 16)) for n, a in parsed.entries] == [
            (e.name, e.object_address) for e in table.entries
        ]
        assert parsed.package_size == table.package_size

    configs = list(path.parent.glob("*.json"))
    if len(configs) == 1:
        config = json.loads(configs[0].read_text("utf-8"))
        wanted = {n[:8]: c for n, c in config.items() if not c.get("disabled")}
        assert set(wanted) == {e.name for e in table.entries}
        for e in table.entries:
            c = wanted[e.name]
            assert [int(v) for v in e.version.split(".")] == [int(v) for v in c["version"].split(".")]
            assert (e.key_certificates > 0) == c["signed"]
            if e.name == "DEVICE":
                continue
            # app-gen-toc writes the same core value for A32_2 and A32_3.
            assert e.core == (None if c["cpu_id"] in ("A32_2", "A32_3") else c["cpu_id"])
            assert e.flags & ~0xF == sum(FLAGS[f.lower()] for f in c.get("flags", []))
            if "mramAddress" in c:
                assert e.image_address == int(c["mramAddress"], 16)
