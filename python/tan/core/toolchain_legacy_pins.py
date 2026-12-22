# SPDX-License-Identifier: Apache-2.0
"""What the pre-tan-cli#1634 toolchain stamps were written against.

Before tan-cli#1634 a stamp's `manifestDigest` was the sha256 of the WHOLE
text of alp-sdk's `metadata/toolchains.json`, and the stamp recorded nothing
else about the pin. Such a stamp cannot say which archives it installed, so
this table maps known whole-file digests to the per-artifact sha256 rows
that file pinned. A legacy stamp is accepted only when its version AND the
running host's sha256 rows still equal the current pin
(`toolchain_provision.stamp_verdict`), so a tan upgrade or an alp-sdk edit
that does not touch an installed archive causes no reinstall. A stamp whose
digest is not here matches only the exact file it was written against.

Computed from the blobs of `metadata/toolchains.json` found in
alplabai/alp-sdk with `git log --all -- metadata/toolchains.json` on
2026-12-20, LF line endings, as `read_text` hands them to
`parse_toolchain_manifest`. Every one pins the same Zephyr SDK 1.0.1
archives. Two of them (`8e39f5a2`, `9eb719b7`) are pre-merge revisions on
alp-sdk's `feat/llvm-toolchain-pin` branch; the blob that branch merged as
(alp-sdk#3200 step 2), `c6ec4de4`, was added with tan-cli#1634's re-sync.

The table can keep growing: tan releases from before tan-cli#1634 still write
schema-1 stamps, so any alp-sdk `toolchains.json` someone bootstraps with
such a tan is a file a stamp may name. Add each published revision's digest
and rows; never remove one.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LegacyPin:
    version: str
    #: `(host, component) -> sha256` for every row tan installs
    #: (`toolchain_provision.INSTALLED_COMPONENTS`).
    sha256_by_row: dict[tuple[str, str], str]


_ZEPHYR_SDK_1_0_1 = LegacyPin(
    "1.0.1",
    {
        ("linux-x86_64", "minimal-sdk"): "ca9bc0ff66fafca1dac9d592a36d953cf16d096a9d09b1c0357f021cf9f6a7eb",
        ("linux-x86_64", "arm-zephyr-eabi-toolchain"): "21b85981cb5a1818d9bc53d82af80f208946ec038b982ff1907287572ed3a634",
        ("windows-x86_64", "minimal-sdk"): "17a557e7c6cea5e5c589508fe45a3f26aca4fa2c6153fe3e7b03aeb4b93fea4b",
        ("windows-x86_64", "arm-zephyr-eabi-toolchain"): "d08df2e83378dc8d28d0c67ab72d021ca633344b7a2bc053ababf9b8e677aa8d",
        ("macos-aarch64", "minimal-sdk"): "867063901f39528a6175a80ebc20367bd6cb440593e7e2650eda30392f1f6b65",
        ("macos-aarch64", "arm-zephyr-eabi-toolchain"): "4008edb5d4840cd994aedd7f1309bfb63e7243729d57839ebf1cc83c1f17c886",
    },
)

#: Whole-file sha256 of each known `metadata/toolchains.json` -> its pin.
#: The trailing comment is the alp-sdk blob id the digest was computed from.
#: `8e39f5a2` and `9eb719b7` are pre-merge feat/llvm-toolchain-pin revisions.
LEGACY_WHOLE_FILE_PINS: dict[str, LegacyPin] = {
    "16d26d4a29b1e44e787047f10029dd11ce5655233a5a3015a1be2a6741e0f478": _ZEPHYR_SDK_1_0_1,  # 1288ed5a
    "3883694cdc2a7bba2d5a7fa3bad8ea80dafe4986069403ddd74aadb0e6589cd7": _ZEPHYR_SDK_1_0_1,  # 168d5222
    "fdf29ee6caabe47d0051fba28c28baa1a2833d58e7d1d2d47fa0e6d96008c590": _ZEPHYR_SDK_1_0_1,  # 5baf4e59
    "b8b277ddba3685fda3ce7fb59760e3fd67caccacb132d9213a4b525fb2b807af": _ZEPHYR_SDK_1_0_1,  # 8cd846be
    "d333c5166ad571013055522758d660ade026c2f03ecea0291c5edc4a23868419": _ZEPHYR_SDK_1_0_1,  # 8e39f5a2
    "02a5a03c265fdf5649803d8fc77c48b1f65059ac0478993a7ce5f34d57cf4e6e": _ZEPHYR_SDK_1_0_1,  # 9eb719b7
    "7d8f315a9d9046a26d6551096babc986d366b7015134cd2cb222445eef02bec2": _ZEPHYR_SDK_1_0_1,  # ed2d8057
    # c6ec4de4: the blob alp-sdk#3200 step 2 merged as (alp-sdk dev at 0d2018149,
    # vendored as contract/fixtures/toolchains/toolchains.json by tan-cli#1634).
    "b44e1c914e96d14070f632dca418f72c341fe0905108f1edd9b950963ad20e5a": _ZEPHYR_SDK_1_0_1,  # c6ec4de4
}
