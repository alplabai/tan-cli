# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `west flash` with the `jlink` runner and several J-Link probes: only `--probe-serial` chooses
one. No hardware and no real `west`: its start is a function in this process."""
from __future__ import annotations

import argparse
import functools
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tan.commands import flash_cmd, flash_raw, flash_west, jlink_lease
from tan.commands.flash_sessions import Sessions
from tan.core import west_jlink_messages as words
from tan.core import west_probe
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError
from tests.commands.test_flash_atoc_guard import _codes, _flash, _project

A, B = JLinkProbe("1-2", "000999000001"), JLinkProbe("1-3", "000999000002")
TWIN = JLinkProbe("1-4", A.serial)
UNCHECKED, UNSUPPORTED = "flash.west-jlink-unchecked", "flash.probe-selector-unsupported"
TWO = "1-2 (serial 999000001), 1-3 (serial 999000002)"
SERIAL, PATH = {"probe_serial": "999000001"}, {"probe_usb_path": "1-2"}
JLINK, OTHER = ("jlink", ()), ("alif_flash", ())


def _yaml(folder, runner="jlink", args=()):
    (folder / "zephyr").mkdir(parents=True, exist_ok=True)
    rows = "".join(f"    - '{arg}'\n" for arg in args)
    (folder / "zephyr" / "runners.yaml").write_text(
        f"flash-runner: {runner}\nargs:\n  {runner}:\n    - --device=nRF52840_xxAA\n{rows}", encoding="utf-8")


def _images(build, images, order):
    """A build with several images: `(runner, args)` of each. `order`: the numbers of those that `west` flashes."""
    rows = ""
    for n, (runner, args) in enumerate(images):
        _yaml(build / f"image{n}", runner, args)
        rows += f"  - name: image{n}\n    build_dir: {(build / f'image{n}').as_posix()}\n"
    rows += "" if order is None else "flash_order:\n" + "".join(f"  - image{n}\n" for n in order)
    (build / "domains.yaml").write_text(f"default: image0\ndomains:\n{rows}", encoding="utf-8")


@pytest.fixture
def go(tmp_path, monkeypatch):
    """`tan flash` with these probes on USB. `second`: the method of one more entry, which comes first."""
    real, text = flash_cmd._run, Path.write_text

    def run(probes, *, args=(), dry_run=False, runner="jlink", images=(), order=None, named="", second="", **options):
        def write_text(self, said, *a, **k):
            if second and self.name == "system-manifest.yaml":
                said = said.replace("slices:\n", "slices:\n- {core_id: a_first, os: zephyr, output_artefact: a.bin, "
                                    f"status: ok,\n   flash_method: {second}, flash_args: {{}}}}\n")
            return text(self, said, *a, **k)

        def seen():
            if isinstance(probes, Exception):
                raise probes
            return probes

        monkeypatch.setattr(Path, "write_text", write_text)
        build = _project(tmp_path, flash_runner=None, flash_args=f"{{runner: {named}}}" if named else "{}")
        if images:
            _images(build, images, order)
        elif runner:
            _yaml(build, runner, args)
        monkeypatch.setattr(flash_cmd, "_run", functools.partial(real, enumerate_probes=seen, **options))
        spawned = []
        code, data, issues, lines, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned, dry_run=dry_run)
        return SimpleNamespace(code=code, entry=data["entries"][-1], issues=issues, spawned=spawned, text=lines)
    return run


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("setup", [
    {}, {"named": "jlink"}, {"args": ("--dev-id=999000002",)}, {"args": ("--tool-opt=-USB 999000002",)}],
    ids=["runners.yaml", "flash_args", "the build names one", "the build names one for J-Link"])
def test_several_probes_start_nothing(go, dry_run, setup):
    out = go([A, B], dry_run=dry_run, **setup)
    assert out.code == 1 and out.spawned == []
    assert _codes(out.issues) == ["flash.probe-ambiguous"], out.issues
    said = f"Several J-Link probes are connected, and tan does not know which one `west flash` would use: {TWO}. "
    said += words.ONLY_ONE if "--tool-opt" in str(setup) else (  # with it, `--probe-serial` would be refused
        "Choose the one of this board with `tan flash --probe-serial <serial number>`.")
    assert out.entry["message"] == said and f"  FAIL: {said}" in out.text


@pytest.mark.parametrize("setup, by_option", [
    ({}, True), ({"images": [JLINK, OTHER]}, False), ({"images": [JLINK, OTHER], "order": [0]}, True),
    ({"second": "baremetal_cmake_flash"}, False), ({"second": "alif_mram_jlink"}, True)])
def test_the_advice_names_the_option_only_when_the_whole_run_takes_it(go, setup, by_option):
    said = go([A, B], dry_run=True, **setup).entry["message"]
    assert TWO in said and ("--probe-serial" in said) is by_option and (words.ONLY_ONE in said) is not by_option


@pytest.mark.parametrize("probes, options", [([A, TWIN], {}), ([A, TWIN, B], SERIAL)])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_shared_serial_number_chooses_nothing(go, probes, options, dry_run):
    out = go(probes, dry_run=dry_run, **options)
    assert out.code == 1 and out.spawned == [] and _codes(out.issues) == ["flash.probe-ambiguous"]
    assert "have the serial number 999000001, and J-Link chooses by this number only: 1-2" in out.entry["message"]
    assert out.entry["message"].endswith(words.ONLY_ONE)


def test_a_probe_that_comes_between_the_two_looks(monkeypatch):
    """The last look is directly before the start."""
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: pytest.fail("west was started"))
    ctx = SimpleNamespace(enumerate_probes=lambda: [A, B], capture=True, sessions=Sessions())
    out = flash_west.run(None, ctx, "app", {"west": {"runner": "jlink"}})
    assert (out.started, out.probe_refusal) == (False, "ambiguous") and TWO in out.stderr


@pytest.mark.parametrize("order, code", [([0], 0), ([1], 1), ([0, 1], 1), (None, 1)])
def test_an_image_that_is_only_built_does_not_count(go, order, code):
    out = go([A, B], images=[("openocd", ()), JLINK], order=order)
    assert out.code == code and len(out.spawned) == 1 - code
    assert _codes(out.issues) == ["flash.probe-ambiguous"] * code  # and none about an unknown runner


@pytest.mark.parametrize("text", ["flash_order: [a]", "flash_order: [a]\ndomains:"])
def test_a_damaged_list_of_images_is_no_crash(go, monkeypatch, text):
    assert west_probe.flashed(text, []) == []
    monkeypatch.setitem(globals(), "_images", lambda build, *_a: (build / "domains.yaml").write_text(text, "utf-8"))
    out = go([A, B], images=[JLINK])
    assert out.code == 0 and _codes(out.issues) == [UNCHECKED]  # as for every runner that tan cannot read


@pytest.mark.parametrize("probes, runner", [
    ([A], "jlink"), ([], "jlink"), (None, "jlink"), (ProbeEnumerationError("x"), "jlink"), ([A, B], None),
    ([A, B], "openocd")])
def test_everything_else_starts_west_as_before(go, probes, runner):
    out = go(probes, runner=runner)
    assert out.code == 0 and _codes(out.issues) == ([] if runner == "openocd" else [UNCHECKED])
    ((_west, *rest),) = out.spawned
    assert rest[:2] == ["flash", "--build-dir"] and len(rest) == 3


@pytest.mark.parametrize("probes", [[A, B], [B], None], ids=["two", "one", "not visible"])
@pytest.mark.parametrize("given", ["999000002", "000999000002"])
def test_the_option_is_the_dev_id_of_west(go, monkeypatch, probes, given):
    names, real = [], jlink_lease.Lease.take
    monkeypatch.setattr(jlink_lease.Lease, "take", lambda self, n: names.append(n) or real(self, n))
    out = go(probes, probe_serial=given)
    assert out.code == 0 and _codes(out.issues) == [UNCHECKED], out.entry
    assert out.spawned[0][-2:] == ["--dev-id", "999000002"]
    ((serial, path),) = names  # tan keeps this probe
    assert serial.lstrip("0") == "999000002" and path == (B.usb_path if probes else None)


@pytest.mark.parametrize("args", [("--dev-id=999000002",), ("--dev-id", "999000002"), ("--id=3",), ("-i", "3")])
def test_the_option_comes_after_the_dev_id_of_the_build(go, args):
    """As `run_common.py` puts them together: first those of `runners.yaml`, then the command line."""
    (argv,) = go([A, B], args=args, named="jlink, erase: true, hex_file: a.hex", **SERIAL).spawned
    assert argv[-2:] == ["--dev-id", "999000001"] and "--erase" in argv
    build = yaml.safe_load((Path(argv[3]) / "zephyr" / "runners.yaml").read_text(encoding="utf-8"))["args"]["jlink"]
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("-i", "--dev-id", "--id", dest="dev_id")
    assert parser.parse_known_args([*build, *argv[4:]])[0].dev_id == "999000001"


@pytest.mark.parametrize("probes, given, part", [
    ([A, B], "777", "There is no J-Link probe with serial 777."),
    ([A], "999000002", "Found: 1-2 (serial 999000001)."), ([], "999000002", "Found: none."),
    (None, "ttyACM0", "not a J-Link serial number"), (None, "3", "not a J-Link serial number"),
    (ProbeEnumerationError("x"), "999000002", "cannot read the USB device tree")])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_number_that_fits_no_probe_starts_nothing(go, probes, given, part, dry_run):
    out = go(probes, probe_serial=given, dry_run=dry_run)
    assert out.code == 1 and out.spawned == [] and _codes(out.issues) == ["flash.probe-not-found"]
    assert part in out.entry["message"]


@pytest.mark.parametrize("setup, options, step", [
    ({"runner": "openocd"}, SERIAL, words.OTHER_METHOD), ({"runner": None}, SERIAL, words.OTHER_METHOD),
    ({"images": [JLINK, OTHER]}, SERIAL, words.OTHER_METHOD),
    ({"args": ("--tool-opt=-USB 1",)}, SERIAL, words.build_names_a_probe("--tool-opt")),
    ({"images": [JLINK, ("jlink", ("--tool-opt=x",))]}, SERIAL, words.build_names_a_probe("--tool-opt")),
    ({}, PATH, words.USE_SERIAL), ({}, {**PATH, **SERIAL}, words.USE_SERIAL),
    ({"second": "baremetal_cmake_flash"}, PATH, words.ONLY_ONE)])
def test_where_the_option_cannot_reach_every_j_link(go, setup, options, step):
    out = go([A, B], **setup, **options)
    assert out.code == 1 and out.spawned == [] and set(_codes(out.issues)) == {UNSUPPORTED}
    assert out.entry["message"].endswith(f" {step}")


def test_an_image_that_is_only_built_does_not_stop_the_option(go):
    images = [JLINK, ("alif_flash", ()), ("jlink", ("--flash-script=x",))]
    out = go([A, B], images=images, order=[0], **SERIAL)
    assert out.code == 0 and out.spawned[0][-2:] == ["--dev-id", "999000001"]


@pytest.mark.parametrize("options", [SERIAL, PATH])
def test_a_chip_that_tan_writes_itself_stops_the_whole_run(go, monkeypatch, options):
    monkeypatch.setattr(flash_raw, "_flash_device", lambda _ctx: "DEVICE")
    out = go([A], second="alif_mram_jlink", **options)
    assert out.code == 1 and out.spawned == [] and _codes(out.issues) == [UNSUPPORTED]
    assert out.entry["id"] == "m55_he" and out.entry["message"].endswith(words.REFUSED)


@pytest.mark.parametrize("name", ["-O", "--tool-opt", "--pre-script-cmd", "--flash-script", "--dev-id-type"])
@pytest.mark.parametrize("form", ["'{}', x", "'{}=x'"])
def test_an_argument_that_can_name_another_probe(name, form):
    assert west_probe.names_a_probe(f"args: {{jlink: [--speed=4000, {form.format(name)}]}}") == name
    assert west_probe.names_a_probe("args: {jlink: ['-O-USB 1']}") == "-O"


@pytest.mark.parametrize("text", [
    "", "[", "args: 1", "args: {jlink: x}", "args: {openocd: [--tool-opt=1]}", "- 1",
    "args: {jlink: [--dev-id=1, --id, 1, -i, 1, --iface=swd, --gdb-init=x]}"])
def test_other_arguments_name_no_other_probe(text):
    assert west_probe.names_a_probe(text) is None


@pytest.mark.parametrize("by_option", [True, False])
def test_the_hint_after_a_failure_names_the_option_where_it_works(monkeypatch, by_option):
    """On Windows and macOS."""
    failed = flash_west.WestOutcome(success=False, stderr="end", captured=True)
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: failed)
    monkeypatch.setattr(flash_west, "_serial_works", lambda _ctx: by_option)
    ctx = SimpleNamespace(enumerate_probes=lambda: None, capture=True, sessions=Sessions(), probe_serial=None)
    plan = SimpleNamespace(argv=["west", "flash", "--build-dir", "b"])
    said = flash_west.run(plan, ctx, "app", {"west": {"runner": "jlink"}}).stderr
    assert "cannot ask here" in said and ("tan flash --probe-serial <serial number>" in said) is by_option
    ctx.probe_serial = "999000001"  # then J-Link has no question
    assert flash_west.run(plan, ctx, "app", {"west": {"runner": "jlink"}}).stderr == "end"


def test_after_a_write_nothing_says_to_run_again():
    assert words.nobody_chose(TWO, True).kept.endswith(f"{TWO}.")
    assert words.same_serial("1", TWO).kept.endswith(f"{TWO}.")
