# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#3200 step 2: `tan bootstrap --toolchain llvm`. Hermetic: archives
are built in tmp_path and served by a fake opener; the phase tests stub the
install and the clang/ld.lld probe. Nothing is downloaded."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path

import pytest

from tan.commands import bootstrap_cmd
from tan.commands import bootstrap_llvm
from tan.commands import bootstrap_toolchain_fetch as fetch
from tan.commands import sdk_cmd
from tan.core import toolchain_llvm as llvm
from tan.core import toolchain_provision as tp
from tan.core.toolchain_provision import ToolchainArtifact


# ---------------------------------------------------------------------------
# install_pinned_llvm: download, hash, extract, shape check
# ---------------------------------------------------------------------------


def _tar(members: dict[str, bytes], symlinks: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _serve(monkeypatch, payload: bytes):
    class Opener:
        def open(self, req, timeout=None):  # noqa: ARG002
            return _Resp(payload)

    monkeypatch.setattr(sdk_cmd, "_releases_opener", lambda proxy: Opener())
    monkeypatch.setattr(fetch, "select_https_proxy", lambda url: None)


def _art(payload: bytes, *, sha=None, filename="toolchain_llvm_linux-x86_64.tar.xz") -> ToolchainArtifact:
    return ToolchainArtifact(
        "linux-x86_64", llvm.LLVM_COMPONENT, filename, len(payload),
        sha or hashlib.sha256(payload).hexdigest(),
    )


def _store(tmp_path: Path) -> Path:
    store = tmp_path / "store"
    store.mkdir()
    return store


def test_a_single_llvm_top_level_installs(tmp_path, monkeypatch):
    payload = _tar({"llvm/bin/clang": b"c", "llvm/lib/clang-runtimes/x": b"r"})
    _serve(monkeypatch, payload)
    store = _store(tmp_path)
    out = fetch.install_pinned_llvm("https://example.invalid/", _art(payload), store / "llvm.tmp-1")
    assert out.kind == "ok", out
    assert (store / "llvm.tmp-1" / "llvm" / "bin" / "clang").is_file()
    assert sorted(p.name for p in store.iterdir()) == ["llvm.tmp-1"]  # download scratch gone


@pytest.mark.skipif(os.name == "nt", reason="symlink + exec-bit extraction is POSIX")
def test_relative_symlinks_and_exec_bits_survive_the_data_filter(tmp_path, monkeypatch):
    payload = _tar({"llvm/bin/clang-20": b"c"}, {"llvm/bin/clang": "clang-20"})
    _serve(monkeypatch, payload)
    store = _store(tmp_path)
    assert fetch.install_pinned_llvm("https://e.invalid/", _art(payload), store / "x").kind == "ok"
    link = store / "x" / "llvm" / "bin" / "clang"
    assert link.is_symlink() and os.readlink(link) == "clang-20"
    assert (store / "x" / "llvm" / "bin" / "clang-20").stat().st_mode & stat.S_IXUSR


def test_a_wrong_top_level_is_refused(tmp_path, monkeypatch):
    payload = _tar({"toolchain/bin/clang": b"c"})
    _serve(monkeypatch, payload)
    out = fetch.install_pinned_llvm("https://e.invalid/", _art(payload), _store(tmp_path) / "x")
    assert out.kind == "install"
    assert "exactly one top-level llvm/" in out.message and "toolchain" in out.message


def test_a_second_top_level_entry_is_refused(tmp_path, monkeypatch):
    payload = _tar({"llvm/bin/clang": b"c", "README": b"x"})
    _serve(monkeypatch, payload)
    out = fetch.install_pinned_llvm("https://e.invalid/", _art(payload), _store(tmp_path) / "x")
    assert out.kind == "install"


def test_a_sha256_mismatch_is_refused_and_nothing_is_extracted(tmp_path, monkeypatch):
    good = _tar({"llvm/bin/clang": b"c"})
    evil = good[:-1] + bytes([good[-1] ^ 1])
    _serve(monkeypatch, evil)
    store = _store(tmp_path)
    out = fetch.install_pinned_llvm("https://e.invalid/", _art(good), store / "x")
    assert out.kind == "mismatch"
    assert out.got_sha256 == hashlib.sha256(evil).hexdigest()
    assert not (store / "x").exists()
    assert list(store.iterdir()) == []


def test_a_7z_archive_goes_through_the_7zip_extractor(tmp_path, monkeypatch):
    payload = b"7z-bytes"
    _serve(monkeypatch, payload)
    monkeypatch.setattr(fetch, "_find_seven_zip", lambda: "/opt/7z")
    seen = {}

    def fake_run(argv, **kw):  # noqa: ARG001
        seen["argv"] = argv
        dest = Path(argv[3][2:])  # -o<dest>
        (dest / "llvm" / "bin").mkdir(parents=True)
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(fetch, "_run", fake_run)
    art = _art(payload, filename="toolchain_llvm_windows-x86_64.7z")
    out = fetch.install_pinned_llvm("https://e.invalid/", art, _store(tmp_path) / "x")
    assert out.kind == "ok", out
    assert seen["argv"][:3] == ["/opt/7z", "x", "-y"]


def test_a_7z_archive_with_no_extractor_is_an_install_failure(tmp_path, monkeypatch):
    payload = b"7z-bytes"
    _serve(monkeypatch, payload)
    monkeypatch.setattr(fetch, "_find_seven_zip", lambda: None)
    art = _art(payload, filename="toolchain_llvm_windows-x86_64.7z")
    out = fetch.install_pinned_llvm("https://e.invalid/", art, _store(tmp_path) / "x")
    assert out.kind == "install" and "7-Zip" in out.message


# ---------------------------------------------------------------------------
# llvm_phase: the IO layer
# ---------------------------------------------------------------------------

LLVM_SHA = "c" * 64


#: The fake install below writes `clang` and `ld.lld` of one byte each.
FAKE_TREE_BYTES = 2


def _manifest_text(*, llvm_row: bool = True, footprint: int | None = FAKE_TREE_BYTES) -> str:
    rows = [
        {"host": "linux-x86_64", "component": "minimal-sdk", "filename": "x.tar.xz",
         "sizeBytes": 1, "sha256": "a" * 64},
        {"host": "linux-x86_64", "component": "arm-zephyr-eabi-toolchain", "filename": "y.tar.xz",
         "sizeBytes": 1, "sha256": "b" * 64},
    ]
    if llvm_row:
        rows.append({"host": "linux-x86_64", "component": "llvm-toolchain",
                     "filename": "toolchain_llvm_linux-x86_64.tar.xz", "sizeBytes": 1, "sha256": LLVM_SHA})
    extracted: dict = {"wholeSdk": 4096}
    if footprint is not None:
        extracted["llvmToolchain"] = {"linux-x86_64": footprint}
    return json.dumps({
        "zephyrSdk": {"version": "1.0.1", "baseUrl": "https://example.invalid/", "artifacts": rows},
        "measuredFootprint": {"extractedBytes": extracted},
    })


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A Linux host, a home-rooted toolchain store and an SDK checkout."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("ALP_TOOLCHAIN_ROOT", raising=False)
    monkeypatch.setattr(bootstrap_llvm.sys, "platform", "linux")
    monkeypatch.setattr(bootstrap_llvm.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(bootstrap_cmd, "TOOLCHAIN_RETRY_BACKOFF_S", 0)
    sdk = tmp_path / "alp-sdk"
    (sdk / "metadata").mkdir(parents=True)
    (sdk / "metadata" / "toolchains.json").write_text(_manifest_text(), encoding="utf-8")
    store = home / ".alp" / "toolchains" / tp.store_dir_name("1.0.1")
    return sdk, store


def _install_gnu(sdk: Path, store: Path) -> str:
    """Plant what a verified GNU install leaves; returns its stamp text."""
    gcc = store.joinpath(*tp.gcc_binary_relpath(is_windows=False))
    gcc.parent.mkdir(parents=True)
    gcc.write_text("gcc", encoding="utf-8")
    manifest = tp.parse_toolchain_manifest((sdk / "metadata" / "toolchains.json").read_text(encoding="utf-8"))
    text = tp.render_stamp(tp.new_stamp(manifest, "linux-x86_64", "arm-zephyr-eabi"))
    (store / tp.STAMP_FILENAME).write_text(text, encoding="utf-8")
    return text


@pytest.fixture
def installs(monkeypatch):
    calls = {"n": 0, "outcomes": []}

    def fake(base_url, art, extract_dir):  # noqa: ARG001
        calls["n"] += 1
        if calls["outcomes"]:
            return calls["outcomes"].pop(0)
        (extract_dir / "llvm" / "bin").mkdir(parents=True)
        (extract_dir / "llvm" / "lib" / "clang-runtimes").mkdir(parents=True)
        for name in ("clang", "ld.lld"):
            (extract_dir / "llvm" / "bin" / name).write_text("x", encoding="utf-8")
        return fetch.FetchOutcome("ok")

    monkeypatch.setattr(fetch, "install_pinned_llvm", fake)
    monkeypatch.setattr(
        bootstrap_llvm, "probe_status",
        lambda argv, *a, **kw: (True, "clang version 20.1.8\n" if argv[0].endswith("clang") else "LLD 20.1.8\n"),
    )
    return calls


def _phase(sdk: Path, *, dry_run=False):
    log = bootstrap_cmd.Log(json_mode=True)
    runner = bootstrap_cmd.Runner(json=True, dry_run=dry_run)
    bootstrap_llvm.llvm_phase(log, runner, str(sdk), is_windows=False)
    return log, runner


def test_a_clean_install_is_probed_placed_and_stamped(env, installs):
    sdk, store = env
    gnu_stamp = _install_gnu(sdk, store)
    log, _ = _phase(sdk)
    assert log.warnings == []
    assert (store / "llvm" / "bin" / "clang").is_file()
    stamp = bootstrap_llvm.read_llvm_stamp(store)
    assert stamp is not None and stamp.clang_version == "clang version 20.1.8" and stamp.lld_version == "LLD 20.1.8"
    # The GNU stamp is byte-identical and still matches: a 0.9.0-rc2 sharing
    # this store sees nothing new.
    assert (store / tp.STAMP_FILENAME).read_text(encoding="utf-8") == gnu_stamp
    manifest = tp.parse_toolchain_manifest((sdk / "metadata" / "toolchains.json").read_text(encoding="utf-8"))
    assert tp.stamp_matches_pin(tp.parse_stamp(gnu_stamp), manifest, "linux-x86_64")
    assert not list(store.glob("llvm.tmp-*"))


def test_a_second_run_does_not_download_again(env, installs):
    sdk, store = env
    _install_gnu(sdk, store)
    _phase(sdk)
    log, _ = _phase(sdk)
    assert installs["n"] == 1 and log.warnings == []


def test_no_gnu_store_refuses_before_any_download(env, installs):
    sdk, _store_dir = env
    log, _ = _phase(sdk)
    assert installs["n"] == 0
    assert [c for c, _ in log.warnings] == ["llvm-install"]
    assert "llvm-install" in bootstrap_cmd.WORKSPACE_BLOCKING


def test_no_llvm_row_for_this_host_refuses(env, installs):
    sdk, store = env
    (sdk / "metadata" / "toolchains.json").write_text(_manifest_text(llvm_row=False), encoding="utf-8")
    _install_gnu(sdk, store)
    log, _ = _phase(sdk)
    assert installs["n"] == 0
    assert log.warnings[0][0] == "llvm-install" and "0 llvm-toolchain rows" in log.warnings[0][1]


def test_interrupted_wreckage_is_reclaimed(env, installs):
    sdk, store = env
    _install_gnu(sdk, store)
    (store / "llvm.tmp-999" / "llvm").mkdir(parents=True)
    (store / "llvm.tmp-dl-abc").mkdir()
    _phase(sdk)
    assert not list(store.glob("llvm.tmp-*"))
    assert (store / "gnu").is_dir()  # nothing else touched


def test_the_disk_preflight_refuses_with_the_number(env, installs, monkeypatch):
    sdk, store = env
    _install_gnu(sdk, store)
    monkeypatch.setattr(bootstrap_cmd, "_free_disk_bytes", lambda root: 1)
    log, _ = _phase(sdk)
    assert installs["n"] == 0
    assert "measured" in log.warnings[0][1] and "only 0.00 GiB free" in log.warnings[0][1]


def test_a_hash_mismatch_is_reported_and_nothing_is_stamped(env, installs, monkeypatch):
    sdk, store = env
    _install_gnu(sdk, store)
    from tan.commands import bootstrap_toolchain_pin

    monkeypatch.setattr(bootstrap_toolchain_pin, "fetch_sum_text", lambda url: (None, "offline"))
    installs["outcomes"].append(fetch.FetchOutcome("mismatch", "bad hash", got_sha256="d" * 64))
    log, _ = _phase(sdk)
    assert installs["n"] == 1  # never retried
    assert log.warnings[0][0] == "toolchain-pin-mismatch"
    assert "the LLVM toolchain" in log.warnings[0][1]
    assert not (store / llvm.LLVM_STAMP_FILENAME).exists() and not (store / "llvm").exists()


def test_a_failed_probe_is_not_placed_or_stamped(env, installs, monkeypatch):
    sdk, store = env
    _install_gnu(sdk, store)
    monkeypatch.setattr(bootstrap_llvm, "probe_status", lambda argv, *a, **kw: (False, None))
    log, _ = _phase(sdk)
    assert [c for c, _ in log.warnings] == ["llvm-install"]
    assert not (store / "llvm").exists() and not (store / llvm.LLVM_STAMP_FILENAME).exists()


def test_a_stale_tree_is_replaced(env, installs):
    sdk, store = env
    _install_gnu(sdk, store)
    (store / "llvm" / "old").mkdir(parents=True)
    log, _ = _phase(sdk)
    assert log.warnings == []
    assert not (store / "llvm" / "old").exists() and (store / "llvm" / "bin" / "clang").is_file()


def test_an_unverified_tree_under_an_adopted_root_is_never_replaced(env, installs, monkeypatch, tmp_path):
    sdk, _ = env
    root = tmp_path / "adopted"
    monkeypatch.setenv("ALP_TOOLCHAIN_ROOT", str(root))
    store = root / tp.store_dir_name("1.0.1")
    _install_gnu(sdk, store)
    (store / "llvm" / "mine").mkdir(parents=True)
    log, _ = _phase(sdk)
    assert installs["n"] == 0 and (store / "llvm" / "mine").is_dir()
    assert log.warnings[0][0] == "llvm-install"
    assert "Remove it yourself" in log.warnings[0][1] and "ALP_TOOLCHAIN_ROOT" in log.warnings[0][1]
    assert not list(store.glob(f"{llvm.LLVM_OLD_PREFIX}*"))  # never moved aside


def test_an_unstamped_complete_tree_under_an_adopted_root_is_refused_too(env, installs, monkeypatch, tmp_path):
    """The kill-between-swap-and-stamp shape: a full but unstamped `llvm/`.
    Tan-owned stores move it aside; an adopted root refuses with guidance."""
    sdk, _ = env
    root = tmp_path / "adopted2"
    monkeypatch.setenv("ALP_TOOLCHAIN_ROOT", str(root))
    store = root / tp.store_dir_name("1.0.1")
    _install_gnu(sdk, store)
    for rel in (llvm.clang_relpath(is_windows=False), llvm.lld_relpath(is_windows=False)):
        store.joinpath(*rel).parent.mkdir(parents=True, exist_ok=True)
        store.joinpath(*rel).write_text("x", encoding="utf-8")
    store.joinpath(llvm.LLVM_DIR, *llvm.CLANG_RUNTIMES_RELPATH).mkdir(parents=True)
    log, _ = _phase(sdk)
    assert installs["n"] == 0
    assert [c for c, _ in log.warnings] == ["llvm-install"] and "Remove it yourself" in log.warnings[0][1]
    assert (store / "llvm" / "bin" / "clang").is_file() and not (store / llvm.LLVM_STAMP_FILENAME).exists()


def test_dry_run_plans_the_download_and_writes_nothing(env, installs):
    sdk, store = env
    log, runner = _phase(sdk, dry_run=True)
    assert installs["n"] == 0 and log.warnings == []
    assert any("toolchain_llvm_linux-x86_64.tar.xz" in " ".join(p) for p in runner.planned)
    assert not store.exists()


def test_dry_run_without_a_gnu_install_coming_says_it_would_refuse(env, installs):
    sdk, _store_dir = env
    log = bootstrap_cmd.Log(json_mode=True)
    runner = bootstrap_cmd.Runner(json=True, dry_run=True)
    bootstrap_llvm.llvm_phase(log, runner, str(sdk), is_windows=False, gnu_planned=False)
    assert runner.planned == [] and log.warnings == []


def test_a_run_holding_the_lock_is_never_swept_or_raced(env, installs):
    """Concurrency: a second run must not delete the first run's live
    `llvm.tmp-*` dirs, nor install over it."""
    from tan.core.file_lock import exclusive_lock

    sdk, store = env
    _install_gnu(sdk, store)
    live = store / "llvm.tmp-12345" / "llvm"
    live.mkdir(parents=True)
    with exclusive_lock(store / llvm.LLVM_LOCK_FILENAME) as held:
        assert held
        log, _ = _phase(sdk)
    assert installs["n"] == 0 and live.is_dir()
    assert log.warnings[0][0] == "llvm-install" and "another tan bootstrap" in log.warnings[0][1]
    _phase(sdk)  # lock released: the leftover is now provably dead and swept
    assert not live.exists() and (store / "llvm" / "bin" / "clang").is_file()


def test_a_tree_whose_bytes_differ_from_the_measurement_is_not_stamped(env, installs):
    sdk, store = env
    (sdk / "metadata" / "toolchains.json").write_text(_manifest_text(footprint=999), encoding="utf-8")
    _install_gnu(sdk, store)
    log, _ = _phase(sdk)
    assert [c for c, _ in log.warnings] == ["llvm-install"]
    assert "999" in log.warnings[0][1] and "2 bytes" in log.warnings[0][1]
    assert not (store / "llvm").exists() and not (store / llvm.LLVM_STAMP_FILENAME).exists()


def test_no_figure_skips_the_size_check(env, installs):
    sdk, store = env
    (sdk / "metadata" / "toolchains.json").write_text(_manifest_text(footprint=None), encoding="utf-8")
    _install_gnu(sdk, store)
    log, _ = _phase(sdk)
    assert log.warnings == [] and bootstrap_llvm.read_llvm_stamp(store) is not None


def test_a_kill_between_swap_and_stamp_is_recovered_next_run(env, installs, monkeypatch):
    """The new tree is in place but unstamped, the old one waits aside: the
    next run sweeps the aside dir and replaces the unstamped tree."""
    sdk, store = env
    _install_gnu(sdk, store)
    (store / "llvm" / "old").mkdir(parents=True)

    kill = {"on": True}
    real_write = bootstrap_llvm.atomic_write_text

    def maybe_killed(path, text):
        if kill["on"]:
            raise OSError("simulated kill before the stamp")
        real_write(path, text)

    monkeypatch.setattr(bootstrap_llvm, "atomic_write_text", maybe_killed)
    log, _ = _phase(sdk)
    assert [c for c, _ in log.warnings] == ["llvm-install"]
    assert (store / "llvm" / "bin" / "clang").is_file() and not (store / llvm.LLVM_STAMP_FILENAME).exists()
    assert list(store.glob(f"{llvm.LLVM_OLD_PREFIX}*"))  # old tree kept until a stamp lands
    kill["on"] = False
    log, _ = _phase(sdk)
    assert log.warnings == []
    assert bootstrap_llvm.read_llvm_stamp(store) is not None
    assert not list(store.glob("llvm.tmp-*")) and not (store / "llvm" / "old").exists()


def test_an_old_stamp_is_removed_before_the_new_tree_moves_in(env, installs, monkeypatch):
    """No crash point may leave a stamp over a tree it did not probe."""
    sdk, store = env
    _install_gnu(sdk, store)
    _phase(sdk)
    (store / "llvm" / "bin" / "ld.lld").unlink()  # broken: not "installed" any more
    seen = []
    real = fetch._rename_with_retry

    def spy(src, dst):
        seen.append((store / llvm.LLVM_STAMP_FILENAME).exists())
        real(src, dst)

    monkeypatch.setattr(fetch, "_rename_with_retry", spy)
    log, _ = _phase(sdk)
    assert log.warnings == [] and seen == [False, False]


def test_a_missing_ld_lld_or_runtimes_is_not_installed(env, installs):
    sdk, store = env
    _install_gnu(sdk, store)
    _phase(sdk)
    import shutil as _sh

    _sh.rmtree(store / "llvm" / "lib" / "clang-runtimes")
    _phase(sdk)
    assert installs["n"] == 2 and (store / "llvm" / "lib" / "clang-runtimes").is_dir()


def test_a_gnu_store_replacement_reports_the_llvm_removal(tmp_path, monkeypatch):
    """A GNU repair or pin rotation replaces the whole store; an LLVM install
    in it goes too, and the run says so (text + an info issue)."""
    manifest = tp.parse_toolchain_manifest(_manifest_text())
    store = tmp_path / "store"
    (store / "llvm" / "bin").mkdir(parents=True)
    fresh = tmp_path / "fresh"
    gcc = fresh.joinpath(*tp.gcc_binary_relpath(is_windows=False))
    gcc.parent.mkdir(parents=True)
    gcc.write_text("gcc", encoding="utf-8")
    (fresh / "sdk_version").write_text("1.0.1\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap_cmd, "probe_status", lambda argv, *a, **kw: (True, "gcc 14\n"))
    log = bootstrap_cmd.Log(json_mode=True)
    bootstrap_cmd._finish_toolchain_install(
        log, manifest, fresh, store, host_key="linux-x86_64", root_adopted=False, is_windows=False
    )
    assert not (store / "llvm").exists() and (store / tp.STAMP_FILENAME).is_file()
    issues = log.take_issues(escalate_blocking=True)
    assert [(i.code, i.severity) for i in issues] == [("bootstrap.llvm-removed", "info")]
    assert "--toolchain llvm" in issues[0].message
    assert "llvm-removed" not in bootstrap_cmd.WORKSPACE_BLOCKING


def test_an_unreadable_extracted_tree_is_an_llvm_install_failure(env, installs, monkeypatch):
    sdk, store = env
    _install_gnu(sdk, store)

    real_lstat = os.lstat
    inside = f"{llvm.LLVM_TMP_PREFIX}{os.getpid()}{os.sep}{llvm.LLVM_DIR}{os.sep}"

    def denied(path, *a, **kw):
        if inside in os.fspath(path):  # only the extracted tree content_bytes walks
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_lstat(path, *a, **kw)

    monkeypatch.setattr(bootstrap_llvm.os, "lstat", denied)
    log, _ = _phase(sdk)
    monkeypatch.setattr(bootstrap_llvm.os, "lstat", real_lstat)
    assert [c for c, _ in log.warnings] == ["llvm-install"]
    assert "cannot read the extracted tree" in log.warnings[0][1]
    assert not (store / "llvm").exists() and not (store / llvm.LLVM_STAMP_FILENAME).exists()


def test_a_walk_error_is_not_silently_skipped(tmp_path, monkeypatch):
    def walk_fails(top, onerror=None, **kw):
        onerror(OSError(13, "Permission denied", str(top)))
        return iter(())

    monkeypatch.setattr(bootstrap_llvm.os, "walk", walk_fails)
    with pytest.raises(OSError):
        bootstrap_llvm.content_bytes(tmp_path)


def test_a_gnu_store_replacement_waits_for_a_running_llvm_install(tmp_path, monkeypatch):
    """A GNU repair must not delete the store under a live LLVM install."""
    from tan.core.file_lock import exclusive_lock

    manifest = tp.parse_toolchain_manifest(_manifest_text())
    store = tmp_path / "store"
    (store / "llvm" / "bin").mkdir(parents=True)
    fresh = tmp_path / "fresh"
    gcc = fresh.joinpath(*tp.gcc_binary_relpath(is_windows=False))
    gcc.parent.mkdir(parents=True)
    gcc.write_text("gcc", encoding="utf-8")
    (fresh / "sdk_version").write_text("1.0.1\n", encoding="utf-8")
    monkeypatch.setattr(bootstrap_cmd, "probe_status", lambda argv, *a, **kw: (True, "gcc 14\n"))
    log = bootstrap_cmd.Log(json_mode=True)
    with exclusive_lock(store / llvm.LLVM_LOCK_FILENAME) as held:
        assert held
        bootstrap_cmd._finish_toolchain_install(
            log, manifest, fresh, store, host_key="linux-x86_64", root_adopted=False, is_windows=False
        )
    assert (store / "llvm" / "bin").is_dir() and fresh.is_dir()
    assert [c for c, _ in log.warnings] == ["toolchain-install"]
    assert "installing the LLVM toolchain" in log.warnings[0][1]


def test_the_aside_dir_is_unique_and_swept(env, installs, monkeypatch):
    sdk, store = env
    _install_gnu(sdk, store)
    (store / "llvm").mkdir()
    names = []
    real = fetch._rename_with_retry

    def spy(src, dst):
        names.append(Path(dst).name)
        real(src, dst)

    monkeypatch.setattr(fetch, "_rename_with_retry", spy)
    _phase(sdk)
    aside = names[0]
    assert aside.startswith(f"{llvm.LLVM_OLD_PREFIX}{os.getpid()}-") and len(aside) > len(llvm.LLVM_OLD_PREFIX) + 8
    assert Path(store / aside).match(llvm.wreckage_glob_pattern())
    assert not (store / aside).exists()


def test_the_cli_documents_the_flag():
    from typer.testing import CliRunner

    from tan.cli import app

    result = CliRunner().invoke(app, ["bootstrap", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "--toolchain" in result.output and "llvm" in result.output
