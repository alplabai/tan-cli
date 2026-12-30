# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `west flash` with the `jlink` runner and several J-Link probes. tan never guesses: the user or
the build must name one. No hardware and no real `west`: its start is a function in this process."""
from __future__ import annotations

import functools
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_west, jlink_lease
from tan.commands.flash_sessions import Sessions
from tan.core import west_jlink_messages as words
from tan.core import west_probe
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError
from tests.commands.test_flash_atoc_guard import _codes, _flash, _project

A, B = JLinkProbe("3-4.1", "000999000001"), JLinkProbe("3-4.2", "000999000002")
TWIN = JLinkProbe("3-4.3", A.serial)
UNCHECKED = "flash.west-jlink-unchecked"
TWO = "3-4.1 (serial 999000001), 3-4.2 (serial 999000002)"
BUILD_CHOSE = ("--dev-id=999000002",)


def _yaml(folder, runner="jlink", args=()):
    (folder / "zephyr").mkdir(parents=True, exist_ok=True)
    rows = "".join(f"    - '{arg}'\n" for arg in args)
    (folder / "zephyr" / "runners.yaml").write_text(
        f"flash-runner: {runner}\nargs:\n  {runner}:\n    - --device=nRF52840_xxAA\n{rows}", encoding="utf-8")


def _images(build, *images):
    """A build with several images: `(runner, args)` of each."""
    rows = ""
    for n, (runner, args) in enumerate(images):
        _yaml(build / f"image{n}", runner, args)
        rows += f"  - name: image{n}\n    build_dir: {(build / f'image{n}').as_posix()}\n"
    (build / "domains.yaml").write_text(f"default: image0\ndomains:\n{rows}", encoding="utf-8")


@pytest.fixture
def go(tmp_path, monkeypatch):
    """`tan flash` with these probes on USB. Gives the exit code, the entry, the issues and what was started."""
    real = flash_cmd._run

    def run(probes, *, args=(), dry_run=False, runner="jlink", images=(), named="", **options):
        build = _project(tmp_path, flash_runner=None, flash_args=f"{{runner: {named}}}" if named else "{}")
        if images:
            _images(build, *images)
        elif runner:
            _yaml(build, runner, args)

        def seen():
            if isinstance(probes, Exception):
                raise probes
            return probes

        monkeypatch.setattr(flash_cmd, "_run", functools.partial(real, enumerate_probes=seen, **options))
        spawned = []
        code, data, issues, text, _sdk = _flash(tmp_path, monkeypatch, spawned=spawned, dry_run=dry_run)
        return SimpleNamespace(code=code, entry=data["entries"][0], issues=issues, spawned=spawned, text=text)
    return run


# ── nobody chose ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("named", ["", "jlink"], ids=["runners.yaml", "flash_args"])
def test_several_probes_and_no_choice_start_nothing(go, dry_run, named):
    out = go([A, B], dry_run=dry_run, named=named)
    assert out.code == 1 and out.spawned == []
    assert _codes(out.issues) == ["flash.probe-ambiguous"], out.issues
    said = (f"Several J-Link probes are connected, and nothing tells `west flash` which one to use: {TWO}. "
            "Choose the one of this board with `tan flash --probe-serial <serial number>`.")
    assert out.entry["message"] == said and out.entry["status"] == "failed"
    assert f"  FAIL: {said}" in out.text
    assert out.issues[0].severity == "error" and said in out.issues[0].message


@pytest.mark.parametrize("probes, options", [([A, TWIN], {}), ([A, TWIN, B], {"probe_serial": "999000001"})])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_shared_serial_number_chooses_nothing(go, probes, options, dry_run):
    out = go(probes, dry_run=dry_run, **options)
    assert out.code == 1 and out.spawned == [] and _codes(out.issues) == ["flash.probe-ambiguous"]
    said = out.entry["message"]
    assert "have the serial number 999000001, and J-Link chooses by this number only: 3-4.1" in said
    assert "connect only the one of this board" in said and "--probe-" not in said


def test_two_of_three_probes_share_a_number_and_the_third_one_is_chosen(go):
    assert "--probe-serial" in go([A, TWIN, B], dry_run=True).entry["message"]


def test_a_probe_that_comes_between_the_two_looks(monkeypatch):
    """The last look is directly before the start."""
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: pytest.fail("west was started"))
    ctx = SimpleNamespace(enumerate_probes=lambda: [A, B], capture=True, sessions=Sessions())
    out = flash_west.run(None, ctx, "app", {"west": {"runner": "jlink"}})
    assert (out.started, out.probe_refusal) == (False, "ambiguous") and TWO in out.stderr


# ── the build chose ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("args", [
    BUILD_CHOSE, ("--dev-id", "999000002"), ("--id=999000002",), ("-i", "999000002"), ("-i999000002",),
    ("--dev-id=192.168.1.7", "--dev-id-type=ip"), ("--tool-opt=-USB 999000002",),
    ("--tool-opt=-SelectEmuBySN 999000002",), ("--pre-script-cmd=exec SelectEmuBySN 999000002",)])
@pytest.mark.parametrize("dry_run", [False, True])
def test_the_choice_of_the_build_counts(go, args, dry_run):
    out = go([A, B], args=args, dry_run=dry_run)
    assert out.code == 0 and _codes(out.issues) == [UNCHECKED]
    assert out.entry["west"]["probeSource"] == "build"
    assert [argv[1:] for argv in out.spawned] == ([] if dry_run else [
        ["flash", "--build-dir", out.spawned[0][3]]])


@pytest.mark.parametrize("args", [
    (), ("--dev-id=",), ("--iface=swd", "--speed=4000"), ("--tool-opt=-usbless",), ("--dev-id-type=auto",)])
def test_other_arguments_are_no_choice(go, args):
    assert _codes(go([A, B], args=args).issues) == ["flash.probe-ambiguous"]


@pytest.mark.parametrize("text", ["", "[", "args: 1", "args: {jlink: x}", "args: {openocd: [--dev-id=1]}", "- 1"])
def test_a_file_without_arguments_is_no_choice(text):
    assert not west_probe.choice(text).made


@pytest.mark.parametrize("second, code", [(("jlink", BUILD_CHOSE), 0), (("openocd", ()), 0), (("jlink", ()), 1)])
def test_every_image_with_this_runner_needs_the_choice(go, second, code):
    out = go([A, B], images=[("jlink", BUILD_CHOSE), second])
    assert out.code == code and len(out.spawned) == 1 - code


# ── `--probe-serial` ────────────────────────────────────────────────────────


@pytest.mark.parametrize("probes", [[A, B], [B], None], ids=["two", "one", "not visible"])
@pytest.mark.parametrize("given", ["999000002", "000999000002"])
def test_the_option_is_the_dev_id_of_west(go, monkeypatch, probes, given):
    names = []
    real = jlink_lease.Lease.take
    monkeypatch.setattr(jlink_lease.Lease, "take", lambda self, n: names.append(n) or real(self, n))
    out = go(probes, probe_serial=given)
    assert out.code == 0, out.entry
    ((*_start, option, value),) = out.spawned
    assert (option, value) == ("--dev-id", "999000002")
    assert out.entry["west"]["probeSource"] == "cli-serial" and _codes(out.issues) == [UNCHECKED]
    assert names == [(names[0][0], B.usb_path if probes else None)]  # tan keeps this probe
    assert names[0][0].lstrip("0") == "999000002"


def test_the_option_wins_over_the_build_and_shows_in_a_dry_run(go):
    out = go([A, B], args=("--dev-id=192.168.1.7", "--dev-id-type=ip"), probe_serial="999000001", dry_run=True)
    assert out.code == 0 and out.spawned == []
    assert "--dev-id 999000001 --dev-id-type serialno" in out.entry["message"]


@pytest.mark.parametrize("probes, given, code, part", [
    ([A, B], "777", "flash.probe-not-found", "There is no J-Link probe with serial 777."),
    ([A], "999000002", "flash.probe-not-found", "Found: 3-4.1 (serial 999000001)."),
    ([], "999000002", "flash.probe-not-found", "Found: none."),
    (None, "ttyACM0", "flash.probe-not-found", "not a J-Link serial number"),
    (None, "3", "flash.probe-not-found", "not a J-Link serial number"),  # a place in J-Link's list
    (ProbeEnumerationError("x"), "999000002", "flash.probe-not-found", "cannot read the USB device tree")])
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_number_that_fits_no_probe_starts_nothing(go, probes, given, code, part, dry_run):
    out = go(probes, probe_serial=given, dry_run=dry_run)
    assert out.code == 1 and out.spawned == [] and _codes(out.issues) == [code]
    assert part in out.entry["message"]


@pytest.mark.parametrize("setup, options", [
    ({"runner": "openocd"}, {"probe_serial": "999000001"}),
    ({"runner": None}, {"probe_serial": "999000001"}),
    ({"images": [("jlink", ()), ("alif_flash", ())]}, {"probe_serial": "999000001"}),
    ({"args": ("--tool-opt=-USB 999000002",)}, {"probe_serial": "999000001"}),
    ({}, {"probe_usb_path": "3-4.1"}), ({}, {"probe_usb_path": "3-4.1", "probe_serial": "999000001"})])
def test_where_the_option_cannot_reach_every_j_link(go, setup, options):
    """`--dev-id` means something else to `alif_flash`, and does not replace a `-USB` of the build."""
    out = go([A, B], **setup, **options)
    assert out.code == 1 and out.spawned == []
    assert _codes(out.issues) == ["flash.probe-selector-unsupported"]


def test_no_advice_that_tan_then_refuses(go):
    said = go([A, B], images=[("jlink", ()), ("alif_flash", ())]).entry["message"]
    assert TWO in said and "--probe-serial" not in said and "connect only the one of this board" in said


# ── unchanged ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("probes", [[A], [], None, ProbeEnumerationError("x")],
                         ids=["one", "none", "not visible", "unreadable"])
def test_without_several_visible_probes_west_starts_as_before(go, probes):
    out = go(probes)
    assert out.code == 0 and _codes(out.issues) == [UNCHECKED]
    ((_west, *rest),) = out.spawned
    assert rest[:2] == ["flash", "--build-dir"] and len(rest) == 3
    assert "probeSource" not in out.entry["west"]


@pytest.mark.parametrize("runner", [None, "openocd"])
def test_an_unknown_or_other_runner_starts_with_several_probes(go, runner):
    out = go([A, B], runner=runner)
    assert out.code == 0 and len(out.spawned) == 1
    assert _codes(out.issues) == ([UNCHECKED] if runner is None else [])


@pytest.mark.parametrize("source, asks", [(None, True), ("build", False), ("cli-serial", False)])
def test_after_a_choice_a_failure_is_not_blamed_on_the_question(monkeypatch, source, asks):
    failed = flash_west.WestOutcome(success=False, stderr="end", captured=True)
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: failed)
    ctx = SimpleNamespace(
        enumerate_probes=lambda: None, capture=True, sessions=Sessions(), probe_serial="999000001")
    west = {"runner": "jlink", **({"probeSource": source} if source else {})}
    plan = SimpleNamespace(argv=["west", "flash", "--build-dir", "b"])
    assert ("cannot ask here" in flash_west.run(plan, ctx, "app", {"west": west}).stderr) is asks


def test_after_a_write_nothing_says_to_run_again():
    assert words.nobody_chose(TWO, True).kept.endswith(f"{TWO}.")
    assert words.same_serial("1", TWO).kept.endswith(f"{TWO}.")
