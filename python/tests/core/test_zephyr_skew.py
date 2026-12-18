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


@pytest.mark.parametrize("pin,have", [("v4.4.1", (4, 4, 0)), ("v4.5.0", (4, 5, 99))])
def test_a_patch_only_mismatch_is_an_error_too(pin, have):
    """Full MAJOR.MINOR.PATCH, as `doctor.zephyr-version` (tan-cli#159): never a
    MAJOR.MINOR truncation."""
    kind, message = zs.zephyr_skew(west_yml(pin), version_file(*have), WS)
    assert kind == zs.MISMATCH
    assert pin in message and "v{}.{}.{}".format(*have) in message


@pytest.mark.parametrize("body", [None, "", "VERSION_MAJOR = 4\n"])
def test_a_missing_or_unparsable_version_file_is_reported_unchecked(body):
    kind, message = zs.zephyr_skew(west_yml("v4.5.0"), body, WS)
    assert kind == zs.UNCHECKED
    assert f"{WS}/zephyr/VERSION" in message and "did not run" in message


def test_an_unreadable_west_yml_says_so():
    kind, message = zs.zephyr_skew(None, version_file(4, 5, 0), WS)
    assert kind == zs.UNCHECKED and "west.yml is missing or unreadable" in message


@pytest.mark.parametrize("body", [west_yml("main"), west_yml("0123abcd"), "manifest: {}\n"])
def test_a_west_yml_with_no_tagged_zephyr_is_reported_unchecked(body):
    kind, message = zs.zephyr_skew(body, version_file(4, 5, 0), WS)
    assert kind == zs.UNCHECKED and "names no tagged `zephyr` revision" in message


def test_a_prerelease_pin_compares_on_its_release_triple():
    assert zs.zephyr_skew(west_yml("v4.5.0-rc1"), version_file(4, 5, 0), WS) is None


def test_extraversion_is_ignored_as_doctor_ignores_it():
    """An rc workspace (`EXTRAVERSION = rc1`) against the release pin compares equal, in
    both checks: `parse_zephyr_version_file` does not read EXTRAVERSION."""
    body = version_file(4, 5, 0).replace("EXTRAVERSION =", "EXTRAVERSION = rc1")
    assert zs.zephyr_skew(west_yml("v4.5.0"), body, WS) is None


@pytest.mark.parametrize("pin,have", [
    ("v4.5.0", (4, 5, 0)), ("v4.5.0", (4, 4, 1)), ("v4.4.1", (4, 4, 0)), ("v4.5.0", (4, 5, 99)),
    ("v4.5.0-rc1", (4, 5, 0)), ("v3.7.0", (4, 5, 0)),
])
def test_the_verdict_agrees_with_doctor_zephyr_version(pin, have):
    from tan.commands.doctor_cmd import zephyr_version_preflight_check
    from tan.core.bootstrap import parse_west_zephyr_pin, parse_zephyr_version_file

    body, yml = version_file(*have), west_yml(pin)
    doctor = zephyr_version_preflight_check(
        parse_zephyr_version_file(body), parse_west_zephyr_pin(yml))
    verdict = zs.zephyr_skew(yml, body, WS)
    assert (doctor.status == "fail") == (verdict is not None and verdict[0] == zs.MISMATCH)
