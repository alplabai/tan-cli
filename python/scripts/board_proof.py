#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Store the result of the board repeat test for a commit, and refuse a tag without it (tan-cli#1693).

The proof is a GitHub commit status, `board-repeat-test/linux` or `board-repeat-test/windows`. GitHub
stores a status for one full commit ID, so a proof cannot count for another commit.

* `post` reads the private `results.json` of a test and writes the status. Only the numbers of runs, the
  J-Link version, the tan version and the commit leave the computer.
* `check` reads the statuses of the tagged commit. The `verify-version` job of `release.yml` runs it before
  anything is built. It uses only the standard library and the `gh` program.

It stops mistakes, not intent: whoever may write to the repository can also set a status by hand.
docs/release-contract.md has the rules."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_release_notes import REPO, slice_changelog_section  # noqa: E402

SYSTEMS = ("Linux", "Windows")
#: The one exception. As a line of its own in the CHANGELOG.md section of a pre-release, it allows the tag
#: without a result for Windows. The maintainer must approve it first (docs/release-contract.md).
NOT_ON_WINDOWS = "Board repeat test: not run on Windows for this pre-release."

#: The runs that a pass needs, the same as in board_repeat_test.py. `check` must run without tan.
RUNS = (300, 50, 20)

_TAG = re.compile(r"v(\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?)", re.ASCII)
_COMMIT = re.compile(r"[0-9a-f]{40}")
_COMMENT = re.compile(
    rf"https://github\.com/{re.escape(REPO)}/(?:issues|pull)/\d{{1,9}}#issuecomment-\d{{1,15}}", re.ASCII)
_VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]{1,20})?"
#: What `post` writes. Anybody with write access can store another text, which counts for nothing.
_DESCRIPTION = re.compile(
    r"(\d{1,6})/(\d{1,6})/(\d{1,6}) runs, J-Link (V\d{1,3}\.\d{1,3}[a-z]?), "
    rf"tan ({_VERSION})", re.ASCII)
_PAGE, _MAX_PAGES = 100, 50
AGAIN = ("Nothing was published by this check. If the tag is already pushed, it does not have to move for a "
         "missing result: post the result, wait until its release run has ended, and run the failed jobs of "
         "that run again (`gh run rerun <run ID> --failed`).")


class Refused(Exception):
    """One sentence with what is wrong, one with what to do."""


def context(system: str) -> str:
    return f"board-repeat-test/{system.lower()}"


def _gh_error(stderr: str) -> Refused:
    found = re.search(r"HTTP (\d{3})", stderr, re.ASCII)
    status = f"HTTP {found[1]}" if found else "no HTTP status"
    if (found and (found[1] == "429" or found[1] >= "500")) or "rate limit" in stderr.lower():
        return Refused(f"GitHub did not answer the request ({status}). Wait a few minutes and run the "
                       "command again.")
    return Refused(
        f"GitHub refused the request ({status}). Check that the commit is pushed, and that the login may "
        "use the repository: on your computer `gh auth status` shows it, and in release.yml the job verify-version "
        "needs `statuses: read` and GH_TOKEN. Then run the command again.")


def gh(*args: str) -> str:
    """The output of `gh api`. Its own error text is not shown: it can quote the answer of a server."""
    try:
        done = subprocess.run(["gh", "api", *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", stdin=subprocess.DEVNULL, timeout=60)
    except FileNotFoundError:
        raise Refused("The program `gh` (GitHub CLI) was not found. Install it, sign in with `gh auth "
                      "login` and run the command again.") from None
    except (OSError, subprocess.TimeoutExpired):
        raise Refused("GitHub did not answer. Run the command again.") from None
    if done.returncode != 0:
        raise _gh_error(done.stderr)
    return done.stdout


# ── check ───────────────────────────────────────────────────────────────────


def newest_statuses(commit: str) -> dict[str, dict[str, Any]]:
    """The newest status of each system. An answer that is not understood is an error, never "no result"."""
    unknown = Refused("The commit statuses that GitHub sent cannot be read. Run the check again, and correct "
                      "python/scripts/board_proof.py if the result is the same.")
    newest: dict[str, dict[str, Any]] = {}
    for page in range(1, _MAX_PAGES + 1):
        try:
            rows = json.loads(gh(f"repos/{REPO}/commits/{commit}/statuses?per_page={_PAGE}&page={page}"))
        except ValueError:
            raise unknown from None
        if not isinstance(rows, list):
            raise unknown
        for row in rows:
            if not (isinstance(row, dict) and type(row.get("id")) is int
                    and isinstance(row.get("context"), str) and isinstance(row.get("state"), str)):
                raise unknown
            old = newest.get(row["context"])
            if old is None or row["id"] > old["id"]:
                newest[row["context"]] = row
        if len(rows) < _PAGE:
            return {s: newest[context(s)] for s in SYSTEMS if context(s) in newest}
    raise unknown


def says_not_on_windows(changelog: str, version: str) -> bool:
    """The section of exactly this version has the line, where a reader of the page sees it."""
    try:
        section = slice_changelog_section(changelog, version)
    except SystemExit:  # no such section, or an empty one: the release notes refuse that themselves
        return False
    return NOT_ON_WINDOWS in re.sub(r"<!--.*?(?:-->|\Z)", "", section, flags=re.S).splitlines()


def usable(status: dict[str, Any], version: str) -> bool:
    """A pass that names a whole test of this version. One that somebody set by hand rarely does."""
    found = _DESCRIPTION.fullmatch(str(status.get("description")))
    return bool(status["state"] == "success" and found and found[5] == version
                and all(int(found[n]) >= least for n, least in enumerate(RUNS, 1)))


def _refusal(system: str, state: str | None, commit: str, may_except: bool) -> str:
    if state == "failure":
        return (f"The board repeat test failed on {system} for commit {commit}. Find the cause: a fault in "
                "tan needs a correction, a new test and a new tag, and after a fault of the bench run the "
                "test again and post its result.")
    what = "has no result" if state is None else "has no usable result"
    also = "" if not may_except else (
        " Or, only when the maintainer has approved it, put the line "
        f"\"{NOT_ON_WINDOWS}\" into the CHANGELOG.md section of this version; that is a new commit, "
        "which needs its own test on Linux and its own tag.")
    return (f"The board repeat test {what} on {system} for commit {commit}. Run it there on exactly this "
            f"commit and post it with `python python/scripts/board_proof.py post`.{also}")


def judge(version: str, commit: str, statuses: dict[str, dict[str, Any]], excepted: bool) -> list[str]:
    """Why this version must not be released from this commit. Empty: it may. `excepted`: its section of
    CHANGELOG.md has the line `NOT_ON_WINDOWS`."""
    refusals = []
    if excepted and "-" not in version:
        refusals.append(
            f"The CHANGELOG.md section of {version} has the line \"{NOT_ON_WINDOWS}\", which is only for a "
            "pre-release. Remove the line, and test and tag the new commit.")
    for system in SYSTEMS:
        state = statuses[system]["state"] if system in statuses else None
        pre_release = system == "Windows" and state is None and "-" in version
        good = state is not None and usable(statuses[system], version)
        if not good and not (pre_release and excepted):
            refusals.append(_refusal(system, state, commit, pre_release))
    return refusals


def page_line(statuses: dict[str, dict[str, Any]], excepted: bool) -> str:
    """The line for the release page, after `judge`. All of it was written here or has the known form."""
    said = []
    for system in SYSTEMS:
        if system not in statuses:
            said.append(f"{system}: not run on a real board for this pre-release.")
            continue
        status = statuses[system]
        found = _DESCRIPTION.fullmatch(str(status.get("description")))
        assert found  # `usable`
        link = _COMMENT.fullmatch(str(status.get("target_url")))
        text = f"{system}: [passed]({link[0]})" if link else f"{system}: passed"
        said.append(f"{text} ({found[1]} connections, {found[2]} RAM runs and {found[3]} flashes with J-Link "
                    f"{found[4]}).")
    if excepted and "Windows" in statuses:  # the page also shows the line of the changelog
        said.append("The changelog was written before the test on Windows.")
    return f"Board repeat test on this commit. {' '.join(said)}"


def check(args: argparse.Namespace) -> int:
    tag, commit = _TAG.fullmatch(args.tag), _COMMIT.fullmatch(args.commit)
    if not tag or not commit:
        raise Refused("The tag must be v<major>.<minor>.<patch>[-<pre>] and the commit a full ID of 40 "
                      "characters. Correct the command and run it again.")
    try:
        changelog = args.changelog.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Refused("CHANGELOG.md cannot be read. Run the check in a full checkout of the "
                      "commit.") from None
    statuses = newest_statuses(commit[0])
    excepted = says_not_on_windows(changelog, tag[1])
    if refusals := judge(tag[1], commit[0], statuses, excepted):
        raise Refused("\n".join(refusals))
    line = page_line(statuses, excepted)
    print(line)
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"line={line}\n")
    return 0


# ── post ────────────────────────────────────────────────────────────────────


def _version_at(commit: str) -> str:
    """`TAN_VERSION` of that commit in this checkout."""
    try:
        done = subprocess.run(
            ["git", "-C", str(REPOSITORY), "show", f"{commit}:python/tan/version.py"], capture_output=True,
            text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        done = None
    found = re.findall(r'^TAN_VERSION\s*=\s*"([^"]+)"', done.stdout, re.M) if done else []
    if done is None or done.returncode != 0 or len(found) != 1:
        raise Refused(f"This checkout does not have the tested commit {commit}. Run `git fetch` and then "
                      "this command again.")
    return found[0]


def _held_other_core(report: Any) -> bool:
    """Each counted flash says so. `None`, the rule does not apply, counts only for a known module that has no
    Ensemble E8. A record without the field is of an older script."""
    exempt = re.fullmatch(r"E1M-(?!AEN8)[A-Z0-9-]+", str(report.som)) is not None
    return all("otherCoreTested" in run and (
        run["otherCoreTested"] is True or exempt and run["otherCoreTested"] is None) for run in report.of("flash"))


def proof(results: Path) -> tuple[str, str, str, str]:
    """`(commit, context, state, description)`. It takes nothing on trust that it can calculate again."""
    sys.path.insert(0, str(REPOSITORY / "python"))
    import board_repeat_test as brt  # noqa: PLC0415 -- `check` must run without tan

    broken = Refused("results.json is not the complete record of a board repeat test. Give the folder that "
                     "the test wrote, unchanged.")
    try:
        body = json.loads((results / "results.json").read_text(encoding="utf-8"))
        if type(body["schemaVersion"]) is not int or body["schemaVersion"] != 1:
            raise broken
        report = brt.Report(**{name: body[name] for name in brt.Report.__dataclass_fields__})
        code, _reasons = brt.verdict(report)
        same = (body["exitCode"], body["fullReleaseTest"], body["complete"]) == (
            code, brt.full_release_test(report), report.finished)
        done = "/".join(str(len(report.of(stage))) for stage in brt.STAGES)
        jlink = report.seen("jlink")
        source, system, version = map(str, (report.tan_source, report.system, report.tan_version))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise broken from None
    if not same or type(body["exitCode"]) is not int:
        raise Refused("The result in results.json does not fit the runs in it. Give the file that the test "
                      "wrote, unchanged, or run the test again.")
    if code not in (brt.EXIT_PASS, brt.EXIT_FAIL):
        raise Refused("This test is incomplete or was only a part, so it proves nothing for a release. Run "
                      "the full test, and post that.")
    if code == brt.EXIT_PASS and not _held_other_core(report):
        raise Refused("The flashes in results.json do not show that tan held the other Cortex-M55 and let it run "
                      "again. Run the test again with the script of the commit to release.")
    # A proven failure is refused too, and must not look like a pass that was lost.
    lost = "This test failed, and its result is not stored. " if code == brt.EXIT_FAIL else ""
    commit, name = brt.CLEAN_SOURCE.fullmatch(source), re.match(r"(Linux|Windows) ", system)
    if not commit:
        raise Refused(f"{lost}The test does not name one commit without local changes. Install tan from a "
                      "clean checkout of the commit to release and run the test of that checkout again.")
    if not name:
        raise Refused(f"{lost}The test does not say whether it ran on Linux or on Windows. Run it again "
                      "on one of them.")
    if version != _version_at(commit[1]):
        raise Refused(f"{lost}The tested tan has another version than commit {commit[1]}. Install tan from "
                      "that commit and run the test again.")
    if brt.script_differs(commit[1]) is not False:
        raise Refused(f"{lost}The board repeat test in this checkout is not the one of commit {commit[1]}. "
                      "Check out that commit and run this command again.")
    state = "success" if code == brt.EXIT_PASS else "failure"
    # A failed test can lack a J-Link version, or have two.
    known = f"J-Link {jlink[0]}" if len(jlink) == 1 else "J-Link not known"
    description = f"{done} runs, {known}, tan {version}"
    if not _DESCRIPTION.fullmatch(description):
        if state == "success":
            raise broken
        description = f"{done} runs"
    return commit[1], context(name[1]), state, description


def post(args: argparse.Namespace) -> int:
    if not _COMMENT.fullmatch(args.summary_url):
        raise Refused("--summary-url must be the link of a comment in this repository, for example "
                      f"https://github.com/{REPO}/issues/1#issuecomment-2. Post summary.md as a comment and "
                      "copy the link of that comment.")
    commit, name, state, description = proof(args.results)
    print(f"{name} for commit {commit}: {state}, {description}")
    if args.dry_run:
        print("Dry run: nothing was sent to GitHub.")
    else:
        gh("--method", "POST", f"repos/{REPO}/statuses/{commit}", "-f", f"state={state}", "-f",
           f"context={name}", "-f", f"description={description}", "-f", f"target_url={args.summary_url}")
        print("The result is stored on GitHub.")
    return 0 if state == "success" else 1


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Store and check the result of the board repeat test for a commit.",
        epilog="See docs/release-contract.md.", allow_abbrev=False)
    commands = p.add_subparsers(dest="command", required=True)
    one = commands.add_parser("post", allow_abbrev=False,
                              help="store the result of a test on the tested commit",
                              epilog="Exit code: 0 a pass, 1 a failed test or nothing stored.")
    one.add_argument("--results", type=Path, required=True, metavar="DIR",
                     help="the output folder of board_repeat_test.py")
    one.add_argument("--summary-url", required=True, metavar="URL", help="the comment that holds summary.md")
    one.add_argument("--dry-run", action="store_true", help="show what would be stored, and send nothing")
    one.set_defaults(run=post)
    two = commands.add_parser("check", allow_abbrev=False,
                              help="say whether a tag on a commit may be released",
                              epilog="Exit code: 0 it may, 1 it may not or that is not known.")
    two.add_argument("--tag", required=True, help="for example v0.9.0")
    two.add_argument("--commit", required=True, help="the full ID of the commit")
    two.add_argument("--changelog", type=Path, default=REPOSITORY / "CHANGELOG.md", help=argparse.SUPPRESS)
    two.add_argument("--github-output", type=Path, help=argparse.SUPPRESS)
    two.set_defaults(run=check)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.run(args)
    except Refused as why:
        lines = str(why).splitlines()
        if args.command == "check":
            lines.append(AGAIN)
        mark = "::error::" if getattr(args, "github_output", None) else ""
        for text in lines:
            print(f"{mark}{text}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
