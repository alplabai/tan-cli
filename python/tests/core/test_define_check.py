# SPDX-License-Identifier: Apache-2.0
"""`tan.core.define_check`: requested `-D CONFIG_*` vs the final `.config` (tan-cli#1649)."""
import time

import pytest

from tan.core.define_check import (
    DroppedDefine,
    KconfigDropWatcher,
    dropped_define_message,
    dropped_defines,
    parse_domains,
    parse_dotconfig,
    parse_kconfig_drop,
    requested_symbols,
    same_value,
    unsatisfied_dependencies,
)

#: Copied from a real Zephyr v4.5.0 configure (`-DCONFIG_LTO=y`, native_sim/native/64).
KCONFIG_OUTPUT = """\
Merged configuration 'extra_kconfig_options.conf'

warning: LTO (defined at Kconfig.zephyr:503) was assigned the value 'y' but got the value 'n'. Check
these unsatisfied dependencies: (!NATIVE_LIBRARY) (=n). See
http://docs.zephyrproject.org/latest/kconfig.html#CONFIG_LTO and/or look up LTO in the
menuconfig/guiconfig interface. The Application Development Primer, Setting Configuration Values,
and Kconfig - Tips and Best Practices sections of the manual might be helpful too.

Parsing Kconfig
"""


def _warnings(text):
    watcher = KconfigDropWatcher()
    for line in text.splitlines():
        watcher.feed(line)
    return watcher.warnings()


def test_parse_dotconfig_spellings():
    text = '# Kconfig\nCONFIG_A=y\r\n# CONFIG_B is not set\nCONFIG_S="a \\"b\\" = c"\nCONFIG_H=0x10\n'
    assert parse_dotconfig(text) == {
        "CONFIG_A": "y", "CONFIG_B": "n", "CONFIG_S": '"a \\"b\\" = c"', "CONFIG_H": "0x10",
    }


@pytest.mark.parametrize(
    "requested,got,same",
    [
        ("y", "y", True),
        ("y", "n", False),
        ("y", None, False),
        ("n", "n", True),
        ("n", None, True),  # an invisible bool has no line at all
        ("n", "y", False),
        ('""', None, True),
        ('"abc"', '"abc"', True),
        ("'\"abc\"'", '"abc"', True),
        ('"a\\"b"', '"a\\"b"', True),
        ('"abc"', '"abd"', False),
        ('"16"', '"0x10"', False),  # strings compare as text
        ("0x10", "0x10", True),
        ("0X1f", "0x1F", True),
        ("10", "0x10", True),  # Kconfig reads a hex symbol's `10` as 0x10
        ("0x10", "10", True),
        ("16", "0x10", False),
        ("0x0100", "0x100", True),
        ("01024", "1024", True),
        ("2048", "1024", False),
        ("2048", None, False),
        ("abc", "1024", False),
    ],
)
def test_same_value(requested, got, same):
    assert same_value(requested, got) is same


def test_requested_last_one_wins_and_non_kconfig_ignored():
    got = requested_symbols(
        ["-DCONFIG_A=y", "-DSHIELD=x", "-DCONFIG_A:STRING=n", "-DCONFIG_B", "-DSB_CONFIG_X=y",
         "-Dmcuboot_CONFIG_A=y"]
    )
    assert got == {"CONFIG_A": ("CONFIG_A", "n")}


def test_requested_per_sysbuild_image():
    defines = ["-DCONFIG_A=y", "-Dmcuboot_CONFIG_A=n", "-Dapp_CONFIG_B=y", "-DSB_CONFIG_C=y"]
    assert requested_symbols(defines, "app") == {
        "CONFIG_A": ("CONFIG_A", "y"), "CONFIG_B": ("app_CONFIG_B", "y"),
    }
    assert requested_symbols(defines, "mcuboot", main_app=False) == {
        "CONFIG_A": ("mcuboot_CONFIG_A", "n"),
    }


def test_image_prefixed_define_wins_over_the_plain_one():
    defines = ["-Dapp_CONFIG_A=n", "-DCONFIG_A=y"]
    assert requested_symbols(defines, "app") == {"CONFIG_A": ("app_CONFIG_A", "n")}
    # CMake sorts by byte: `APP_CONFIG_A` comes before `CONFIG_A`.
    defines = ["-DCONFIG_A=y", "-DAPP_CONFIG_A=n"]
    assert requested_symbols(defines, "APP") == {"CONFIG_A": ("CONFIG_A", "y")}


def test_dropped_defines():
    requested = requested_symbols(["-DCONFIG_A=y", "-DCONFIG_B=y", "-DCONFIG_C=5", "-DCONFIG_D=y"])
    config = parse_dotconfig("CONFIG_A=y\n# CONFIG_B is not set\nCONFIG_C=4\n")
    assert dropped_defines(requested, config) == [
        DroppedDefine("CONFIG_B", "CONFIG_B", "y", "n"),
        DroppedDefine("CONFIG_C", "CONFIG_C", "5", "4"),
        DroppedDefine("CONFIG_D", "CONFIG_D", "y", None),
    ]


def test_parse_domains():
    text = (
        "default: app\nbuild_dir: /b\ndomains:\n  - name: mcuboot\n    build_dir: /b/mcuboot\n"
        "  - name: app\n    build_dir: /b/app\nflash_order:\n  - mcuboot\n"
    )
    assert parse_domains(text) == ("app", {"mcuboot": "/b/mcuboot", "app": "/b/app"})


@pytest.mark.parametrize(
    "text",
    ["", "[", "- a", "default: app\ndomains:\n  - {name: [2001-99-99], build_dir: /b}\n", "default: app\ndomains: []\n", "default: app\ndomains:\n  - name: app\n",
     "default: [a]\ndomains:\n  - {name: a, build_dir: /b}\n",
     "default: a\ndomains:\n  - {name: [a], build_dir: /b}\n",
     "default: a\ndomains:\n  - {name: a, build_dir: [3]}\n"],
)
def test_parse_domains_refuses_another_shape(text):
    assert parse_domains(text) is None


def test_kconfig_text_is_unwrapped_from_real_output():
    drop = DroppedDefine("CONFIG_LTO", "CONFIG_LTO", "y", None)
    deps = unsatisfied_dependencies(drop, _warnings(KCONFIG_OUTPUT))
    assert deps == "(!NATIVE_LIBRARY) (=n)"
    message = dropped_define_message("m55_he", None, drop, deps)
    for part in ("`m55_he`", "`-D CONFIG_LTO=y`", "no `CONFIG_LTO`", "(!NATIVE_LIBRARY) (=n)"):
        assert part in message


def test_kconfig_text_of_the_issue_report():
    text = (
        "warning: LTO (defined at a:1, b:2) was assigned the value 'y' but got the value 'n'. "
        "Check these unsatisfied dependencies: (!(GEN_ISR_TABLES || GEN_IRQ_VECTOR_TABLE) || "
        "ISR_TABLES_LOCAL_DECLARATION) (=n). See http://x"
    )
    (warning,) = _warnings(text)  # no blank line after it: flushed at the end of the output
    drop = parse_kconfig_drop(warning)
    assert drop.deps == (
        "(!(GEN_ISR_TABLES || GEN_IRQ_VECTOR_TABLE) || ISR_TABLES_LOCAL_DECLARATION) (=n)"
    )


def test_kconfig_text_missing_other_value_or_ambiguous():
    drop = DroppedDefine("CONFIG_LTO", "CONFIG_LTO", "y", "n")
    assert unsatisfied_dependencies(drop, ()) is None
    other = KCONFIG_OUTPUT.replace("value 'y'", "value 'm'")
    assert unsatisfied_dependencies(drop, _warnings(other)) is None
    no_deps = KCONFIG_OUTPUT.replace("Check\nthese unsatisfied dependencies: (!NATIVE_LIBRARY) (=n). ", "")
    assert len(_warnings(no_deps)) == 1 and unsatisfied_dependencies(drop, _warnings(no_deps)) is None
    # Two different reasons for one symbol: neither can be picked.
    two = KCONFIG_OUTPUT + KCONFIG_OUTPUT.replace("NATIVE_LIBRARY", "OTHER")
    assert unsatisfied_dependencies(drop, _warnings(two)) is None
    assert unsatisfied_dependencies(drop, _warnings(KCONFIG_OUTPUT * 2)) == "(!NATIVE_LIBRARY) (=n)"


def test_unrelated_warnings_are_ignored():
    assert _warnings("warning: unused variable 'x'\n  int x;\nwarning: y\n\nLTO\n") == ()


def test_message_names_the_image_and_the_value_it_got():
    drop = DroppedDefine("mcuboot_CONFIG_A", "CONFIG_A", "5", "4")
    message = dropped_define_message("m55_he", "mcuboot", drop, None)
    assert "image `mcuboot`" in message and "`-D mcuboot_CONFIG_A=5`" in message
    assert "`CONFIG_A=4`" in message and "Kconfig" not in message


@pytest.mark.parametrize("name", ["01", "1e3", "on", "2001-99-99"])
def test_an_image_name_stays_text(name):
    """YAML would read `01` as 1, `on` as true, and raise ValueError on the date."""
    text = f"default: {name}\ndomains:\n  - name: {name}\n    build_dir: /b\n"
    assert parse_domains(text) == (name, {name: "/b"})


def test_a_warning_repeating_the_phrases_parses_quickly():
    phrase = "LTO (defined at a:1) was assigned the value 'y' but got the value 'n'. "
    text = "warning: " + phrase * 20_000
    start = time.perf_counter()
    (warning,) = _warnings(text)
    drop = parse_kconfig_drop(warning)
    unfinished = parse_kconfig_drop("warning: LTO (" + ") was assigned the value 'y " * 20_000)
    assert time.perf_counter() - start < 2.0
    assert (drop.symbol, drop.asked, drop.deps) == ("CONFIG_LTO", "y", None)
    assert unfinished is None


@pytest.mark.parametrize("char", ["\u2028", "\u0085", "\x0c", "\x1e"])
def test_only_a_newline_ends_a_config_line(char):
    value = f'"a{char}b"'
    config = parse_dotconfig(f"CONFIG_S={value}\r\nCONFIG_A=y\n")
    assert config == {"CONFIG_S": value, "CONFIG_A": "y"}
    assert dropped_defines(requested_symbols([f"-DCONFIG_S={value}"]), config) == []
