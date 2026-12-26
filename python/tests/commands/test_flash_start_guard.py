# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: `tan flash` refuses a program that the module cannot start, before J-Link and
SETOOLS start. Every other kind of image that this write method accepts still goes on."""
from __future__ import annotations

import subprocess

import pytest

from tan.commands import flash_cmd, flash_start_guard
from tan.core.flash_plan import FlashPlanError
from tan.core.start_table import DEFAULT_BOOT_METHOD, MCUBOOT_MAGIC
from tests.commands.test_flash_mram_guard import mini_elf
from tests.core.atoc_bytes import startable
from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

HE, HP = 0x80010000, 0x802B0000
CODE, FAILED = "flash.image-cannot-start", "flash.entry-failed"
SIGN = "the signing starts"
GOOD = startable(HE, bytes(0x3000))
FOR_MCUBOOT = bytes(0x800) + startable(HE + 0x800, bytes(0x2000))
SIGNED = MCUBOOT_MAGIC.ljust(0x800, b"\0") + FOR_MCUBOOT[0x800:]
BY_MCUBOOT = "this program is built to be started by MCUboot, and tan flash cannot write such a program yet."
BAD_TABLE = "the image does not begin with a valid vector table, so the core cannot start it: "
SELECTED = "board.yaml selects MCUboot (`boot:` block), and tan flash cannot write such a program yet."
BUILT = "the project was built for MCUboot, and tan flash cannot write such a program yet."
OWN = ', atoc: atoc.bin, atoc_address: "0x8057F5B0"'


def _slice(core="m55_he", at=HE, file="app.bin", more="", method="zephyr_west_flash", device="PART"):
    out = f"output_artefact: {file}, " if file else ""
    place = "" if at is None else f', slot0_load_address: "0x{at:x}"'
    args = f"{{jlink_flash_device: {device}{place}{more}}}" if device else "{}"
    return (f"- {{core_id: {core}, os: zephyr, {out}status: ok, flash_method: {method}, "
            f"flash_args: {args}}}\n")


@pytest.fixture
def flash(tmp_path, monkeypatch):
    """Runs `tan flash` with these slices and files. `flash.started`: every program it started."""
    build, sdk = tmp_path / "build", tmp_path / "sdk" / "scripts"
    build.mkdir()
    sdk.mkdir(parents=True)
    (sdk / "alp_project.py").write_text("")
    tools = tmp_path / "tools"
    tools.mkdir()
    # On Windows not `JLink.exe`: tan takes that name only with SEGGER's library beside it.
    for name in ("JLinkExe", "JLinkExe.exe", "app-gen-toc", "app-gen-toc.exe", "west", "west.exe"):
        (tools / name).write_text("\x7fELF")
        (tools / name).chmod(0o755)
    (build / "atoc.bin").write_bytes(b"atoc")
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.setenv("SETOOLS_DIR", str(tools))
    monkeypatch.setattr(flash_cmd, "venv_bin_dir", lambda *_a, **_k: None)

    def popen(*args, **_kw):
        run.started.append(args)
        raise OSError("no program may start in this test")

    def sign(*_a):  # the real code decides whether tan signs
        raise FlashPlanError(SIGN)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda *_a: run.started.append("listing") or [])
    monkeypatch.setattr(flash_cmd, "find_app_gen_toc", sign)

    def run(slices, *, dry_run=True, board=None, silicon="alif:ensemble:e8", files=(), **more):
        for name, data in {"app.bin": GOOD, **dict(files)}.items():
            (build / name).write_bytes(data)
        (build / "system-manifest.yaml").write_text(
            f'schema_version: 1\nhw_info: {{sku: S, silicon: "{silicon}"}}\nslices:\n{slices}'
            "helper_mcus: []\nboot_order: []\n", encoding="utf-8")
        if board is not None:
            (tmp_path / "board.yaml").write_text(board, encoding="utf-8")
        run.started = []
        code, data, issues, lines, _sdk = flash_cmd._run(**{
            **dict(app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"),
                   board_yaml=None, core=None, helper=None, dry_run=dry_run,
                   skip_missing_tools=False, capture=True, cwd=str(tmp_path)), **more})
        return code, data["entries"], [i.code for i in issues if i.severity == "error"], "\n".join(lines)

    run.dir, run.build, run.started = tmp_path, build, []
    return run


def _refused(run, out, code, *texts):
    rc, entries, codes, lines = out
    assert rc == 1 and codes == [code] and run.started == []
    assert entries[0]["status"] == "failed" and "missing-artefact" not in f"{entries}{lines}"
    for text in texts:
        assert text in entries[0]["message"] and text in lines


# ── the image ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("data, says", [
    (FOR_MCUBOOT, BY_MCUBOOT), (SIGNED, BY_MCUBOOT), (bytes(0x3000), BAD_TABLE + "its stack pointer is 0"),
    (startable(HP, bytes(0x3000)), BAD_TABLE + "its reset address 0x802B0009 is outside the image")])
@pytest.mark.parametrize("options", [
    {}, {"dry_run": False}, {"dry_run": False, "confirm_flag": True},
    {"dry_run": False, "confirm_flag": True, "atoc_unqueryable": True, "replace_atoc": True,
     "recover": True, "no_device_config": True, "no_reset": True, "readback": True,
     "skip_missing_tools": True}])
def test_a_program_that_cannot_start_is_refused_with_every_option(flash, monkeypatch, data, says, options):
    if options.get("confirm_flag"):
        monkeypatch.setenv("ALP_FLASH_FORCE", "1")
    more = ", confirm: true, atoc_unqueryable: true" if options else ""
    out = flash(_slice(more=more), files={"app.bin": data}, **options)
    _refused(flash, out, CODE, f"alif_mram_jlink[m55_he]: refusing -- {says}")
    if says == BY_MCUBOOT:
        assert "Remove `CONFIG_BOOTLOADER_MCUBOOT=y` from the project and build it again.\n" in out[3] + "\n"


def test_a_good_program_goes_on_to_the_signing(flash):
    for at, core in ((HE, "m55_he"), (HP, "m55_hp")):
        _rc, entries, _codes, _lines = flash(
            _slice(core, at), files={"app.bin": startable(at, bytes(0x3000))})
        assert entries[0]["message"].endswith(SIGN)


@pytest.mark.parametrize("bad, core", [("he.bin", "m55_he"), ("hp.bin", "m55_hp")])
def test_each_program_of_a_shared_boot_list_is_checked(flash, bad, core):
    slices = _slice("m55_he", HE, "he.bin") + _slice("m55_hp", HP, "hp.bin")
    good = {"he.bin": GOOD, "hp.bin": startable(HP, bytes(0x3000))}
    assert SIGN in flash(slices, files=good)[3]
    _refused(flash, flash(slices, files={**good, bad: SIGNED}), CODE, f"[{core}]: refusing -- {BY_MCUBOOT}")


def test_the_bin_beside_an_elf_is_what_counts(flash):
    elf = mini_elf([(HE + 0x800, HE + 0x800, 64)])
    files = {"zephyr.elf": elf, "zephyr.bin": FOR_MCUBOOT}
    _refused(flash, flash(_slice(file="zephyr.elf"), files=files), CODE, BY_MCUBOOT)


def test_a_program_linked_for_the_itcm_keeps_its_own_refusal(flash):
    files = {"zephyr.elf": mini_elf([(0, 0, 64)]), "zephyr.bin": startable(0, bytes(0x3000))}
    _refused(flash, flash(_slice(file="zephyr.elf"), files=files),
             "flash.mram-image-not-mram-linked", "it is not linked for that MRAM slot")


@pytest.mark.parametrize("slices", [
    _slice(more=OWN),  # the user's boot list can start MCUboot, which starts the signed file
    _slice(at=None, more=OWN),  # one file with everything in it, for example a program for the ITCM
    _slice("a32_cluster")], ids=["own package", "own package only", "a32"])
def test_what_tan_does_not_start_directly_is_left_alone(flash, slices):
    for data in (SIGNED, bytes(0x3000)):
        _rc, _entries, codes, lines = flash(slices, files={"app.bin": data})
        assert CODE not in codes and "refusing" not in lines, lines


@pytest.mark.parametrize("more", [', atoc_map: map.txt', ', atoc_address: "0x8057F5B0"', ", atoc: atoc.bin"])
def test_one_key_of_an_own_boot_list_is_enough(flash, more):
    assert CODE not in flash(_slice(more=more), files={"app.bin": SIGNED})[2]


@pytest.mark.parametrize("more, end", [
    (", atoc: false", SIGN), (", atoc: 5", SIGN), (", atoc: [a.bin]", SIGN), (', atoc: ""', SIGN),
    (", atoc_map: 1", SIGN), (", atoc_map: false", SIGN), (", atoc_address: null", SIGN),
    (", atoc_address: false", "flash_args.atoc_address"), (", atoc_address: -8", "flash_args.atoc_address")])
def test_a_value_that_is_no_boot_list_does_not_switch_the_check_off(flash, more, end):
    _refused(flash, flash(_slice(more=more), files={"app.bin": SIGNED}), CODE, BY_MCUBOOT)
    _refused(flash, flash(_slice(more=more), board=BOOT), CODE, SELECTED)
    (flash.dir / "board.yaml").unlink()
    _rc, _entries, codes, lines = flash(_slice(more=more))
    assert codes == [FAILED] and end in lines and "refusing -- this" not in lines


def test_the_stack_is_judged_with_the_sizes_of_the_sdk(flash, monkeypatch):
    from tan.commands import core_sizes

    high = {"app.bin": GOOD[:2] + b"\x08\x20" + GOOD[4:]}  # 0x20084250: only the HP has so much
    assert SIGN in flash(_slice(), files=high)[3]  # no metadata, so not judged
    monkeypatch.setattr(core_sizes, "from_sdk", lambda *_a: {"m55_he": 256, "m55_hp": 1024})
    _refused(flash, flash(_slice(), files=high), CODE, "after the end of the data memory of this core")
    good = {"app.bin": high["app.bin"][:4] + startable(HP, bytes(0x3000))[4:]}
    assert SIGN in flash(_slice("m55_hp", HP), files=good)[3]


# ── the project ─────────────────────────────────────────────────────────────

BOOT = "boot:\n  method: mcuboot\n"


@pytest.mark.parametrize("options", [
    {}, {"dry_run": False}, {"dry_run": False, "confirm_flag": True, "atoc_unqueryable": True}])
@pytest.mark.parametrize("file, code", [("", FAILED), ("app.bin", CODE), ("gone.bin", CODE), ("TBD", CODE)])
def test_a_project_for_mcuboot_is_refused_before_anything_about_a_file(flash, options, file, code):
    """Also with a file: it can only be of an older build without MCUboot."""
    out = flash(_slice(file=file), board=BOOT, **options)
    _refused(flash, out, code, f"alif_mram_jlink[m55_he]: refusing -- {SELECTED}",
             "Remove the `boot:` block from board.yaml and build the project again.")


def test_the_boot_block_without_a_method_means_mcuboot(flash):
    _refused(flash, flash(_slice(file=""), board="boot: {build_type: Debug}\n"), FAILED, SELECTED)


def test_the_board_yaml_of_the_option_counts(flash):
    (flash.dir / "other.yaml").write_text(BOOT)
    _refused(flash, flash(_slice(), board="som: {}\n", board_yaml="other.yaml"), CODE, SELECTED)
    assert SIGN in flash(_slice(), board=BOOT, board_yaml="none.yaml")[3]


@pytest.mark.parametrize("board", [None, "som: {}\n", "a: [\n"])
def test_the_build_says_it_too_when_there_is_no_file(flash, board):
    conf = flash.build / "alp_sysbuild.conf"
    conf.write_text("# x\nSB_CONFIG_BOOTLOADER_MCUBOOT=y\n")
    _refused(flash, flash(_slice(file=""), board=board), FAILED, BUILT, "Build the project again without a")
    assert SIGN in flash(_slice(), board=board)[3]  # a build without MCUboot leaves the old conf file
    conf.write_text("SB_CONFIG_BOOTLOADER_MCUBOOT=n\n")
    assert BUILT not in flash(_slice(file=""), board=board)[3]


def test_an_own_boot_list_with_a_signed_file_still_works_in_such_a_project(flash):
    codes, lines = flash(_slice(more=OWN), board=BOOT, files={"app.bin": SIGNED})[2:]
    assert codes == [] and "refusing" not in lines
    _refused(flash, flash(_slice(file="", more=OWN), board=BOOT), FAILED, SELECTED)


@pytest.mark.parametrize("silicon, refused", [("alif:ensemble:e4", True), ("renesas:rzv2n:n44", False)])
def test_the_other_way_to_flash_an_alif_part_names_mcuboot_too(flash, silicon, refused):
    lines = flash(_slice(file="", device=None), board=BOOT, silicon=silicon)[3]
    assert (SELECTED in lines) is refused
    assert "missing-artefact" not in lines
    # With a file, `west flash` decides itself.
    assert SELECTED not in flash(_slice(device=None), board=BOOT, silicon=silicon)[3]


@pytest.mark.parametrize("core, method", [
    ("a32_cluster", "yocto_wic_to_sd_or_emmc"), ("m55_he", "baremetal_cmake_flash"),
    ("a32_cluster", "alif_mram_jlink")])
def test_other_entries_of_such_a_project_are_left_alone(flash, core, method):
    assert SELECTED not in flash(_slice(core, method=method), board=BOOT)[3]


def test_a_helper_is_left_alone(flash):
    from tan.core.flash_plan import FlashTarget

    helper = FlashTarget("helper", "m55_x", "alif_mram_jlink", {"slot0_load_address": hex(HE)})
    assert flash_start_guard.project_refusal(helper, "alif_mram_jlink", None) is None


@pytest.mark.skipif(SDK is None, reason="tan.planner needs a bound alp-sdk checkout")
def test_the_default_method_is_that_of_the_planner():
    from tan.planner import secure

    assert secure._FAMILY_BOOT_METHOD_DEFAULTS["alif-ensemble"] == DEFAULT_BOOT_METHOD
    assert flash_start_guard.selects_mcuboot({"boot": {"swap_algorithm": "move"}})
