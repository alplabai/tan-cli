# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: which open record a flash of one or of two programs closes, and that the board test for the
boot list does not stop itself. On the stand-in board of `test_board_boot_list_test.py`."""
from __future__ import annotations

import json
import os
import sys

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.core import flash_backup as backup
from tan.core import open_flash_question as words
from tan.core.open_flash_record import find
from tan.core.sector_pad import Region
from tests.commands.conftest import (  # noqa: F401 -- fixtures
    _no_visible_jlinks, _own_flash_backup_store, _write_session_of_a_test_double)
from tests.commands.fake_board import SECTOR
from tests.scripts.test_board_boot_list_test import (  # noqa: F401 -- fixtures
    END, HE_AT, HP_AT, _compare, _real, bench)

pytestmark = pytest.mark.skipif(sys.platform == "darwin", reason="the script does not run on macOS")

SERIAL, USB = "600000042", "1-2"


def _open(bench, at):  # noqa: F811
    """An interrupted flash of one program and its boot list."""
    images = [Region("app", at, SECTOR + 0x100), Region("atoc", END - 0x200, 0x200)]
    made = backup.save_record(
        backup.default_store(os.environ), "m55", [(i, b"\1" * i.size) for i in images],
        {base: bench.board.read(base, SECTOR) for base in backup.edge_sectors(images)},
        probe_serial=SERIAL, usb_path=USB)
    return backup.set_jlink_may_run(made, False)


def _state(record):
    return backup.load_record(record.path).state


def _flash(bench, *more):  # noqa: F811
    done = CliRunner().invoke(app, [
        "flash", bench.projects[0], "--sdk-root", str(bench.tmp / "sdk"), "--probe-serial", SERIAL,
        "--atoc-unqueryable", "--format", "json", *more])
    assert done.exit_code == 0, done.stdout
    return json.loads(done.stdout)["data"]["entries"][0]["jlink"]


def test_one_program_and_the_list_repeated_as_a_flash_of_both_cores(bench):  # noqa: F811
    one = _open(bench, HE_AT)
    two = _open(bench, HP_AT)
    assert find(words.RESET, SERIAL, USB)
    # Only m55_he: the program of m55_hp is still open.
    block = _flash(bench, "--core", "m55_he")
    assert (_state(one), _state(two)) == ("done", "open")
    assert [r["programNotWritten"] for r in block["openBackups"]["records"]] == [[f"0x{HP_AT:08X}"]]
    _flash(bench)
    assert _state(two) == "done" and find(words.RESET, SERIAL, USB) is None


def test_the_boot_list_test_does_not_block_itself(bench, capsys):  # noqa: F811
    for name in ("first", "second"):
        assert bench.run(*_real(bench, "B1", "B2"), name=name)[0] == 4
        assert find(words.TEST, SERIAL, USB) is None
        said = capsys.readouterr().out
        bench.power_cycle()
        assert _compare(bench, said, name=f"{name}-compare")[0] == 3
