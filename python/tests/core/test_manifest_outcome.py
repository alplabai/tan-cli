# SPDX-License-Identifier: Apache-2.0
"""`tan.core.manifest_outcome` (tan-cli#1664): a failed system-manifest write
fails the build."""
from tan.core.manifest_outcome import (
    MANIFEST_WRITE_FAILED,
    fold_manifest_outcome,
    manifest_write_issue,
)
from tan.envelope import Issue
from tan.exit_codes import ExitCode


def test_a_written_manifest_changes_nothing():
    issues = [Issue("build.missing-tool", "warning", "w")]
    assert fold_manifest_outcome(ExitCode.SUCCESS, issues, None) == ExitCode.SUCCESS
    assert [i.code for i in issues] == ["build.missing-tool"]


def test_an_unwritten_manifest_fails_a_successful_build_and_leads_the_issues():
    issues = [Issue("build.missing-tool", "warning", "w")]
    assert fold_manifest_outcome(ExitCode.SUCCESS, issues, "why") == ExitCode.RUNTIME_FAILURE
    assert [i.code for i in issues] == [MANIFEST_WRITE_FAILED, "build.missing-tool"]
    assert issues[0].severity == "error"
    assert "why" in issues[0].message


def test_an_already_failed_build_keeps_its_exit_code_and_its_first_issue():
    issues = [Issue("build.slice-failed", "error", "s")]
    assert fold_manifest_outcome(ExitCode.RUNTIME_FAILURE, issues, "why") == ExitCode.RUNTIME_FAILURE
    assert [i.code for i in issues] == ["build.slice-failed", MANIFEST_WRITE_FAILED]


def test_the_issue_is_an_error_naming_the_file():
    issue = manifest_write_issue("no alp-sdk checkout resolved")
    assert issue.code == "build.manifest-write-failed"
    assert issue.severity == "error"
    assert issue.message.startswith("system-manifest.yaml was not written")
