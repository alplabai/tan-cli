# SPDX-License-Identifier: Apache-2.0
"""`python/scripts/board_proof.py` (tan-cli#1693): no release without a passed board repeat test on its
commit. `Hub` stands in for the GitHub API; no network, no board."""
from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


proof = _load("board_proof")
COMMIT, OTHER = "a" * 40, "b" * 40
URL = "https://github.com/alplabai/tan-cli/issues/12#issuecomment-345"
LINUX, WINDOWS = "board-repeat-test/linux", "board-repeat-test/windows"
LINE = "Board repeat test: not run on Windows for this pre-release."
GOOD = "300/50/20 runs, J-Link V10.16, tan 0.9.0"
PASSED = f"[passed]({URL}) (300 connections, 50 RAM runs and 20 flashes with J-Link V10.16)"
AGAIN = ("Nothing was published by this check. If the tag is already pushed, it does not have to move for a "
         "missing result: post the result, wait until its release run has ended, and run the failed jobs of "
         "that run again (`gh run rerun <run ID> --failed`).")
POST = "and post it with `python python/scripts/board_proof.py post`."


def _missing(system, what="has no result"):
    return (f"The board repeat test {what} on {system} for commit {COMMIT}. Run it there on exactly this "
            f"commit {POST}")


def _failed(system):
    return (f"The board repeat test failed on {system} for commit {COMMIT}. Find the cause: a fault in tan "
            "needs a correction, a new test and a new tag, and after a fault of the bench run the test again "
            "and post its result.")


EXCEPT = (f' Or, only when the maintainer has approved it, put the line "{LINE}" into the CHANGELOG.md section '
          "of this version; that is a new commit, which needs its own test on Linux and its own tag.")


class Hub:
    """The commit statuses on GitHub, as `gh api` shows them: the newest first, 100 on a page."""

    def __init__(self):
        self.stored, self.calls = {}, []

    def put(self, name, state, commit=COMMIT, description=GOOD, url=URL):
        rows = self.stored.setdefault(commit, [])
        rows.insert(0, {"id": len(rows) + 1, "context": name, "state": state,
                        "description": description, "target_url": url})

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "--method":
            fields = dict(a.split("=", 1) for a in args if "=" in a)
            self.put(fields["context"], fields["state"], args[2].rsplit("/", 1)[1], fields["description"],
                     fields["target_url"])
            return "{}"
        path, query = args[0].split("?")
        page = int(query.rsplit("=", 1)[1])
        assert path.startswith("repos/alplabai/tan-cli/commits/") and path.endswith("/statuses")
        return json.dumps(self.stored.get(path.split("/")[4], [])[100 * (page - 1):100 * page])


@pytest.fixture
def hub(monkeypatch):
    hub = Hub()
    monkeypatch.setattr(proof, "gh", hub)
    return hub


def _pass(hub, *names, version="0.9.0", **more):
    for name in names:
        hub.put(name, "success", **{"description": f"300/50/20 runs, J-Link V10.16, tan {version}", **more})


ONLY_PRE = (f'The CHANGELOG.md section of 0.9.0 has the line "{LINE}", which is only for a pre-release. Remove '
            "the line, and test and tag the new commit.")


def _check(tmp_path, capsys, version="0.9.0", text="- an entry", commit=COMMIT, others=""):
    changelog, output = tmp_path / "CHANGELOG.md", tmp_path / "output"
    changelog.write_text(f"# Changelog\n\n## [{version}] — 2026-12-30\n\n{text}\n\n{others}", encoding="utf-8")
    output.write_text("", encoding="utf-8")
    code = proof.main(["check", "--tag", f"v{version}", "--commit", commit, "--changelog", str(changelog),
                       "--github-output", str(output)])
    said = capsys.readouterr().err.splitlines()
    assert all(line.startswith("::error::") for line in said) and (code == 0) == (not said)
    written = output.read_text(encoding="utf-8")
    assert bool(written) == (code == 0)
    return code, [line.removeprefix("::error::") for line in said], written


# ── the table in docs/release-contract.md ───────────────────────────────────


@pytest.mark.parametrize("version,text", [
    ("0.9.0", "- an entry"), ("0.9.0", LINE), ("0.9.0-rc6", "- an entry"), ("0.9.0-rc6", LINE)])
@pytest.mark.parametrize("state,said", [
    (None, _missing("Linux")), ("failure", _failed("Linux")),
    ("pending", _missing("Linux", "has no usable result")), ("error", _missing("Linux", "has no usable result"))])
def test_no_tag_without_a_pass_on_linux(tmp_path, capsys, hub, version, text, state, said):
    _pass(hub, WINDOWS, version=version)
    if state:
        hub.put(LINUX, state)
    own = [ONLY_PRE] if (version, text) == ("0.9.0", LINE) else []
    assert _check(tmp_path, capsys, version, text) == (1, [*own, said, AGAIN], "")


@pytest.mark.parametrize("version,text,state,said", [
    ("0.9.0", "- an entry", None, _missing("Windows")),
    ("0.9.0", LINE, None, _missing("Windows")),  # no exception for a version without a `-`
    ("0.9.0", LINE, "failure", _failed("Windows")),
    ("0.9.0-rc6", "- an entry", None, _missing("Windows") + EXCEPT),
    ("0.9.0-rc6", LINE, "failure", _failed("Windows")),  # known to fail is not "not run"
    ("0.9.0-rc6", LINE, "pending", _missing("Windows", "has no usable result")),
    ("0.9.0-rc6", LINE, "error", _missing("Windows", "has no usable result")),
    ("0.9.0-rc6", LINE, "a new state", _missing("Windows", "has no usable result"))])
def test_no_tag_without_windows(tmp_path, capsys, hub, version, text, state, said):
    _pass(hub, LINUX, version=version)
    if state:
        hub.put(WINDOWS, state)
    own = [ONLY_PRE] if (version, text) == ("0.9.0", LINE) else []
    assert _check(tmp_path, capsys, version, text) == (1, [*own, said, AGAIN], "")


def test_nothing_was_tested(tmp_path, capsys, hub):
    assert _check(tmp_path, capsys) == (1, [_missing("Linux"), _missing("Windows"), AGAIN], "")


@pytest.mark.parametrize("version", ["0.9.0", "0.9.0-rc6"])
def test_a_pass_on_both(tmp_path, capsys, hub, version):
    _pass(hub, LINUX, WINDOWS, version=version)
    assert _check(tmp_path, capsys, version) == (
        0, [], f"line=Board repeat test on this commit. Linux: {PASSED}. Windows: {PASSED}.\n")


def test_the_line_in_a_version_without_a_hyphen_is_refused(tmp_path, capsys, hub):
    _pass(hub, LINUX, WINDOWS)
    assert _check(tmp_path, capsys, "0.9.0", LINE) == (1, [ONLY_PRE, AGAIN], "")


def test_a_pass_on_windows_after_the_line_was_written(tmp_path, capsys, hub):
    _pass(hub, LINUX, WINDOWS, version="0.9.0-rc6")
    assert _check(tmp_path, capsys, "0.9.0-rc6", LINE) == (
        0, [], f"line=Board repeat test on this commit. Linux: {PASSED}. Windows: {PASSED}. The changelog was "
        "written before the test on Windows.\n")


@pytest.mark.parametrize("name,system", [(LINUX, "Linux"), (WINDOWS, "Windows")])
@pytest.mark.parametrize("description", [
    None, "", "PASS", "**Buy now**", f"{GOOD}\nx=1", f"{GOOD} <b>", GOOD.replace("300", "٣٠٠"),
    GOOD.replace("300", "299"), GOOD.replace("/50/", "/49/"), GOOD.replace("/20 ", "/19 "),
    GOOD.replace("0.9.0", "0.9.0-rc6"), GOOD.replace("0.9.0", "0.8.0"), GOOD.replace("V10.16", "not known")])
@pytest.mark.parametrize("text", ["- an entry", LINE])
def test_a_success_without_a_whole_test_of_this_version_does_not_count(
        tmp_path, capsys, hub, name, system, description, text):
    """For example one that somebody set by hand."""
    version = "0.9.0" if text != LINE else "0.9.0-rc7"
    _pass(hub, LINUX, WINDOWS, version=version)
    _pass(hub, name, description=description)
    assert _check(tmp_path, capsys, version, text) == (
        1, [_missing(system, "has no usable result"), AGAIN], "")


def test_more_runs_than_needed_count(tmp_path, capsys, hub):
    _pass(hub, LINUX, WINDOWS, description="400/60/21 runs, J-Link V9.74, tan 0.9.0")
    assert "Linux: [passed]" in _check(tmp_path, capsys)[2]


def test_the_numbers_are_those_of_the_test_itself():
    brt = importlib.import_module("board_repeat_test")
    assert dict(zip(brt.STAGES, proof.RUNS, strict=True)) == brt.RELEASE_RUNS


def test_the_test_names_all_its_own_files():
    """`SCRIPT_FILES` has every module of python/scripts that the test imports."""
    names, todo = set(), ["board_repeat_test"]
    while todo:
        name = todo.pop()
        names.add(name)
        for node in ast.walk(ast.parse((SCRIPTS / f"{name}.py").read_text(encoding="utf-8"))):
            found = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) else [])
            todo += [n for n in found if n not in names and (SCRIPTS / f"{n}.py").is_file()]
    assert {f"python/scripts/{n}.py" for n in names} == set(
        importlib.import_module("board_repeat_test").SCRIPT_FILES)


def test_a_pre_release_that_says_it_was_not_run_on_windows(tmp_path, capsys, hub):
    _pass(hub, LINUX, version="0.9.0-rc6")
    assert _check(tmp_path, capsys, "0.9.0-rc6", f"Text before.\n\n{LINE}\n\n### Fixed\n\n- an entry") == (
        0, [], f"line=Board repeat test on this commit. Linux: {PASSED}. Windows: not run on a real board for "
        "this pre-release.\n")


@pytest.mark.parametrize("text", [
    LINE[:-1], LINE.replace("this pre-release", "0.9.0-rc6"), LINE.lower(), f"We say: {LINE}", f"- {LINE}",
    f"{LINE} Or was it?", f"<!-- {LINE} -->", f"<!--\n{LINE}\n-->", f"<!--\n{LINE}\n"])
def test_only_the_exact_line_that_a_reader_sees_counts(tmp_path, capsys, hub, text):
    _pass(hub, LINUX, version="0.9.0-rc6")
    assert _check(tmp_path, capsys, "0.9.0-rc6", f"- an entry\n\n{text}")[0] == 1


@pytest.mark.parametrize("other", ["0.9.0-rc5", "0.9.0", "0.9.0-rc60"])
def test_the_line_of_another_version_does_not_count(tmp_path, capsys, hub, other):
    _pass(hub, LINUX, version="0.9.0-rc6")
    others = f"## [{other}] — 2026-12-26\n\n{LINE}\n"
    assert _check(tmp_path, capsys, "0.9.0-rc6", others=others)[0] == 1


# ── which status counts ─────────────────────────────────────────────────────


def test_a_proof_belongs_to_one_commit(tmp_path, capsys, hub):
    for name in (LINUX, WINDOWS):
        hub.put(name, "success", OTHER)
    assert _check(tmp_path, capsys)[1] == [_missing("Linux"), _missing("Windows"), AGAIN]


@pytest.mark.parametrize("states,code", [(("failure", "success"), 0), (("success", "failure"), 1)])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("between", [0, 150])
def test_the_newest_status_counts(tmp_path, capsys, hub, states, code, reverse, between):
    """Whatever the order of the answer, and also when it has more than one page."""
    hub.put(WINDOWS, "success")
    for state in states:
        hub.put(LINUX, state)
        for _ in range(between):
            hub.put("ci/other", "failure")
    if reverse:
        hub.stored[COMMIT].reverse()
    assert _check(tmp_path, capsys)[0] == code


@pytest.mark.parametrize("answer", ["", "{", "{}", "null", '["x"]', '[{"id": 1}]',
                                    '[{"id": "1", "context": "x", "state": "success"}]'])
def test_an_answer_that_cannot_be_read_is_a_refusal(tmp_path, capsys, monkeypatch, answer):
    monkeypatch.setattr(proof, "gh", lambda *_a: answer)
    assert _check(tmp_path, capsys)[:2] == (1, [
        "The commit statuses that GitHub sent cannot be read. Run the check again, and correct "
        "python/scripts/board_proof.py if the result is the same.", AGAIN])


def test_an_answer_without_an_end_is_a_refusal(tmp_path, capsys, monkeypatch):
    row = {"id": 1, "context": LINUX, "state": "success"}
    monkeypatch.setattr(proof, "gh", lambda *_a: json.dumps([row] * 100))
    assert _check(tmp_path, capsys)[0] == 1


HTTP = ("GitHub refused the request ({}). Check that the commit is pushed, and that the login may use the "
        "repository: on your computer `gh auth status` shows it, and in release.yml the job verify-version "
        "needs `statuses: read` and GH_TOKEN. Then run the command again.")
LATER = "GitHub did not answer the request ({}). Wait a few minutes and run the command again."


@pytest.mark.parametrize("program,said", [
    ("import sys; sys.exit('gh: Not Found (HTTP 404)\\n::warning::x')", HTTP.format("HTTP 404")),
    ("import sys; sys.exit('gh: Bad credentials (HTTP 401)')", HTTP.format("HTTP 401")),
    ("import sys; sys.exit('gh: Resource not accessible by integration (HTTP 403)')", HTTP.format("HTTP 403")),
    ("import sys; print('[]'); sys.exit(1)", HTTP.format("no HTTP status")),
    ("import sys; sys.exit('gh: x (HTTP 500)')", LATER.format("HTTP 500")),
    ("import sys; sys.exit('gh: Bad Gateway (HTTP 502)')", LATER.format("HTTP 502")),
    ("import sys; sys.exit('gh: x (HTTP 429)')", LATER.format("HTTP 429")),
    ("import sys; sys.exit('gh: API rate limit exceeded for x (HTTP 403)')", LATER.format("HTTP 403")),
    ("import time; time.sleep(60)", "GitHub did not answer. Run the command again."),
    (None, "The program `gh` (GitHub CLI) was not found. Install it, sign in with `gh auth login` and run the "
           "command again.")])
def test_an_error_of_the_api_is_a_refusal(tmp_path, capsys, monkeypatch, program, said):
    real = proof.subprocess.run

    def run(argv, **kw):
        assert argv[:2] == ["gh", "api"]
        if program is None:
            raise FileNotFoundError
        return real([sys.executable, "-c", program], **{**kw, "timeout": 1 if "sleep" in program else 60})

    monkeypatch.setattr(proof.subprocess, "run", run)
    assert _check(tmp_path, capsys, "0.9.0-rc6", LINE)[:2] == (1, [said, AGAIN])


@pytest.mark.parametrize("tag,commit", [
    ("0.9.0", COMMIT), ("v0.9", COMMIT), ("v0.9.0\n", COMMIT), ("v0.9.0", "a" * 7), ("v0.9.0", "HEAD"),
    ("v0.9.0", f"{COMMIT}/../x")])
def test_a_wrong_tag_or_commit_asks_github_nothing(hub, capsys, tag, commit):
    assert proof.main(["check", "--tag", tag, "--commit", commit]) == 1 and hub.calls == []
    assert "::error::" not in capsys.readouterr().err  # by hand, without a workflow


# ── the line on the release page ────────────────────────────────────────────


@pytest.mark.parametrize("url", [
    None, "", "https://example.com/issues/1#issuecomment-2", "javascript:alert(1)",
    "https://github.com/alplabai/other/issues/1#issuecomment-2", "https://github.com/alplabai/tan-cli/issues/1",
    f"{URL})[x](https://example.com", f"{URL}\n::warning::x", f"http{URL[5:]}", URL + "٣"])
def test_a_foreign_link_is_not_shown(tmp_path, capsys, hub, url):
    _pass(hub, LINUX, url=url)
    _pass(hub, WINDOWS)
    assert _check(tmp_path, capsys)[2] == (
        f"line=Board repeat test on this commit. Linux: {PASSED.replace(f'[passed]({URL})', 'passed')}. "
        f"Windows: {PASSED}.\n")


def test_the_page_shows_the_line_before_the_assets(tmp_path, capsys):
    notes = _load("build_release_notes")
    (tmp_path / "c.md").write_text("## [0.9.0]\n\n- an entry\n", encoding="utf-8")
    (tmp_path / "floor").write_text("GLIBC_2.30", encoding="utf-8")
    argv = ["--changelog", str(tmp_path / "c.md"), "--version", "0.9.0", "--glibc-floor-file",
            str(tmp_path / "floor"), "--out", str(tmp_path / "out")]
    line = "Board repeat test on this commit. Linux: passed. Windows: passed."
    assert notes.main([*argv, "--board-test", line]) == 0
    assert (tmp_path / "out").read_text(encoding="utf-8").startswith(
        f"- an entry\n\n{line}\n\n## Release assets\n")
    assert "::warning::" not in capsys.readouterr().out
    # After the build a lost line stops nothing.
    for wrong in (["--board-test", ""], ["--board-test", " "], ["--board-test", "x"],
                  ["--board-test", f"{line}\nx"], []):
        assert notes.main([*argv, *wrong]) == 0
        assert capsys.readouterr().out.count("::warning::the result of the board repeat test did not reach") == 1
        assert (tmp_path / "out").read_text(encoding="utf-8").startswith(
            "- an entry\n\nBoard repeat test on this commit: the results are the commit statuses "
            "`board-repeat-test/linux` and `board-repeat-test/windows` of [the tagged commit]"
            "(https://github.com/alplabai/tan-cli/commits/v0.9.0).\n\n## Release assets\n")


# ── post ────────────────────────────────────────────────────────────────────

SECRETS = ("000600000042", "jane-private", "3-4.2", "bench-host", "/srv/")


def _row(stage, number, kind=None, **more):
    return {"stage": stage, "number": number, "kind": kind or stage, "result": "ok", "reason": "",
            "retries": 0, "jlink": ["V10.16"], "firmware": ["J-Link V13 on bench-host 000600000042"],
            "board": {"chip": "0x4C013477", "usbPath": "3-4.2", "sameSerial": True},
            "output": "/srv/jane-private/out", "otherCoreTested": True if stage == "flash" else None, **more}


def _results(tmp_path, change=None, **fields):
    runs = [_row("before", 1, "connections"), *(_row("connections", n) for n in range(300)),
            _row("ram-warm-up", 1, "ram"), *(_row("ram", n) for n in range(50)),
            _row("warm-up", 1, "flash"), *(_row("flash", n) for n in range(20)),
            _row("after", 1, "connections")]
    body = {
        "schemaVersion": 1, "complete": True, "exitCode": 0, "reasons": [], "fullReleaseTest": True,
        "tan": "/srv/jane-private/tan", "planned": {"connections": 300, "ram": 50, "flash": 20},
        "tan_version": "0.9.0", "system": "Linux Ubuntu 26.04 (x86_64)", "som": "E1M-AEN803", "options": [],
        "tan_source": f"an install from source, not the released file; commit {COMMIT}",
        "other_arguments": 0, "test_options": [], "changed_limits": [], "environment": [], "will_write": [],
        "runs": runs, "problems": [], "details": ["bench-host"], "current": None, "finished": True, **fields}
    if change:
        change(body)
    (tmp_path / "results.json").write_text(json.dumps(body), encoding="utf-8")
    return tmp_path


def _post(folder, *more, url=URL):
    return proof.main(["post", "--results", str(folder), "--summary-url", url, *more])


@pytest.fixture
def known(monkeypatch):
    monkeypatch.setattr(proof, "_version_at", lambda commit: {COMMIT: "0.9.0"}[commit])
    monkeypatch.setattr(importlib.import_module("board_repeat_test"), "script_differs", lambda _commit: False)


@pytest.mark.parametrize("system,name", [
    ("Linux Ubuntu 26.04 (x86_64)", LINUX), ("Linux Ubuntu 26.04 (x86_64, WSL)", LINUX),
    ("Windows 11 (build 26200, AMD64)", WINDOWS)])
def test_a_pass_is_stored_and_then_counts(tmp_path, capsys, hub, known, system, name):
    assert _post(_results(tmp_path, system=system)) == 0
    assert hub.calls == [(
        "--method", "POST", f"repos/alplabai/tan-cli/statuses/{COMMIT}", "-f", "state=success", "-f",
        f"context={name}", "-f", f"description={GOOD}", "-f", f"target_url={URL}")]
    said = capsys.readouterr()
    assert said.out == f"{name} for commit {COMMIT}: success, {GOOD}\nThe result is stored on GitHub.\n"
    assert not [s for s in SECRETS if s in f"{said}{hub.calls}"]
    hub.put(LINUX if name == WINDOWS else WINDOWS, "success")
    assert _check(tmp_path, capsys)[0] == 0


def test_a_dry_run_sends_nothing(tmp_path, capsys, hub, known):
    assert _post(_results(tmp_path), "--dry-run") == 0 and hub.calls == []
    assert capsys.readouterr().out.endswith("Dry run: nothing was sent to GitHub.\n")


def _fail(body):
    body["runs"][5].update(result="failed", reason="000600000042 /srv/jane-private")
    body.update(exitCode=1)


@pytest.mark.parametrize("jlink,description", [
    (["V10.16"], GOOD), ([], "300/50/20 runs"), (["V9.74", "V10.16"], "300/50/20 runs")])
def test_a_failed_test_is_stored_as_a_failure(tmp_path, capsys, hub, known, jlink, description):
    def change(body):
        _fail(body)
        for run in body["runs"]:
            run["jlink"] = jlink

    assert _post(_results(tmp_path, change)) == 1
    (row,) = hub.stored[COMMIT]
    assert (row["context"], row["state"], row["description"]) == (LINUX, "failure", description)
    assert not [s for s in SECRETS if s in f"{capsys.readouterr()}{hub.calls}"]


def _set(**fields):
    return lambda body: body.update(fields)


def _drop(name):
    return lambda body: body.pop(name)


SOURCE = "an install from source, not the released file; commit "
RECORD, FIT, PART = "is not the complete record", "does not fit the runs", "is incomplete or was only a part"
CLEAN, WHICH = "without local changes", "whether it ran on Linux or on Windows"


@pytest.mark.parametrize("change,said", [
    (_set(schemaVersion=2), RECORD), (_set(schemaVersion=True), RECORD), (_drop("schemaVersion"), RECORD),
    (_drop("runs"), RECORD), (_set(runs=[{}]), RECORD), (_set(runs="x"), RECORD), (_drop("finished"), RECORD),
    (_drop("exitCode"), RECORD), (_drop("complete"), RECORD), (_drop("fullReleaseTest"), RECORD),
    (_set(exitCode=1), FIT), (_set(exitCode=False), FIT), (_set(complete=False), FIT),
    (_set(fullReleaseTest=False), FIT), (_set(finished=False, complete=False), FIT),
    (lambda b: b["runs"][5].update(result="failed"), FIT), (lambda b: b["runs"][5].update(retries=9), FIT),
    (lambda b: b["runs"].pop(5), FIT), (_set(problems=["x"]), FIT),
    (_set(planned={"connections": 1, "ram": 1, "flash": 1}), FIT),
    (_set(problems=["x"], exitCode=2), PART), (_set(finished=False, complete=False, exitCode=2), PART),
    (_set(planned={"connections": 300, "ram": 50}, fullReleaseTest=False, exitCode=3), PART),
    (_set(tan_source=f"{SOURCE}{COMMIT} WITH LOCAL CHANGES"), CLEAN),
    (_set(tan_source="an install from source, not the released file; commit not known"), CLEAN),
    (_set(tan_source=f"{SOURCE}{COMMIT}; commit {OTHER}"), CLEAN), (_set(tan_source=f"{SOURCE}aaaaaaa"), CLEAN),
    (_set(tan_source=f"{SOURCE}{COMMIT}; this test is not known to be from that commit"), CLEAN),
    *((_set(tan_source=f"commit not known: {what}, which began with commit {COMMIT}"), CLEAN) for what in (
        "the source changed during the test", "the source could not be read again at the end of the test")),
    (_set(tan_source=None), CLEAN), (_set(system="unknown"), WHICH), (_set(system="Darwin 25"), WHICH),
    (_set(system="my Windows 11"), WHICH), (_set(tan_version="0.9.1"), "another version than commit"),
    (_set(tan_version=None), "another version than commit")])
def test_nothing_is_stored_without_a_whole_test(tmp_path, capsys, hub, known, change, said):
    assert _post(_results(tmp_path, change)) == 1 and hub.calls == []
    captured = capsys.readouterr()
    assert said in captured.err and captured.err.count("\n") == 1 and captured.out == ""


@pytest.mark.parametrize("change,said", [
    (_set(tan_source=f"{SOURCE}{COMMIT} WITH LOCAL CHANGES"), "The test does not name one commit"),
    (_set(tan_source=f"commit not known: x, which began with commit {COMMIT}"), "The test does not name one"),
    (_set(system="unknown"), "The test does not say"), (_set(tan_version="0.9.1"), "The tested tan has")])
def test_the_refusal_of_a_failed_test_says_first_that_it_failed(tmp_path, capsys, hub, known, change, said):
    def failed(body):
        _fail(body)
        change(body)

    assert _post(_results(tmp_path, failed)) == 1 and hub.calls == []
    assert capsys.readouterr().err.startswith(f"This test failed, and its result is not stored. {said}")


@pytest.mark.parametrize("differs", [True, None])
@pytest.mark.parametrize("change", [None, _fail])
def test_a_verdict_of_another_script_is_not_stored(tmp_path, capsys, hub, known, monkeypatch, differs, change):
    monkeypatch.setattr(sys.modules["board_repeat_test"], "script_differs", lambda commit: {COMMIT: differs}[commit])
    assert _post(_results(tmp_path, change)) == 1 and hub.calls == []
    first = "This test failed, and its result is not stored. " if change else ""
    assert capsys.readouterr().err == (
        f"{first}The board repeat test in this checkout is not the one of commit {COMMIT}. Check out that commit "
        "and run this command again.\n")


def test_a_summary_instead_of_the_record_is_refused(tmp_path, capsys, hub, known):
    (tmp_path / "results.json").write_text("## Board repeat test: PASS\n", encoding="utf-8")
    assert _post(tmp_path) == 1 and _post(tmp_path / "gone") == 1 and hub.calls == []
    assert capsys.readouterr().err.count(RECORD) == 2


@pytest.mark.parametrize("url", ["", "https://github.com/alplabai/tan-cli/issues/12", f"{URL}?x=1", "x"])
def test_the_link_must_be_a_comment_here(tmp_path, capsys, hub, known, url):
    assert _post(_results(tmp_path), url=url) == 1 and hub.calls == []
    assert "--summary-url must be the link of a comment" in capsys.readouterr().err


def test_a_commit_that_this_checkout_does_not_have(tmp_path, capsys, hub):
    assert _post(_results(tmp_path)) == 1 and hub.calls == []
    assert capsys.readouterr().err == (
        f"This checkout does not have the tested commit {COMMIT}. Run `git fetch` and then this command "
        "again.\n")
