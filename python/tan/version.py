# SPDX-License-Identifier: Apache-2.0
# The Python port ships as tan v0.5.0 (maintainer decision, 2026-07-29).
#
# It must NOT reuse 0.4.0: that is the version of the SHIPPED Rust release, and
# alp-sdk-vscode pins SUPPORTED_CLI_VERSION = "0.4.0" and gates its refetch on
# isCliBehind(), which returns false on equality. A Python binary claiming
# "0.4.0" therefore never triggers an upgrade, while isNativeTanVersionOutput()
# happily ACCEPTS it -- an accepted CLI whose commands do not exist yet, which
# is strictly worse for a user's project than a rejected one.
#
# Pre-1.0 SemVer puts a break in the MINOR, and a language rewrite is a break.
#
# THIS IS A DEVELOPMENT VERSION, and that is the point (tan-cli#377). It sat at
# a flat "0.5.0-rc4" for the whole post-rc4 wave, which is the version of an
# ALREADY-PUBLISHED tag (v0.5.0-rc4 -> fbbea03d): the released binary and every
# build of this tree answered `tan 0.5.0-rc4` while behaving differently, so no
# bug report could name which one it was on. `version_check.py --not-released`
# now refuses that state, so this cannot silently recur next cycle.
#
# Why `-rc5.dev0` and not the obvious `0.5.0-dev`: `dev` sorts BELOW `rc` in
# SemVer AND in PEP 440, so `0.5.0-dev` would sort below the v0.5.0-rc4 this
# tree is built on top of -- a newer build claiming to predate the release it
# came after. `0.5.0-rc5.dev0` sorts rc4 < rc5.dev0 < rc5 < 0.5.0 in both
# ecosystems. It does NOT promise an rc5 will be cut: PEP 440 reads `X.devN` as
# "before X", and the next release being 0.5.0 (above rc5) keeps that true
# either way. Build metadata (`0.5.0-rc4+dev`) was rejected for the opposite
# reason -- SemVer 2.0.0 sec. 10 requires precedence to IGNORE it, so it would
# have sorted EQUAL to the published tag.
#
# At release: drop the pre-release entirely (`0.5.0`), date CHANGELOG.md's
# `## [0.5.0]` heading, and bring python/pyproject.toml (PEP 440 spelling)
# with it -- `python/scripts/version_check.py --selftest --self
# --not-released` checks all three together.
#
# 0.5.1: patch fix for the 27 camelCase issue codes v0.5.0 shipped in
# `contract/issue-codes.json` (`doctor.boardYaml`, `support-
# bundle.gdbserverBackend`, ...) -- all `"reserved"`/`"consumer": "none"`, so
# the rename is free. See CHANGELOG.md's `## [0.5.1]` entry.
#
# v0.5.1 published 2026-08-05, so this tree moves on the same day: leaving
# TAN_VERSION at "0.5.1" is the exact state `--not-released` exists to refuse,
# and it turned `version-identity` red on every open PR the moment that tag
# appeared. `0.5.2-rc1.dev0` is the spelling that check prescribes -- a `.devN`
# tail on the NEXT pre-release -- and it promises neither a 0.5.2 nor an rc1:
# PEP 440 reads `X.devN` as "before X", so a 0.6.0 next release still sorts
# above it. Its CHANGELOG home is `## [0.5.2] — Unreleased`, because a
# development version documents the release it heads for, never itself.
#
# v0.6.0-rc1 published 2026-08-14 (tan-cli#764): this is the SAME recurrence,
# one cycle later -- `dev`'s tip carried the published tag's exact version, so
# `--not-released` turned `version-identity` red on every PR opened against
# `dev` (#762, #763), for a reason unrelated to either diff. `0.6.0-rc2.dev0`
# is the same spelling this file has used twice before -- a `.devN` tail on
# the NEXT pre-release -- and carries the same non-promise: PEP 440 reads
# `X.devN` as "before X", so neither an actual rc2 nor the eventual 0.6.0 is
# guaranteed by this string, only that both sort above it. CHANGELOG home is
# `## [0.6.0] — Unreleased`, per `release_target()`.
#
# 0.6.1 RELEASE BUMP. The three prior notes above all record the same recurring
# defect -- a development tree carrying a PUBLISHED tag's exact version -- and
# are about moving OFF a released number. This one is the other direction: the
# `.dev0` tail comes off because this tree is what `v0.6.1` will name. Per
# `release_target()` a releasable version is its own CHANGELOG section verbatim,
# and `## [0.6.1]` already exists (the 204 `changelog.d/` fragments were folded
# into it in this same change), so no heading moves.
#
# The tag is NOT pushed by this change, deliberately. `release.yml`'s `build`
# job is `needs: [verify-version, gates, python-gates]`, and `python-gates`
# calls `parity.yml` with `python_only: true`, whose `release-sdk-parity` job
# byte-compares tan's renders against alp-sdk's `releases/latest`. That is
# `v0.16.0` today, against which `tests/parity/scaffold_byte_parity.py` exits 1
# (8 of 10 trees, 23 files -- measured 2026-09-17). A tag pushed now would fail
# `python-gates`, never reach `build`, and publish ZERO assets under an
# immutable tag -- the exact shape `release.yml:300`'s own comment warns about.
# tan-cli#1258 tracks the alp-sdk release that clears it; tag after that lands.
#
# RENUMBERED 0.6.1 -> 0.7.0 (maintainer decision). Everything above this line
# is left as written -- it is the accurate record of how this tree came to
# carry a plain, non-`.dev0` release number -- but the number itself was
# wrong: this tree's content breaks v0.6.0 consumers, and pre-1.0 SemVer puts
# a break in the MINOR, not the patch. `## [0.6.1]` becomes `## [0.7.0]` in
# CHANGELOG.md (same section, same 204 folded fragments, renamed, then
# extended with hand-written entries -- the floor, the doctor sub-bullet,
# `debug-config.sdk-identity-appended`, the model-code removal -- and with
# the preamble + BREAKING leads a follow-up review added), and
# `python/pyproject.toml` moves with it. Nothing else about the readiness
# picture above changes: the alp-sdk-floor blocker this file already
# documented (tan-cli#1258) still gates the tag push, under the new number.
#
# v0.7.0-rc1 published 2026-10-10 (tan-cli#770's automated post-release bump):
# the development line still carried the published tag's exact version, the
# state `version_check.py --not-released` exists to refuse. TAN_VERSION moves
# to `0.7.0-rc2.dev0` -- a `.devN` tail on the next pre-release -- which
# promises neither that release nor that pre-release number, only that both
# sort above it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.7.0] —
# Unreleased`, per `release_target()`.
#
# 0.7.0 RELEASE BUMP (2026-10-13). alp-sdk `v0.17.0` is the first stable
# release containing the floor (tan-cli#1258), so the `.dev0` tail comes off:
# this tree is what `v0.7.0` will name, and `## [0.7.0]` is dated in the same
# change, with the 20 post-rc1 `changelog.d/` fragments folded into it.
#
# v0.7.0 published 2026-10-13 (tan-cli#770's automated post-release bump): the
# development line still carried the published tag's exact version, the state
# `version_check.py --not-released` exists to refuse. TAN_VERSION moves to
# `0.7.1-rc1.dev0` -- a `.devN` tail on the next pre-release -- which promises
# neither that release nor that pre-release number, only that both sort above
# it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.7.1] — Unreleased`,
# per `release_target()`.
#
# 0.7.1-rc1 RELEASE BUMP (2026-10-20). The `.dev0` tail comes off: this tree is
# what `v0.7.1-rc1` will name, and `## [0.7.1-rc1]` is dated in the same change
# with the four `changelog.d/` fragments folded in. A pre-release because
# tan-cli#1556 replaced how `tan bootstrap` installs the Zephyr SDK; same alp-sdk
# `v0.17.0` floor as `v0.7.0`.
#
# v0.7.1-rc1 published 2026-10-20 (tan-cli#770's automated post-release bump):
# the development line still carried the published tag's exact version, the
# state `version_check.py --not-released` exists to refuse. TAN_VERSION moves
# to `0.7.1-rc2.dev0` -- a `.devN` tail on the next pre-release -- which
# promises neither that release nor that pre-release number, only that both
# sort above it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.7.1] —
# Unreleased`, per `release_target()`.
#
# v0.7.1 (2026-11-04): v0.7.1-rc1 promoted to the stable channel with no code
# changes; the automated post-release `.dev0` line is dropped. Same alp-sdk
# `v0.17.0` floor.
#
# v0.7.1 published 2026-11-04 (tan-cli#770's automated post-release bump): the
# development line still carried the published tag's exact version, the state
# `version_check.py --not-released` exists to refuse. TAN_VERSION moves to
# `0.7.2-rc1.dev0` -- a `.devN` tail on the next pre-release -- which promises
# neither that release nor that pre-release number, only that both sort above
# it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.7.2] — Unreleased`,
# per `release_target()`.
#
# `tan platform` (tan-cli#1571) is a new command, so the next release is a
# minor: the development line moves from `0.7.2-rc1.dev0` to `0.8.0-rc1.dev0`.
#
# v0.8.0 (2026-11-05): released as a stable minor without an rc. The only
# change since v0.7.1 is the additive `tan platform` command and the platform
# report in `tan doctor` (tan-cli#1571); no existing command changes behaviour.
# Same alp-sdk `v0.17.0` floor.
#
# v0.8.0 published 2026-11-05 (tan-cli#770's automated post-release bump): the
# development line still carried the published tag's exact version, the state
# `version_check.py --not-released` exists to refuse. TAN_VERSION moves to
# `0.8.1-rc1.dev0` -- a `.devN` tail on the next pre-release -- which promises
# neither that release nor that pre-release number, only that both sort above
# it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.8.1] — Unreleased`,
# per `release_target()`.
#
# 0.9.0-rc1 RELEASE BUMP (2026-12-18). The `.dev0` tail comes off and the minor
# moves: four additive features landed since `v0.8.0` (the `linux_mtd` backend,
# `--core-define`, the V2N/V2M SPI/I3C instances, per-revision
# `board_datecode`). A pre-release because the planner and the bootstrap pins
# moved to alp-sdk `v0.19.0-rc1` (Zephyr v4.5.0).
#
# v0.9.0-rc1 published 2026-12-19 (tan-cli#770's automated post-release bump):
# the development line still carried the published tag's exact version, the
# state `version_check.py --not-released` exists to refuse. TAN_VERSION moves
# to `0.9.0-rc2.dev0` -- a `.devN` tail on the next pre-release -- which
# promises neither that release nor that pre-release number, only that both
# sort above it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.9.0] —
# Unreleased`, per `release_target()`.
#
# 0.9.0-rc2 RELEASE BUMP (2026-12-20). The `.dev0` tail comes off; the minor
# stays. A second pre-release so the narrowed toolchain stamp digest
# (tan-cli#1634) ships before alp-sdk adds `llvm-toolchain` rows to
# `metadata/toolchains.json`, which an older tan reads as a stale stamp.
#
# v0.9.0-rc2 published 2026-12-20 (tan-cli#770's automated post-release bump):
# the development line still carried the published tag's exact version, the
# state `version_check.py --not-released` exists to refuse. TAN_VERSION moves
# to `0.9.0-rc3.dev0` -- a `.devN` tail on the next pre-release -- which
# promises neither that release nor that pre-release number, only that both
# sort above it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.9.0] —
# Unreleased`, per `release_target()`.
#
# 0.9.0-rc3 RELEASE BUMP (2026-12-22). The `.dev0` tail comes off; the minor
# stays, and it carries the breaking envelope change of tan-cli#1664. A third
# pre-release so a published tan reads the `${BUILD_ROOT}` plan token
# (tan-cli#1665) before alp-sdk emits it (alp-sdk#3223).
#
# 0.9.0-rc4 RELEASE BUMP (2026-12-22). v0.9.0-rc3 was tagged but its release
# job stopped at the toolchain-lock parity check, so nothing was published
# (tan-cli#1688). rc4 is that content with the pins on alp-sdk `v0.19.0-rc2`.
#
# Moved by hand on 2026-12-22, before the v0.9.0-rc4 tag: `main` held the
# finished rc4, and `dev` must not collect new work under that version. The
# post-release bump (tan-cli#770) then finds nothing to do. TAN_VERSION moves
# to `0.9.0-rc5.dev0` -- a `.devN` tail on the next pre-release -- which
# promises neither that release nor that pre-release number, only that both
# sort above it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.9.0] —
# Unreleased`, per `release_target()`.
#
# 0.9.0-rc5 RELEASE BUMP (2026-12-26). The `.dev0` tail comes off; the minor
# stays, and it carries the breaking change of tan-cli#1712: `tan flash` writes
# without `--confirm`. The pins are on alp-sdk `v0.19.0-rc3`.
#
# v0.9.0-rc5 published 2026-12-26 (tan-cli#770's automated post-release bump):
# the development line still carried the published tag's exact version, the
# state `version_check.py --not-released` exists to refuse. TAN_VERSION moves
# to `0.9.0-rc6.dev0` -- a `.devN` tail on the next pre-release -- which
# promises neither that release nor that pre-release number, only that both
# sort above it in SemVer and PEP 440 alike. CHANGELOG home is `## [0.9.0] —
# Unreleased`, per `release_target()`.
TAN_VERSION = "0.9.0-rc6.dev0"
