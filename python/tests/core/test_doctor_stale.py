# SPDX-License-Identifier: Apache-2.0
"""`tan doctor`'s stale-install verdict (`tan.core.doctor_stale`)."""
import json

import pytest

from tan.commands import doctor_cmd
from tan.core import doctor_stale as ds

SHA_A = "a" * 40
SHA_B = "b" * 40


def _vcs(rev="dev", commit=SHA_A):
    return ds.read_install_origin(
        json.dumps(
            {
                "url": "https://github.com/alplabai/tan-cli.git",
                "subdirectory": "python",
                "vcs_info": {"vcs": "git", "commit_id": commit, "requested_revision": rev},
            }
        )
    )


def test_no_provenance_is_no_verdict():
    assert ds.read_install_origin(None) is None
    assert ds.read_install_origin("not json") is None
    assert ds.read_install_origin('{"url": "https://x/tan.whl", "archive_info": {}}') is None
    assert ds.stale_verdict("0.7.0", None) is None


def test_vcs_install_behind_the_branch_tip_warns_with_reinstall_command():
    v = ds.stale_verdict("0.7.0", _vcs(), remote_commit=SHA_B)
    assert v is not None
    assert "aaaaaaaa" in v.detail and "bbbbbbbb" in v.detail and "dev" in v.detail
    assert v.fix == (
        'pipx install --force "git+https://github.com/alplabai/tan-cli.git@dev#subdirectory=python"'
    )


def test_vcs_install_at_the_tip_or_unreachable_remote_is_quiet():
    assert ds.stale_verdict("0.7.0", _vcs(), remote_commit=SHA_A) is None
    assert ds.stale_verdict("0.7.0", _vcs(), remote_commit=None) is None


def test_remote_head_never_asks_for_a_pinned_sha_or_without_git():
    assert ds.remote_head(_vcs(rev=SHA_A), "/usr/bin/git") is None
    assert ds.remote_head(_vcs(), None) is None


def test_remote_head_parses_ls_remote(monkeypatch):
    seen = {}

    def fake_probe(argv, timeout):
        seen["argv"], seen["timeout"] = argv, timeout
        return f"{SHA_B}\trefs/heads/dev\n"

    monkeypatch.setattr(ds, "probe", fake_probe)
    assert ds.remote_head(_vcs(), "/usr/bin/git") == SHA_B
    assert seen["argv"][-1] == "refs/heads/dev"
    assert seen["timeout"] == ds.LS_REMOTE_TIMEOUT_S
    monkeypatch.setattr(ds, "probe", lambda argv, timeout: None)
    assert ds.remote_head(_vcs(), "/usr/bin/git") is None


def test_path_install_compares_source_version(tmp_path):
    (tmp_path / "python" / "tan").mkdir(parents=True)
    (tmp_path / "python" / "tan" / "version.py").write_text('# c\nTAN_VERSION = "0.8.0"\n')
    origin = ds.read_install_origin(json.dumps({"url": tmp_path.as_uri(), "dir_info": {}}))
    assert origin is not None and origin.kind == "path"
    src = ds.source_version(origin)
    assert src == "0.8.0"
    v = ds.stale_verdict("0.7.0", origin, source_ver=src)
    assert v is not None and "0.8.0" in v.detail
    assert ds.stale_verdict("0.8.0", origin, source_ver=src) is None
    assert ds.stale_verdict("0.7.0", origin, source_ver=None) is None


def test_check_is_warn_when_behind_and_pass_otherwise():
    behind = ds.stale_verdict("0.7.0", _vcs(), remote_commit=SHA_B)
    c = doctor_cmd.tan_install_check(behind, "0.7.0")
    assert (c.name, c.status, c.scope) == ("tanInstall", "warn", "host")
    assert c.fix == behind.fix
    ok = doctor_cmd.tan_install_check(None, "0.7.0")
    assert ok.status == "pass"
    # warn -> issue under the registered code; pass raises none
    codes = [i.code for i in doctor_cmd.checks_to_issues([c, ok])]
    assert codes == ["doctor.tan-install"]


def _checkout(tmp_path, head):
    git = tmp_path / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text(head + "\n", encoding="utf-8")
    return git


def _module(parent):
    core = parent / "tan" / "core"
    core.mkdir(parents=True)
    return str(core / "doctor_stale.py")


def _direct_url(commit):
    return json.dumps({"url": "https://github.com/alplabai/tan-cli.git",
                       "vcs_info": {"vcs": "git", "commit_id": commit}})


def test_two_commits_of_a_development_build_can_be_told_apart(tmp_path, monkeypatch):
    """tan-cli#1735."""
    # An older install from git in the same environment is not the running code.
    monkeypatch.setattr(ds, "installed_direct_url_text", lambda: _direct_url("c" * 40))
    git = _checkout(tmp_path, "ref: refs/heads/fix/x")
    module = _module(tmp_path / "python")
    (tmp_path / "python" / "pyproject.toml").write_text("", encoding="utf-8")
    branch = git / "refs" / "heads" / "fix" / "x"
    branch.parent.mkdir(parents=True)
    for sha in (SHA_A, SHA_B):
        branch.write_text(sha + "\n", encoding="utf-8")
        assert ds.development_commit("0.9.0-rc5.dev0", module) == sha
    assert ds.development_commit("0.9.0-rc5", module) is None  # a release shows no commit


@pytest.mark.parametrize("folder", ["vendor", "python", ".venv/Lib/site-packages"])
def test_the_commit_of_another_repository_is_never_shown(tmp_path, monkeypatch, folder):
    monkeypatch.setattr(ds, "installed_direct_url_text", lambda: None)
    _checkout(tmp_path, SHA_A)
    assert ds.development_commit("0.9.0-rc5.dev0", _module(tmp_path / folder)) is None
    assert ds.development_commit("0.9.0-rc5.dev0", "/doctor_stale.py") is None


def test_the_commit_of_a_detached_a_packed_and_a_worktree_checkout(tmp_path):
    assert not _checkout(tmp_path / "d", SHA_A).is_file()
    assert ds.checkout_commit(tmp_path / "d") == SHA_A
    git = _checkout(tmp_path / "p", "ref: refs/heads/dev")
    (git / "packed-refs").write_text(
        f"# pack-refs with: peeled\n{SHA_A} refs/heads/other\n{SHA_B} refs/heads/dev\n",
        encoding="utf-8")
    assert ds.checkout_commit(tmp_path / "p") == SHA_B
    own = git / "worktrees" / "w"
    own.mkdir(parents=True)
    (own / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
    (own / "commondir").write_text("../..\n", encoding="utf-8")
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / ".git").write_text(f"gitdir: {own}\n", encoding="utf-8")
    assert ds.checkout_commit(tmp_path / "w") == SHA_A


def test_no_commit_is_not_an_error(tmp_path):
    assert ds.checkout_commit(tmp_path) is None
    _checkout(tmp_path / "gone", "ref: refs/heads/gone")
    assert ds.checkout_commit(tmp_path / "gone") is None


def test_an_install_from_git_names_the_commit_it_was_built_from(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "installed_direct_url_text", lambda: _direct_url(SHA_A))
    assert ds.development_commit("0.9.0-rc5.dev0", _module(tmp_path / "site-packages")) == SHA_A


def test_doctor_shows_the_commit_of_a_development_build(monkeypatch):
    monkeypatch.setattr(doctor_cmd, "running_tan_verdict", lambda *_a: None)
    monkeypatch.setattr(doctor_cmd, "development_commit", lambda _v: SHA_A)
    assert doctor_cmd._tan_install_check().detail.endswith(f"(commit {SHA_A[:12]})")
    monkeypatch.setattr(doctor_cmd, "development_commit", lambda _v: None)
    assert "commit" not in doctor_cmd._tan_install_check().detail
