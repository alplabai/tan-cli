# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a `jlink_speed` that is no speed is refused before the first J-Link starts. `-1` ended
in a traceback, because the list of the commands that a read session may send does not know it."""
from __future__ import annotations

import os

import pytest

from tan.core.flash_plan import FlashPlanError, jlink_speed
from tests.commands import test_flash_ram as ram_tests
from tests.commands import test_flash_raw as raw
from tests.commands import test_probe_command as probe
from tests.commands.test_flash_command import envelope, run_flash
from tests.commands.test_probe_command import env  # noqa: F401 -- a fixture
from tests.core.atoc_bytes import startable

SAYS = "flash_args.jlink_speed must be a speed in kHz above 0 (got {})"
BAD = pytest.mark.parametrize("bad", [-1, 0])
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")
MANIFEST = """schema_version: 1
hw_info: {{sku: S}}
slices:
- {{core_id: m55_he, os: zephyr, output_artefact: zephyr.bin, status: ok,
   flash_method: zephyr_west_flash,
   flash_args: {{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000",
                jlink_speed: {}}}}}
helper_mcus: []
boot_order: []
"""


def test_the_speeds_that_work():
    assert jlink_speed({}) == jlink_speed(None) == jlink_speed({"jlink_speed": None}) == 4000
    assert jlink_speed({"jlink_speed": 1}) == 1 and jlink_speed({"jlink_speed": 15000}) == 15000


@pytest.mark.parametrize("bad", ["auto", "adaptive", "4000", True, False, 4000.0])
def test_only_a_number_is_a_speed(bad):
    """J-Link knows `auto` and `adaptive`, but tan has always refused them."""
    with pytest.raises(FlashPlanError, match="flash_args.jlink_speed must be a bare number"):
        jlink_speed({"jlink_speed": bad})


@BAD
def test_flash_refuses_it_already_in_a_dry_run(tmp_path, bad):
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "zephyr.bin").write_bytes(startable(0x80010000, bytes(68)))
    code, out, _ = run_flash(
        tmp_path, "--format", "json", "--dry-run", manifest=MANIFEST.format(bad), env={})
    (entry,) = envelope(out)["data"]["entries"]
    assert code == 1 and entry["status"] == "failed" and SAYS.format(bad) in entry["message"], entry


@posix
@BAD
def test_a_ram_load_refuses_it(tmp_path, monkeypatch, bad):
    args = f"{{jlink_flash_device: PART, jlink_speed: {bad}}}"
    ram_tests._setup(tmp_path, monkeypatch, manifest=ram_tests._manifest(args))
    jlink = ram_tests.FakeJlink(monkeypatch)
    rc, data, _issues, _lines, _sdk = ram_tests._run(tmp_path)
    assert rc == 1 and SAYS.format(bad) in data["entries"][0]["message"], data
    assert jlink.scripts == []


@posix
@BAD
def test_a_raw_write_refuses_it(tmp_path, monkeypatch, bad):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "device: PART}", f"device: PART, jlink_speed: {bad}}}"), encoding="utf-8")
    jlink = raw.FakeJlink(monkeypatch)
    rc, data, _issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    assert rc == 1 and SAYS.format(bad) in data["entries"][0]["message"]
    assert jlink.kinds() == [] and jlink.halt_checks == []


@posix
@BAD
def test_probe_refuses_it(env, monkeypatch, bad):  # noqa: F811
    jlink = probe.FakeJlink(monkeypatch)
    slices = [("m55_he", f"{{jlink_speed: {bad}}}")]
    out = probe._run(env, "identify", build_root=probe._manifest(env, slices=slices))
    assert SAYS.format(bad) in str(out) and jlink.probe_scripts() == []
