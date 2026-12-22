# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#3200 step 2: the opt-in LLVM toolchain's pure decisions -- its own
stamp, its own row digest, and the disk preflight -- and the promise that none
of it moves the GNU stamp a tan 0.9.0-rc2 sharing the store reads."""
from __future__ import annotations

import json
from pathlib import Path

from tan.core import toolchain_llvm as llvm
from tan.core import toolchain_provision as tp

REAL = (
    Path(__file__).resolve().parents[3] / "contract" / "fixtures" / "toolchains" / "toolchains.json"
).read_text(encoding="utf-8")

#: The alp-sdk `metadata/toolchains.json` linux-x86_64 llvm-toolchain row
#: (alp-sdk d0d1a0171, #3212).
LINUX_LLVM_ROW = {
    "host": "linux-x86_64", "component": "llvm-toolchain",
    "filename": "toolchain_llvm_linux-x86_64.tar.xz", "sizeBytes": 263061912,
    "sha256": "c" * 64, "tier": "A", "licence": None,
}


def _with_llvm(text: str = REAL, *, footprint: dict | None = None, row: dict | None = None) -> str:
    """`text` with `row` as its ONLY llvm-toolchain row and no measured LLVM
    footprint unless given. The vendored pin carries a row and a footprint per
    host since alp-sdk#3200 step 2 merged; they are dropped first so each test
    controls exactly what LLVM pin it sees."""
    doc = json.loads(text)
    doc["zephyrSdk"]["artifacts"] = [
        a for a in doc["zephyrSdk"]["artifacts"] if a["component"] != llvm.LLVM_COMPONENT
    ] + [dict(row or LINUX_LLVM_ROW)]
    doc["measuredFootprint"]["extractedBytes"].pop("llvmToolchain", None)
    if footprint is not None:
        doc["measuredFootprint"]["extractedBytes"]["llvmToolchain"] = footprint
    return json.dumps(doc, indent=2)


def _stamp(manifest, host="linux-x86_64", **over) -> llvm.LlvmStamp:
    art = llvm.llvm_artifact(manifest, host)
    stamp = llvm.new_llvm_stamp(manifest, art, "clang version 20.1.8", "LLD 20.1.8", True)
    return stamp if not over else llvm.LlvmStamp(**{**stamp.__dict__, **over})


def test_the_stamp_round_trips():
    manifest = tp.parse_toolchain_manifest(_with_llvm())
    stamp = _stamp(manifest)
    text = llvm.render_llvm_stamp(stamp)
    assert llvm.parse_llvm_stamp(text) == stamp
    doc = json.loads(text)
    assert doc["component"] == "llvm-toolchain"
    assert doc["sizeBytes"] == 263061912 and doc["sha256"] == "c" * 64
    assert doc["probe"] == {"clang": "clang version 20.1.8", "lld": "LLD 20.1.8", "clangRuntimes": True}
    assert llvm.llvm_stamp_verdict(stamp, manifest, "linux-x86_64") is llvm.LlvmVerdict.MATCH


def test_a_gnu_stamp_does_not_parse_as_an_llvm_one():
    manifest = tp.parse_toolchain_manifest(REAL)
    gnu = tp.render_stamp(tp.new_stamp(manifest, "linux-x86_64", "arm-zephyr-eabi"))
    assert llvm.parse_llvm_stamp(gnu) is None
    assert llvm.parse_llvm_stamp("not json") is None


def test_the_gnu_digest_and_an_rc2_stamp_are_unchanged_by_llvm_rows():
    """The 0.9.0-rc2 compatibility promise: the GNU digest, the GNU stamp a
    tan 0.9.0-rc2 wrote, and its verdict do not move when the LLVM row lands."""
    before = tp.parse_toolchain_manifest(REAL)
    after = tp.parse_toolchain_manifest(_with_llvm(footprint={"linux-x86_64": 1735066632}))
    assert before.digest("linux-x86_64") == after.digest("linux-x86_64")
    rc2_stamp = tp.parse_stamp(tp.render_stamp(tp.new_stamp(before, "linux-x86_64", "arm-zephyr-eabi")))
    assert tp.stamp_verdict(rc2_stamp, after, "linux-x86_64") is tp.StampVerdict.MATCH
    assert tp.INSTALLED_COMPONENTS == ("minimal-sdk", "arm-zephyr-eabi-toolchain")
    assert tp.STAMP_FILENAME != llvm.LLVM_STAMP_FILENAME


RC2 = Path(__file__).resolve().parents[1] / "fixtures" / "llvm_rc2_store"


def test_a_real_rc2_gnu_stamp_still_matches_and_is_not_an_llvm_stamp():
    """The bytes tan 0.9.0-rc2 wrote on gw for this exact alp-sdk manifest
    (llvm-toolchain rows included; see PROVENANCE.txt). This branch must read
    it as a match, compute the same digest rc2 recorded, and not touch it."""
    stamp_text = (RC2 / "rc2-gnu-stamp.json").read_text(encoding="utf-8")
    manifest = tp.parse_toolchain_manifest((RC2 / "toolchains-8da6928f.json").read_text(encoding="utf-8"))
    stamp = tp.parse_stamp(stamp_text)
    assert stamp is not None and stamp.host == "linux-x86_64"
    assert tp.stamp_verdict(stamp, manifest, "linux-x86_64") is tp.StampVerdict.MATCH
    assert stamp.pin_digest == manifest.digest("linux-x86_64")
    assert stamp.manifest_digest == manifest.whole_file_digest()
    assert tp.render_stamp(stamp) == stamp_text  # this tan writes rc2's exact bytes
    assert llvm.parse_llvm_stamp(stamp_text) is None
    assert llvm.llvm_artifact(manifest, "linux-x86_64").size_bytes == 263061912


def test_the_windows_long_path_warning():
    short = "C:\\Users\\ab\\.alp\\toolchains\\zephyr-sdk-1.0.1-arm-zephyr-eabi\\llvm.tmp-1234"
    assert llvm.long_path_warning(short, is_windows=True) is None
    deep = "C:\\" + "x" * (llvm.WINDOWS_MAX_PATH_CHARS - llvm.LLVM_LONGEST_MEMBER_CHARS - 4)
    assert len(deep) + 1 + llvm.LLVM_LONGEST_MEMBER_CHARS == llvm.WINDOWS_MAX_PATH_CHARS
    assert llvm.long_path_warning(deep, is_windows=True) is None
    warning = llvm.long_path_warning(deep + "y", is_windows=True)
    assert warning is not None and "260 characters" in warning
    assert "LongPathsEnabled" in warning and "ALP_TOOLCHAIN_ROOT" in warning
    assert llvm.long_path_warning("/" + "x" * 400, is_windows=False) is None


def test_the_tree_size_is_a_lower_bound():
    measured = 1735066632
    assert llvm.tree_size_refusal(measured, measured) is None
    assert llvm.tree_size_refusal(measured + 4096, measured) is None
    assert llvm.tree_size_refusal(int(measured * 0.99), measured) is None  # -1 %
    refusal = llvm.tree_size_refusal(int(measured * 0.97), measured)  # -3 %
    assert refusal is not None and str(measured) in refusal and "partial" in refusal
    assert llvm.tree_size_refusal(5, None) is None


def test_the_row_digest_covers_that_row_only():
    a = tp.parse_toolchain_manifest(_with_llvm())
    edited = json.loads(_with_llvm())
    edited["_comment"] = "edited"
    edited["zephyrSdk"]["artifacts"][0]["sha256"] = "0" * 64  # a GNU row
    b = tp.parse_toolchain_manifest(json.dumps(edited))
    assert llvm.row_digest(a, llvm.llvm_artifact(a, "linux-x86_64")) == llvm.row_digest(
        b, llvm.llvm_artifact(b, "linux-x86_64")
    )


def test_a_moved_llvm_pin_is_pin_changed():
    old = tp.parse_toolchain_manifest(_with_llvm())
    new = tp.parse_toolchain_manifest(_with_llvm(row={**LINUX_LLVM_ROW, "sha256": "d" * 64}))
    assert llvm.llvm_stamp_verdict(_stamp(old), new, "linux-x86_64") is llvm.LlvmVerdict.PIN_CHANGED


def test_other_verdicts():
    manifest = tp.parse_toolchain_manifest(_with_llvm())
    assert llvm.llvm_stamp_verdict(None, manifest, "linux-x86_64") is llvm.LlvmVerdict.NO_STAMP
    assert llvm.llvm_stamp_verdict(_stamp(manifest), manifest, "macos-aarch64") is llvm.LlvmVerdict.NO_ROW
    other_host = _stamp(manifest, host="linux-x86_64")
    other_host = llvm.LlvmStamp(**{**other_host.__dict__, "host": "windows-x86_64"})
    assert llvm.llvm_stamp_verdict(other_host, manifest, "linux-x86_64") is llvm.LlvmVerdict.HOST_CHANGED
    unprobed = _stamp(manifest, lld_version="")
    assert llvm.llvm_stamp_verdict(unprobed, manifest, "linux-x86_64") is llvm.LlvmVerdict.UNVERIFIED
    no_runtimes = _stamp(manifest, runtimes_present=False)
    assert llvm.llvm_stamp_verdict(no_runtimes, manifest, "linux-x86_64") is llvm.LlvmVerdict.UNVERIFIED


def test_two_llvm_rows_for_one_host_is_no_row():
    doc = json.loads(_with_llvm())
    doc["zephyrSdk"]["artifacts"].append(dict(LINUX_LLVM_ROW))
    manifest = tp.parse_toolchain_manifest(json.dumps(doc))
    assert llvm.llvm_artifact(manifest, "linux-x86_64") is None


def test_the_preflight_uses_the_measured_figure():
    manifest = tp.parse_toolchain_manifest(_with_llvm(footprint={"linux-x86_64": 1735066632}))
    art = llvm.llvm_artifact(manifest, "linux-x86_64")
    need = llvm.llvm_disk_need(manifest, art)
    assert need.measured and need.extracted_bytes == 1735066632
    assert need.needed_bytes == int(1735066632 * 1.15) + 263061912
    assert llvm.llvm_disk_refusal(need.needed_bytes, need, "linux-x86_64") is None
    refusal = llvm.llvm_disk_refusal(need.needed_bytes - 1, need, "linux-x86_64")
    assert refusal is not None and "measured" in refusal


def test_without_the_figure_the_preflight_falls_back_and_says_so():
    manifest = tp.parse_toolchain_manifest(_with_llvm())
    art = llvm.llvm_artifact(manifest, "linux-x86_64")
    need = llvm.llvm_disk_need(manifest, art)
    assert not need.measured
    assert need.extracted_bytes == llvm.LLVM_FALLBACK_EXTRACTED_BYTES > 2586074070
    refusal = llvm.llvm_disk_refusal(0, need, "linux-x86_64")
    assert "measuredFootprint.extractedBytes.llvmToolchain.linux-x86_64" in refusal


def test_the_consent_lines_name_artifact_source_size_and_licence():
    manifest = tp.parse_toolchain_manifest(_with_llvm(footprint={"linux-x86_64": 1735066632}))
    art = llvm.llvm_artifact(manifest, "linux-x86_64")
    text = "\n".join(llvm.consent_lines(manifest, art, llvm.llvm_disk_need(manifest, art)))
    assert (
        "https://github.com/zephyrproject-rtos/sdk-ng/releases/download/v1.0.1/"
        "toolchain_llvm_linux-x86_64.tar.xz" in text
    )
    assert "263061912 bytes" in text and "licence" in text and "c" * 64 in text
