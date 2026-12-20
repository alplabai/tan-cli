# SPDX-License-Identifier: Apache-2.0
"""`tan.core.toolchain_provision` -- ADR 0021 Lane 1 P1 (issue #474)'s pure
decision logic: host identity, the `metadata/toolchains.json` reader, the
artifact-keyed store's naming, the stamp's verdict function, and the disk
preflight. No IO, no subprocess, no network -- every case here is hermetic
and fast on purpose (the network path itself is exercised nowhere in this
file, matching this repo's own rule that CI must not download a real
toolchain on every PR).
"""
from __future__ import annotations

import json
from fnmatch import fnmatch
from pathlib import Path

import pytest

from tan.core import toolchain_provision as tp

#: The real producer output, vendored beside the consumer's own fixture --
#: never re-typed here, matching `test_bootstrap_command.py`'s own
#: `REAL_MANIFEST` convention ("a manifest fact re-spelled in a test is a
#: fact with two owners").
REAL_TOOLCHAINS_MANIFEST = (
    Path(__file__).resolve().parents[3] / "contract" / "fixtures" / "toolchains" / "toolchains.json"
).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Host identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sys_platform", "machine", "expected"),
    [
        ("linux", "x86_64", "linux-x86_64"),
        ("linux", "aarch64", "linux-aarch64"),
        ("darwin", "arm64", "macos-aarch64"),
        ("darwin", "x86_64", "macos-x86_64"),
        ("win32", "AMD64", "windows-x86_64"),
    ],
)
def test_toolchain_host_key_maps_the_hosts_west_sdk_install_actually_publishes(
    sys_platform, machine, expected
):
    assert tp.toolchain_host_key(sys_platform, machine) == expected


def test_windows_arm64_is_refused_by_name_with_the_wsl2_redirect_adr_0021_specifies():
    """ADR 0021: 'no official Zephyr SDK host build ... must be routed to
    WSL2-aarch64 with a clear message' -- not silently resolved to
    `windows-x86_64` (nothing on that host can execute those binaries)."""
    result = tp.toolchain_host_key("win32", "ARM64")
    assert isinstance(result, tp.UnsupportedHost)
    assert result.host_key == "windows-arm64"
    assert "WSL2" in result.reason


def test_the_windows_arm64_remedy_names_only_a_host_the_pin_can_actually_serve():
    """tan-cli#990 review MINOR: the old wording said 'WSL2 distro
    (linux-x86_64 or linux-aarch64)', but the pinned manifest -- both the
    vendored fixture and a live alp-sdk checkout -- publishes NO
    linux-aarch64 artifact at all. A reader following the old sentence onto
    WSL2-aarch64 would land on this SAME `UnsupportedHost` branch one level
    down (`linux-aarch64` is a valid HOST KEY, just not a published one).
    The remedy must name only the host this pin can serve."""
    result = tp.toolchain_host_key("win32", "ARM64")
    assert isinstance(result, tp.UnsupportedHost)
    assert "linux-x86_64" in result.reason
    assert "linux-aarch64" not in result.reason


@pytest.mark.parametrize(
    ("sys_platform", "machine"),
    [("linux", "riscv64"), ("darwin", "i386"), ("win32", "ia64"), ("freebsd12", "x86_64")],
)
def test_an_unrecognised_host_is_a_coded_honest_refusal_not_a_crash(sys_platform, machine):
    result = tp.toolchain_host_key(sys_platform, machine)
    assert isinstance(result, tp.UnsupportedHost)
    assert result.reason  # never blank -- always names something


# ---------------------------------------------------------------------------
# The manifest reader
# ---------------------------------------------------------------------------


def test_the_real_manifest_parses_and_reports_the_pinned_version():
    manifest = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    assert manifest.version == "1.0.1"
    assert manifest.base_url.startswith("https://")
    assert len(manifest.artifacts) > 0
    assert manifest.extracted_bytes_whole_sdk == 2026739200


def test_intel_mac_is_a_coded_honest_skip_because_the_pinned_manifest_ships_no_row_for_it():
    """ADR 0021's named case, reproduced from the REAL manifest rather than a
    hand-built one: 'upstream ships no macos-x86_64 toolchain'. General,
    manifest-driven form -- no per-platform special-casing in the reader."""
    manifest = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    assert tp.artifacts_missing_for_host(manifest, "macos-x86_64") is True
    assert tp.artifacts_missing_for_host(manifest, "linux-x86_64") is False


@pytest.mark.parametrize(
    ("bad_text", "expected_fragment"),
    [
        ("not json at all {{{", "not valid JSON"),
        ("[]", "not a JSON object"),
        ("{}", "zephyrSdk"),
        (json.dumps({"zephyrSdk": {"version": "1.0.1"}}), "baseUrl"),
        (json.dumps({"zephyrSdk": {"version": "1.0.1", "baseUrl": "x"}}), "artifacts"),
        (
            json.dumps(
                {"zephyrSdk": {"version": "1.0.1", "baseUrl": "x", "artifacts": [{"host": "a"}]}}
            ),
            "artifacts",
        ),
    ],
)
def test_a_malformed_manifest_names_exactly_which_field_is_wrong(bad_text, expected_fragment):
    with pytest.raises(tp.ToolchainManifestError, match=expected_fragment):
        tp.parse_toolchain_manifest(bad_text)


def test_an_older_manifest_shape_with_no_measured_footprint_is_not_a_parse_error():
    """`extractedBytes` postdates the schema (2026-07-26 amendment) -- a
    manifest predating it must still parse; disk preflight is what treats
    the resulting `None` as "cannot preflight", not this function."""
    doc = {
        "zephyrSdk": {
            "version": "0.16.8",
            "baseUrl": "https://example.invalid/",
            "artifacts": [
                {
                    "host": "linux-x86_64", "component": "minimal-sdk",
                    "filename": "x.tar.xz", "sizeBytes": 1, "sha256": "a" * 64,
                }
            ],
        }
    }
    manifest = tp.parse_toolchain_manifest(json.dumps(doc))
    assert manifest.extracted_bytes_whole_sdk is None
    assert tp.required_bytes(manifest) is None


# ---------------------------------------------------------------------------
# The store's naming + root resolution
# ---------------------------------------------------------------------------


def test_store_dir_name_is_keyed_by_artifact_not_by_an_sdk_checkout():
    assert tp.store_dir_name("1.0.1") == "zephyr-sdk-1.0.1-arm-zephyr-eabi"
    assert tp.store_dir_name("0.17.0") == tp.store_dir_name("0.17.0")  # stable, pure
    assert tp.store_dir_name("1.0.1") != tp.store_dir_name("1.0.2")  # two pins, two dirs


def test_alp_toolchain_root_env_override_is_honoured_and_marked_adopted():
    resolved = tp.resolve_toolchain_root("/mnt/shared/toolchains", "/home/u/.alp")
    assert resolved.path_str == "/mnt/shared/toolchains"
    assert resolved.adopted is True


def test_a_blank_override_falls_back_to_the_default_and_is_not_adopted():
    resolved = tp.resolve_toolchain_root("   ", "/home/u/.alp")
    assert resolved.adopted is False
    assert resolved.path_str.endswith("toolchains")
    assert "/home/u/.alp" in resolved.path_str


def test_wreckage_glob_pattern_only_matches_this_leafs_own_tmp_siblings():
    pattern = tp.wreckage_glob_pattern("zephyr-sdk-1.0.1-arm-zephyr-eabi")
    assert pattern == "zephyr-sdk-1.0.1-arm-zephyr-eabi.tmp-*"
    # A DIFFERENT pin's directory never matches this pin's pattern.
    other = "zephyr-sdk-1.0.2-arm-zephyr-eabi"
    assert not Path(other).match(pattern)


# ---------------------------------------------------------------------------
# The stamp -- the ONE verdict function
# ---------------------------------------------------------------------------


def _manifest(version="1.0.1", extra="", sha="a"):
    return tp.parse_toolchain_manifest(
        json.dumps(
            {
                "zephyrSdk": {
                    "version": version,
                    "baseUrl": "https://example.invalid/",
                    "artifacts": [
                        {
                            "host": HOST, "component": component,
                            "filename": f"{component}.tar.xz", "sizeBytes": 1, "sha256": sha * 64,
                        }
                        for component in tp.INSTALLED_COMPONENTS
                    ],
                },
                "_extra": extra,
            }
        )
    )


HOST = "linux-x86_64"


def test_no_stamp_is_never_valid():
    assert tp.stamp_matches_pin(None, _manifest(), HOST) is False
    assert tp.stamp_verdict(None, _manifest(), HOST) is tp.StampVerdict.NO_STAMP


def test_a_stamp_for_the_current_pin_is_valid():
    manifest = _manifest()
    stamp = tp.new_stamp(manifest, HOST, "arm-zephyr-eabi-gcc 14.3.0")
    assert tp.stamp_matches_pin(stamp, manifest, HOST) is True


def test_a_stamp_naming_a_different_version_is_invalid_even_with_a_stale_digest_copied_over():
    old = _manifest(version="1.0.0")
    stamp = tp.new_stamp(old, HOST, "triple")
    new = _manifest(version="1.0.1")
    assert tp.stamp_verdict(stamp, new, HOST) is tp.StampVerdict.VERSION_CHANGED


def test_a_stamp_written_on_another_host_is_refused():
    """tan-cli#1634 review: a schema-2 stamp names its host; a store copied or
    shared to a different host is not verified for it."""
    doc = json.loads(REAL_TOOLCHAINS_MANIFEST)
    manifest = tp.parse_toolchain_manifest(json.dumps(doc))
    stamp = tp.new_stamp(manifest, "windows-x86_64", "triple")
    assert tp.stamp_verdict(stamp, manifest, "linux-x86_64") is tp.StampVerdict.HOST_CHANGED
    assert "written on windows-x86_64, not this host (linux-x86_64)" in tp.stamp_mismatch_reason(
        stamp, manifest, "linux-x86_64"
    )


@pytest.mark.parametrize("schema", [1, 2])
def test_a_host_the_pin_lists_no_rows_for_never_matches(schema):
    """A pin with zero rows for the running host must not match, even with a
    stamp whose digest was computed over those zero rows."""
    manifest = _manifest()
    host = "macos-x86_64"
    stamp = tp.new_stamp(manifest, host, "t") if schema == 2 else tp.parse_stamp(_legacy_stamp_text(manifest))
    assert tp.stamp_verdict(stamp, manifest, host) is tp.StampVerdict.PIN_INCOMPLETE
    assert "macos-x86_64" in tp.stamp_mismatch_reason(stamp, manifest, host)


def test_a_duplicated_installed_row_never_matches():
    doc = json.loads(_manifest().raw_text)
    doc["zephyrSdk"]["artifacts"].append(dict(doc["zephyrSdk"]["artifacts"][0]))
    manifest = tp.parse_toolchain_manifest(json.dumps(doc))
    stamp = tp.new_stamp(manifest, HOST, "t")
    assert tp.stamp_verdict(stamp, manifest, HOST) is tp.StampVerdict.PIN_INCOMPLETE


def test_a_missing_installed_component_never_matches():
    doc = json.loads(_manifest().raw_text)
    doc["zephyrSdk"]["artifacts"] = doc["zephyrSdk"]["artifacts"][:1]
    manifest = tp.parse_toolchain_manifest(json.dumps(doc))
    stamp = tp.new_stamp(manifest, HOST, "t")
    assert tp.stamp_verdict(stamp, manifest, HOST) is tp.StampVerdict.PIN_INCOMPLETE


def test_version_skew_masquerading_as_health_the_adr_0021_case():
    """'a stamped 1.0.1 store against a moved pin is a Fail with a fix, not
    "a toolchain exists"' -- an installed artifact's sha256 rotated (a
    corrected pin, a re-signed release) while the version string stayed put.
    The digest must catch what a bare version compare cannot.
    """
    before = _manifest(sha="a")
    stamp = tp.new_stamp(before, HOST, "triple")
    after = _manifest(sha="b")
    assert before.digest(HOST) != after.digest(HOST)
    assert tp.stamp_verdict(stamp, after, HOST) is tp.StampVerdict.PIN_CHANGED


# ---------------------------------------------------------------------------
# tan-cli#1634 -- the digest covers only what tan installs
# ---------------------------------------------------------------------------

#: alp-sdk feat/llvm-toolchain-pin's toolchains.json: the vendored pin plus
#: three `llvm-toolchain` rows (see the fixture's PROVENANCE.txt).
LLVM_PIN_MANIFEST = (
    Path(__file__).resolve().parents[1] / "fixtures" / "toolchains_llvm_pin" / "toolchains.json"
).read_text(encoding="utf-8")

ALL_HOSTS = ("linux-x86_64", "windows-x86_64", "macos-aarch64")


def _edited(text, edit):
    doc = json.loads(text)
    edit(doc)
    return tp.parse_toolchain_manifest(json.dumps(doc, indent=2))


@pytest.mark.parametrize("host", ALL_HOSTS)
def test_llvm_rows_do_not_move_the_digest(host):
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    with_llvm = tp.parse_toolchain_manifest(LLVM_PIN_MANIFEST)
    assert any(a.component == "llvm-toolchain" for a in with_llvm.artifacts_for_host(host))
    assert vendored.whole_file_digest() != with_llvm.whole_file_digest()
    assert vendored.digest(host) == with_llvm.digest(host)


def test_a_comment_edit_does_not_move_the_digest():
    before = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    after = _edited(REAL_TOOLCHAINS_MANIFEST, lambda d: d.update(_comment="reworded"))
    assert before.digest(HOST) == after.digest(HOST)


def test_another_hosts_row_does_not_move_this_hosts_digest():
    def edit(doc):
        for a in doc["zephyrSdk"]["artifacts"]:
            if a["host"] == "windows-x86_64":
                a["sha256"] = "0" * 64

    before = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    after = _edited(REAL_TOOLCHAINS_MANIFEST, edit)
    assert before.digest("linux-x86_64") == after.digest("linux-x86_64")
    assert before.digest("windows-x86_64") != after.digest("windows-x86_64")


@pytest.mark.parametrize("component", tp.INSTALLED_COMPONENTS)
def test_changing_an_installed_rows_sha256_moves_the_digest(component):
    def edit(doc):
        for a in doc["zephyrSdk"]["artifacts"]:
            if a["host"] == HOST and a["component"] == component:
                a["sha256"] = "0" * 64

    before = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    after = _edited(REAL_TOOLCHAINS_MANIFEST, edit)
    assert before.digest(HOST) != after.digest(HOST)
    stamp = tp.new_stamp(before, HOST, "triple")
    assert tp.stamp_verdict(stamp, after, HOST) is tp.StampVerdict.PIN_CHANGED


@pytest.mark.parametrize(
    ("field", "value"),
    [("filename", "renamed.tar.xz"), ("sizeBytes", 12345), ("sha256", "0" * 64)],
)
@pytest.mark.parametrize("component", tp.INSTALLED_COMPONENTS)
def test_every_installed_row_field_moves_the_digest(component, field, value):
    def edit(doc):
        for a in doc["zephyrSdk"]["artifacts"]:
            if a["host"] == HOST and a["component"] == component:
                a[field] = value

    before = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    after = _edited(REAL_TOOLCHAINS_MANIFEST, edit)
    assert before.digest(HOST) != after.digest(HOST)


def test_changing_the_base_url_moves_the_digest():
    before = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    after = _edited(
        REAL_TOOLCHAINS_MANIFEST, lambda d: d["zephyrSdk"].update(baseUrl="https://mirror.invalid/")
    )
    assert before.digest(HOST) != after.digest(HOST)
    stamp = tp.new_stamp(before, HOST, "triple")
    assert tp.stamp_verdict(stamp, after, HOST) is tp.StampVerdict.PIN_CHANGED


def test_changing_the_version_moves_the_digest():
    before = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    after = _edited(REAL_TOOLCHAINS_MANIFEST, lambda d: d["zephyrSdk"].update(version="1.0.2"))
    assert before.digest(HOST) != after.digest(HOST)
    stamp = tp.new_stamp(before, HOST, "triple")
    assert tp.stamp_verdict(stamp, after, HOST) is tp.StampVerdict.VERSION_CHANGED


def test_a_new_stamp_survives_the_llvm_pin_and_round_trips():
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    stamp = tp.parse_stamp(tp.render_stamp(tp.new_stamp(vendored, HOST, "triple")))
    assert stamp is not None and stamp.host == HOST and stamp.pin_digest == vendored.digest(HOST)
    assert tp.stamp_matches_pin(stamp, tp.parse_toolchain_manifest(LLVM_PIN_MANIFEST), HOST)


def test_a_matching_legacy_stamp_upgrades_to_schema_2_keeping_its_checks():
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    legacy = tp.ToolchainStamp("1.0.1", vendored.whole_file_digest(), "gcc 14", True, False)
    up = tp.upgraded_stamp(legacy, vendored, HOST)
    assert (up.host, up.pin_digest) == (HOST, vendored.digest(HOST))
    assert (up.target_triple, up.pin_checked, up.bundle_pin_checked) == ("gcc 14", True, False)
    assert up.manifest_digest == vendored.whole_file_digest()


def test_a_new_stamp_keeps_the_whole_file_digest_an_older_tan_reads():
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    doc = json.loads(tp.render_stamp(tp.new_stamp(vendored, HOST, "triple")))
    assert doc["schemaVersion"] == 2
    assert doc["manifestDigest"] == vendored.whole_file_digest()


def _legacy_stamp_text(manifest):
    """A stamp exactly as tan wrote it before tan-cli#1634."""
    return json.dumps(
        {
            "schemaVersion": 1, "version": manifest.version,
            "manifestDigest": manifest.whole_file_digest(),
            "targetTriple": "arm-zephyr-eabi", "pinChecked": True, "bundlePinChecked": True,
        }
    )


def test_an_old_stamp_from_the_vendored_pin_is_accepted_once_llvm_rows_land():
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    stamp = tp.parse_stamp(_legacy_stamp_text(vendored))
    assert stamp is not None and stamp.pin_digest is None
    with_llvm = tp.parse_toolchain_manifest(LLVM_PIN_MANIFEST)
    for host in ALL_HOSTS:
        assert tp.stamp_verdict(stamp, with_llvm, host) is tp.StampVerdict.MATCH


def test_an_old_stamp_is_refused_when_an_installed_sha256_changed():
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    stamp = tp.parse_stamp(_legacy_stamp_text(vendored))

    def edit(doc):
        doc["zephyrSdk"]["artifacts"][0]["sha256"] = "0" * 64  # linux-x86_64 minimal-sdk

    moved = _edited(LLVM_PIN_MANIFEST, edit)
    assert tp.stamp_verdict(stamp, moved, "linux-x86_64") is tp.StampVerdict.PIN_CHANGED
    # The table knows what this stamp installed, so the reason names the archives.
    reason = tp.stamp_mismatch_reason(stamp, moved, "linux-x86_64")
    assert "pinned archives in metadata/toolchains.json" in reason
    # Only this host's rows count: another host's install is unaffected.
    assert tp.stamp_verdict(stamp, moved, "windows-x86_64") is tp.StampVerdict.MATCH


def test_an_old_stamp_from_an_unpublished_file_matches_only_that_file():
    manifest = _manifest(extra="local edit")
    stamp = tp.parse_stamp(_legacy_stamp_text(manifest))
    assert tp.stamp_verdict(stamp, manifest, HOST) is tp.StampVerdict.MATCH
    other = _manifest(extra="another edit")
    assert tp.stamp_verdict(stamp, other, HOST) is tp.StampVerdict.LEGACY_UNVERIFIABLE


def test_the_legacy_table_names_every_published_file_tan_vendored():
    from tan.core.toolchain_legacy_pins import LEGACY_WHOLE_FILE_PINS

    for text in (REAL_TOOLCHAINS_MANIFEST, LLVM_PIN_MANIFEST):
        manifest = tp.parse_toolchain_manifest(text)
        legacy = LEGACY_WHOLE_FILE_PINS[manifest.whole_file_digest()]
        assert legacy.version == manifest.version
        for (host, component), sha in legacy.sha256_by_row.items():
            (row,) = [a for a in manifest.artifacts_for_host(host) if a.component == component]
            assert row.sha256 == sha


def test_the_mismatch_reason_tells_a_version_change_from_a_pin_text_change():
    vendored = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    bumped = _edited(REAL_TOOLCHAINS_MANIFEST, lambda d: d["zephyrSdk"].update(version="1.0.2"))
    version_reason = tp.stamp_mismatch_reason(tp.new_stamp(vendored, HOST, "t"), bumped, HOST)
    assert "stamp for Zephyr SDK 1.0.1, but this checkout now pins 1.0.2" in version_reason

    def edit(doc):
        doc["zephyrSdk"]["artifacts"][0]["sha256"] = "0" * 64

    moved = _edited(REAL_TOOLCHAINS_MANIFEST, edit)
    pin_reason = tp.stamp_mismatch_reason(tp.new_stamp(vendored, HOST, "t"), moved, HOST)
    assert "the version this checkout still pins" in pin_reason
    assert "pinned archives in metadata/toolchains.json" in pin_reason
    legacy_reason = tp.stamp_mismatch_reason(
        tp.parse_stamp(_legacy_stamp_text(_manifest(extra="x"))), _manifest(extra="y"), HOST
    )
    assert "the version this checkout still pins" in legacy_reason
    assert "predates per-artifact pin records" in legacy_reason
    assert len({version_reason, pin_reason, legacy_reason}) == 3


def test_stamp_round_trips_through_render_and_parse():
    stamp = tp.ToolchainStamp("1.0.1", "deadbeef" * 8, "arm-zephyr-eabi-gcc (Zephyr SDK) 14.3.0")
    parsed = tp.parse_stamp(tp.render_stamp(stamp))
    assert parsed == stamp


@pytest.mark.parametrize(
    "garbage",
    ["not json", "[]", "42", json.dumps({"version": "1.0.1"}), json.dumps({"version": 1, "manifestDigest": "x", "targetTriple": "y"})],
)
def test_an_unparseable_or_wrong_shaped_stamp_is_none_never_a_crash(garbage):
    assert tp.parse_stamp(garbage) is None


# ---------------------------------------------------------------------------
# Disk preflight -- "refuse with a number"
# ---------------------------------------------------------------------------


def test_disk_preflight_passes_with_room_to_spare():
    assert tp.disk_preflight_refusal(free_bytes=10 * (1 << 30), needed_bytes=2 * (1 << 30)) is None


def test_disk_preflight_refuses_and_names_both_numbers():
    refusal = tp.disk_preflight_refusal(free_bytes=1 * (1 << 30), needed_bytes=3 * (1 << 30))
    assert refusal is not None
    assert "1.00 GiB" in refusal
    assert "3.00 GiB" in refusal
    assert "--no-toolchain" in refusal


def test_required_bytes_applies_the_stated_margin():
    manifest = tp.parse_toolchain_manifest(REAL_TOOLCHAINS_MANIFEST)
    needed = tp.required_bytes(manifest)
    assert needed == int(2026739200 * 1.15)


def test_disk_preflight_boundary_is_inclusive_not_off_by_one():
    assert tp.disk_preflight_refusal(free_bytes=100, needed_bytes=100) is None
    assert tp.disk_preflight_refusal(free_bytes=99, needed_bytes=100) is not None


def test_low_disk_note_is_silent_with_room_to_spare():
    assert tp.low_disk_note(10 * (1 << 30)) is None


def test_low_disk_note_fires_under_the_floor_and_names_the_free_amount():
    note = tp.low_disk_note(100 * (1 << 20))  # 100 MiB
    assert note is not None
    assert "0.10 GiB" in note


def test_low_disk_note_boundary_is_inclusive_not_off_by_one():
    assert tp.low_disk_note(tp.LOW_DISK_AFTER_FAILURE_FLOOR_BYTES) is None
    assert tp.low_disk_note(tp.LOW_DISK_AFTER_FAILURE_FLOOR_BYTES - 1) is not None


# ---------------------------------------------------------------------------
# The netrc residue an older tan (tan-cli#1143, before #1556) may have left
# ---------------------------------------------------------------------------


def test_the_credential_scratch_name_cannot_collide_with_a_store_or_with_wreckage():
    """The sweep's only proof of provenance is the name, so the name must be
    unmistakable: nothing else tan writes under the toolchain root starts
    with a dot."""
    assert tp.NETRC_SCRATCH_PREFIX.startswith(".")
    assert tp.netrc_scratch_glob_pattern() == ".alp-netrc-*"
    leaf = tp.store_dir_name("1.0.1")
    assert not leaf.startswith(tp.NETRC_SCRATCH_PREFIX)
    assert not fnmatch(leaf, tp.netrc_scratch_glob_pattern())
    assert not fnmatch(
        f"{leaf}{tp.TMP_SUFFIX_PREFIX}4242", tp.netrc_scratch_glob_pattern()
    )
    assert not fnmatch(f"{tp.NETRC_SCRATCH_PREFIX}abcd", tp.wreckage_glob_pattern(leaf))


def test_each_stamp_generation_is_described_as_exactly_what_it_checked():
    """tan-cli#1556 review: a stamp written before tan hashed the minimal bundle
    itself must never read as fully pin-checked, and an unmarked one must say
    its archives were never compared with the pin."""
    full = tp.stamp_provenance(tp.ToolchainStamp("1", "d", "t", True, True))
    toolchain_only = tp.stamp_provenance(tp.ToolchainStamp("1", "d", "t", True, False))
    unchecked = tp.stamp_provenance(tp.ToolchainStamp("1", "d", "t", False, False))

    assert "minimal bundle and the toolchain archive were hashed" in full
    assert "release sha256.sum, which tan compared with the pin" in toolchain_only
    assert "never saw the bundle's bytes" in toolchain_only
    assert "never checked" in unchecked
    assert tp.stamp_provenance(None) == unchecked
    assert len({full, toolchain_only, unchecked}) == 3


def test_the_bundle_flag_round_trips_and_defaults_off_for_older_stamps():
    old = tp.parse_stamp('{"version":"1","manifestDigest":"d","targetTriple":"t","pinChecked":true}')
    new = tp.parse_stamp(tp.render_stamp(tp.ToolchainStamp("1", "d", "t", True, True)))

    assert old is not None and old.pin_checked and not old.bundle_pin_checked
    assert new is not None and new.bundle_pin_checked
