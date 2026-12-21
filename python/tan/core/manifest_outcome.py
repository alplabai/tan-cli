# SPDX-License-Identifier: Apache-2.0
"""How a dispatching build's post-build `system-manifest.yaml` write folds into
its result (tan-cli#1664).

`tan flash`, `tan size` and `tan image` read `system-manifest.yaml`, so a build
that ran its slices but could not write the manifest has not produced what the
next step needs. That build fails: `build.manifest-write-failed` is an error,
and an otherwise successful exit becomes `RUNTIME_FAILURE` (1), the code every
other post-dispatch build failure (`build.slice-failed`, `build.nothing-built`)
already uses. Pure: no IO.
"""

from __future__ import annotations

from tan.envelope import Issue
from tan.exit_codes import ExitCode

#: Registered in `contract/issue-codes.json`.
MANIFEST_WRITE_FAILED = "build.manifest-write-failed"


def manifest_write_issue(reason: str) -> Issue:
    """The error that names why `system-manifest.yaml` was not written."""
    return Issue(
        MANIFEST_WRITE_FAILED,
        "error",
        f"system-manifest.yaml was not written — {reason}",
    )


def fold_manifest_outcome(
    exit_code: ExitCode, issues: list[Issue], reason: str | None
) -> ExitCode:
    """Fold a failed manifest write (`reason`, `None` on success) into the
    build's `exit_code` and `issues`; returns the new exit code.

    A build that already failed keeps its own exit code, and the manifest
    error goes after the issues that explain that failure. On a build that
    would otherwise have succeeded the manifest error is the reason it did
    not, so it goes first."""
    if reason is None:
        return exit_code
    issue = manifest_write_issue(reason)
    if exit_code == ExitCode.SUCCESS:
        issues.insert(0, issue)
        return ExitCode.RUNTIME_FAILURE
    issues.append(issue)
    return exit_code
