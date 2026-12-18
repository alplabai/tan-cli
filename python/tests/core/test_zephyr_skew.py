# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1606: the SDK `west.yml` Zephyr pin vs the workspace `zephyr/VERSION`."""
from __future__ import annotations

import pytest

from tan.core import zephyr_skew as zs

WS = "/ws"


def west_yml(revision: str) -> str:
    return (
        "manifest:\n  projects:\n"
        "    - name: hal_alif\n      revision: v2.4.0\n"
        f"    - name: zephyr\n      revision: {revision}  # Latest stable\n"
    )


def version_file(major: int, minor: int, patch: int) -> str:
    return (f"VERSION_MAJOR = {major}\nVERSION_MINOR = {minor}\nPATCHLEVEL = {patch}\n"
            "VERSION_TWEAK = 0\nEXTRAVERSION =\n")


def test_match_is_silent():
    assert zs.zephyr_skew(west_yml("v4.5.0"), version_file(4, 5, 0), WS) is None


def test_a_minor_mismatch_is_an_error_naming_both_versions():
    """The bench report: alp-sdk on Zephyr v4.5.0 built in a v4.4.1 workspace."""
    kind, message = zs.zephyr_skew(west_yml("v4.5.0"), version_file(4, 4, 1), WS)
    assert kind == zs.MISMATCH
    assert "v4.5.0" in message and "v4.4.1" in message and WS in message
    assert "Nothing was built" in message and "tan bootstrap" in message


def test_a_major_mismatch_is_an_error():
    kind, _message = zs.zephyr_skew(west_yml("v4.5.0"), version_file(3, 7, 0), WS)
    assert kind == zs.MISMATCH


def test_a_patch_only_mismatch_is_a_warning_and_still_names_both():
    kind, message = zs.zephyr_skew(west_yml("v4.4.1"), version_file(4, 4, 0), WS)
    assert kind == zs.PATCHLEVEL
    assert "v4.4.1" in message and "v4.4.0" in message and "building anyway" in message


@pytest.mark.parametrize("body", [None, "", "VERSION_MAJOR = 4\n"])
def test_a_missing_or_unparsable_version_file_is_reported_unchecked(body):
    kind, message = zs.zephyr_skew(west_yml("v4.5.0"), body, WS)
    assert kind == zs.UNCHECKED
    assert f"{WS}/zephyr/VERSION" in message and "did not run" in message


@pytest.mark.parametrize("body", [None, west_yml("main"), west_yml("0123abcd"), "manifest: {}\n"])
def test_a_west_yml_with_no_tagged_zephyr_is_reported_unchecked(body):
    kind, message = zs.zephyr_skew(body, version_file(4, 5, 0), WS)
    assert kind == zs.UNCHECKED and "west.yml" in message


def test_a_prerelease_pin_compares_on_its_release_triple():
    assert zs.zephyr_skew(west_yml("v4.5.0-rc1"), version_file(4, 5, 0), WS) is None
