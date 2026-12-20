# SPDX-License-Identifier: Apache-2.0
"""A relocated tokened llvm sysbuild plan keeps its app image on Clang
(alp-sdk#3216, tan-cli#1634).

The planner emits `-D<image>_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm` with the
image named after the directory it emitted in. Run from a differently-named
root, a stale prefix would make sysbuild configure the app with GCC, and
alp-sdk's `ALP_REQUESTED_COMPILER` guard would fail the build.
"""

from __future__ import annotations

from tan.core.build_plan import SliceCommand
from tan.core.sysbuild_image import rescope_command

_BUILD_DIR = "/b/bar/build/m55_hp-zephyr"


def _command(*tail: str, root: str = "/b/bar") -> SliceCommand:
    return SliceCommand(
        tool="west",
        cwd=_BUILD_DIR,
        args=["build", "-b", "alp_e1m_aen801_m55_hp/ae822fa0e5597ls0/rtss_hp", root,
              "--sysbuild", "--", *tail],
    )


def test_relocated_llvm_variant_follows_the_app_image() -> None:
    cmd = _command(
        f"-Dfoo_EXTRA_CONF_FILE={_BUILD_DIR}/alp.conf",
        "-Dfoo_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
        "-DALP_REQUESTED_COMPILER=llvm",
    )
    assert rescope_command(cmd, _BUILD_DIR).args[-3:] == [
        f"-Dbar_EXTRA_CONF_FILE={_BUILD_DIR}/alp.conf",
        "-Dbar_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
        "-DALP_REQUESTED_COMPILER=llvm",
    ]


def test_matching_llvm_variant_is_untouched() -> None:
    cmd = _command("-Dbar_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm", "-DALP_REQUESTED_COMPILER=llvm")
    assert rescope_command(cmd, _BUILD_DIR) is cmd


def test_other_variant_values_and_the_global_arg_are_untouched() -> None:
    cmd = _command(
        "-Dmcuboot_ZEPHYR_TOOLCHAIN_VARIANT=zephyr",
        "-DZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
        "-DALP_REQUESTED_COMPILER=llvm",
    )
    assert rescope_command(cmd, _BUILD_DIR) is cmd


def test_two_image_scoped_llvm_variants_are_left_alone() -> None:
    """Not a planner emit: which one names the app image is ambiguous, so
    neither is renamed."""
    cmd = _command(
        "-Dfoo_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
        "-Dmcuboot_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
    )
    assert rescope_command(cmd, _BUILD_DIR) is cmd


def test_non_sysbuild_llvm_command_is_untouched() -> None:
    cmd = SliceCommand(
        tool="west",
        cwd=_BUILD_DIR,
        args=["build", "-b", "x", "/b/bar", "--", "-Dfoo_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm"],
    )
    assert rescope_command(cmd, _BUILD_DIR) is cmd
