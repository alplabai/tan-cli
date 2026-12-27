# SPDX-License-Identifier: Apache-2.0
"""No new code repeats a J-Link session or writes a J-Link transcript outside of its place (tan-cli#1693).

A repeat of the wrong session can reset a board with an incomplete program, or write twice. The place for
repeats is `jlink_runner.py`, with `JlinkRunner` and `tried`, and the rules of `core/jlink_session.py`. **It
does not have all of them:** the loops in `REPEATS` are still in the commands. This gate names each one, so
that no other one comes in without a look. The start of J-Link has its own gate,
`test_only_one_jlink_start.py`.

A finding here: use `JlinkRunner.run` or `jlink_runner.tried`, or one of the functions below that repeat
already. When a new repeat is really needed, name that one call with the reason. A write, a RAM load and a
reset are never repeated, apart from the one call in `CHANGES`. `tried` refuses them when they run, and here
nothing may hand it one."""
from __future__ import annotations

import ast
import textwrap
from collections import Counter
from pathlib import Path

import pytest

from tests.gates._jlink_owner_core import SESSIONS, Finding, Owner

PYTHON = Path(__file__).resolve().parents[2]
RUNNER, RULES = "tan/commands/jlink_runner.py", "tan/core/jlink_session.py"
WRITER = "tan/commands/jlink_transcript.py"
OWNERS = (RUNNER, RULES, WRITER)
FLASH, GUARD = "tan/commands/flash_cmd.py", "tan/commands/flash_write_guard.py"
LISTING, READS = "tan/commands/flash_listing.py", "tan/commands/flash_read_session.py"
RESET, SECTORS = "tan/commands/reset_cmd.py", "tan/commands/flash_sector_guard.py"

_ENTRIES = "no repeat: the loop goes to the next core of the flash plan"
_HALT = "only the halt failed, up to 3 tries; the session writes nothing"
#: (file, function, call): the reason. Each one covers exactly one call.
REPEATS = {
    (FLASH, "_run", "run_raw_entry(target, ctx)"): _ENTRIES,
    (FLASH, "_run", "run_ram_entry(target, ctx)"): _ENTRIES,
    (FLASH, "_run", "_flash_entry(target, ctx, earlier_sections=dict(written_by))"): _ENTRIES,
    (LISTING, "check", "_once(guard, name, argv0, exe, workspace)"):
        "the list of the probes, by the rule for a session that does not connect to the board",
    (READS, "repeated", "rested()"):
        "a session that only reads: J-Link crashed or hung before it reached the board",
    (GUARD, "check_halt", "read_session.execute(plan, script, read_session.HALT, ctx, guard, jlink_exe, "
     "entry_id, block, files=[path for _a, path in (*sectors, *extra)])"): _HALT,
    (GUARD, "check_halt", "check_halt(plan, ctx, guard, jlink_exe, entry_id, report, words, sectors)"):
        "once more without the boot list, whose read failed; the session writes nothing",
    ("tan/commands/flash_halted_read.py", "_read_halted", "once(True, out)"): _HALT,
    ("tan/commands/flash_ram_halt.py", "halt_core", "sessions.check_halt()"): _HALT,
}
#: The functions that repeat a session with `jlink_runner.tried`.
TRIED: set[tuple[str, str]] = set()
#: The only second session that changes the board.
CHANGES = {
    (SECTORS, "SectorGuard.write", "self._attempt(plan, writes, inline_for, attempt)"):
        "the write session stopped at its check of the old data, before its first write. tan has then read "
        "the board again with the core halted, and refuses when that shows erased or new data. Not after a "
        "signal",
}
#: The rules in use outside of `RULES`, for a crash or a hang. No loop has its own number of tries.
USES = {
    (LISTING, "check", "next_step"): 1, (LISTING, "check", "RETRY_DELAY_S"): 2,
    (READS, "_repeats", "next_step"): 1, (READS, "repeated", "RETRY_DELAY_S"): 1,
}
#: The folder `flash-logs`, or the text of a transcript. `WRITER` has them.
TRANSCRIPTS = {
    # The console of a model run. No J-Link text.
    ("tan/commands/model_device_live.py", "_save_console", "flash-logs"): 1,
}


def _read(folders: tuple[str, ...] = ("tan",)) -> dict[str, str]:
    return {
        path.relative_to(PYTHON).as_posix(): path.read_text(encoding="utf-8")
        for folder in folders for path in sorted((PYTHON / folder).rglob("*.py"))}


@pytest.fixture(scope="module")
def real() -> Owner:
    return Owner(_read(), OWNERS)


def _count(found: list[Finding]) -> Counter:
    return Counter((f.path, f.function, f.what) for f in found)


def _is(found: list[Finding], known: dict) -> None:
    have, want = _count(found), Counter({k: v if isinstance(v, int) else 1 for k, v in known.items()})
    lines = {(f.path, f.function, f.what): f.line for f in found}
    new = [f"  {k[0]}:{lines[k]} {k[1]}: {k[2]}" for k in have - want]
    assert not new, "new, see the docstring of this file:\n" + "\n".join(new)
    assert not want - have, f"not there any more, so remove it here: {sorted(want - have)}"


def test_no_other_code_repeats_a_session(real):
    _is(real.repeats(), REPEATS)


def test_no_other_code_starts_a_second_session_that_changes_the_board(real):
    _is(real.changes_again(), CHANGES)


def test_nothing_gives_tried_a_session_that_changes_the_board(real):
    assert real.tried() == TRIED
    assert real.changes_in_tried() == []


def test_no_other_code_uses_the_rules_or_has_its_own_number_of_tries(real):
    _is(real.rules(), USES)


def test_no_other_code_writes_a_transcript(real):
    _is(real.transcripts(), TRANSCRIPTS)


def test_each_exception_has_a_reason():
    assert all(len(reason) > 20 for reason in (*REPEATS.values(), *CHANGES.values()))


def test_the_search_finds_the_loops_that_are_there():
    """Else the tests above prove nothing. The session of the last two comes from an object and from a
    function inside of the function."""
    owner = Owner(_read())  # also those of the owner
    assert SESSIONS <= set(owner.by_name)
    assert {(f.path, f.what) for f in owner.transcripts()} >= {
        (WRITER, "flash-logs"), (WRITER, "## stdout")}
    assert {(f.path, f.function) for f in owner.repeats()} >= {
        (RUNNER, "JlinkRunner.run"), (RUNNER, "JlinkRunner._verify"),
        ("tan/commands/flash_ram_halt.py", "halt_core"), (READS, "repeated")}
    changes = {(f.file.path, f.name) for f in owner.changes if not isinstance(f, tuple)}
    assert changes >= {
        ("tan/commands/flash_detached.py", "execute"), ("tan/commands/flash_west.py", "run"),
        ("tan/commands/flash_ram_sessions.py", "RamSessions.load"), (RESET, "_pulse")}
    assert not changes & {(READS, "execute"), (LISTING, "check")}


# ── planted code ────────────────────────────────────────────────────────────

#: Only text for the search. Nothing here is ever run.
_WRITES = ("from dataclasses import replace\nfrom tan.commands import flash_detached\n"
           "from tan.commands.flash_sector_guard import SectorGuard, open_guard\n")
_LOADS = ("from tan.commands.flash_ram_sessions import RamSessions\n"
          "from tan.commands import jlink_runner as jr\nfrom tan.core import jlink_session as js\n")
_READS = "from functools import partial\nfrom tan.commands import flash_jlink, flash_read_session as rs\n"
#: Repeats of a session that changes the board, planted in a new file of the real code.
CHANGED_AGAIN = {
    "write_in_a_loop": "for _ in range(3):\n        out = flash_detached.execute(plan, sectors, None)\n",
    "write_until_good": "while not flash_detached.execute(plan, sectors, None).success:\n        pass\n",
    "write_and_write": "out = flash_detached.execute(plan, sectors, None)\n    if not out.success:\n"
                       "        out = flash_detached.execute(plan, sectors, None)\n",
    "write_after_an_error": "try:\n        flash_detached.execute(plan, sectors, None)\n    except OSError:\n"
                            "        flash_detached.execute(plan, sectors, None)\n",
    "write_calls_itself": "out = flash_detached.execute(plan, sectors, None)\n"
                          "    return out if out.success else write_calls_itself(plan, sectors)\n",
    "load_in_a_loop": "for _ in range(2):\n        plan.load('x', None, None)\n",
    "load_and_load": "res = plan.load('x', None, None)\n"
                     "    return res if res.ok else plan.load('x', None, None)\n",
    "reset_in_a_loop": "runner = jr.JlinkRunner(None, '', '')\n    for _ in range(2):\n"
                       "        runner.run(jr.Job(js.Kind.RESET, 'reset', 'r'))\n",
    "guard_and_guard": "with SectorGuard(plan) as guard:\n        guard.write(1, 2, 3)\n"
                       "        guard.write(1, 2, 3)\n",
    "opened_guard": "guard = open_guard(plan)\n    guard.write(1, 2, 3)\n    guard.write(1, 2, 3)\n",
    "job_in_a_variable": "job = jr.Job(js.Kind.RESET, 'reset', 'r')\n"
                         "    runner = jr.JlinkRunner(None, '', '')\n"
                         "    runner.run(job)\n    runner.run(replace(job, label='b'))\n",
    "job_of_a_helper": "runner = jr.JlinkRunner(None, '', '')\n"
                       "    runner.run(_job())\n    runner.run(_job())\n",
    "kind_in_a_variable": "kind = js.Kind.RAM_LOAD\n    runner = jr.JlinkRunner(None, '', '')\n"
                          "    runner.run(jr.Job(kind, 'a', 'a'))\n    runner.run(jr.Job(kind, 'b', 'b'))\n",
}
#: Of these, the ones without a loop.
TWICE = {"write_and_write", "write_after_an_error", "write_calls_itself", "load_and_load", "guard_and_guard",
         "opened_guard", "job_in_a_variable", "job_of_a_helper", "kind_in_a_variable"}
#: The same for a session that only reads.
READ_AGAIN = {
    "a_loop": "for _ in range(3):\n        flash_jlink.run([], '', 1, '')\n",
    "a_list": "return [flash_jlink.run([], s, 1, '') for s in plan]\n",
    "a_function_inside": "def one():\n        return flash_jlink.run([], '', 1, '')\n    while one():\n"
                         "        pass\n",
    "a_variable": "go = rs.execute\n    for _ in range(2):\n        go(plan)\n",
    "a_partial": "go = partial(rs.execute, plan)\n    while not go():\n        pass\n",
    "a_map": "return list(map(rs.execute, plan))\n",
    "a_pool": "return sectors.map(rs.execute, plan)\n",
    "its_own_helper": "_again(lambda: rs.execute(plan))\n",
}


def test_a_new_repeat_in_the_real_code_is_found():
    """Each one is a new function. The gate has to be red for all of them, by its own exceptions."""
    def functions(cases, note):
        return "".join(f"def {name}(plan{note}, sectors=None):\n    {body}\n" for name, body in cases.items())

    helper = "def _again(run):\n    while not run():\n        pass\n"
    job = "def _job():\n    return jr.Job(js.Kind.RESET, 'reset', 'r')\n"
    changed, read = "tan/commands/planted_writes.py", "tan/commands/planted_reads.py"
    owner = Owner({**_read(), changed: _WRITES + _LOADS + job + functions(CHANGED_AGAIN, ": RamSessions"),
                   read: _READS + helper + functions(READ_AGAIN, "")}, OWNERS)
    repeats, twice = _count(owner.repeats()) - Counter(REPEATS.keys()), _count(
        owner.changes_again()) - Counter(CHANGES.keys())
    assert {k[1] for k in repeats | twice if k[0] == changed} == set(CHANGED_AGAIN)
    assert {k[1] for k in twice} == TWICE
    # The loop is in the helper, and there it is found.
    assert {k[1] for k in repeats if k[0] == read} == {*READ_AGAIN, "_again"} - {"its_own_helper"}
    with pytest.raises(AssertionError, match="write_in_a_loop"):
        _is(owner.repeats(), REPEATS)
    with pytest.raises(AssertionError, match="load_and_load"):
        _is(owner.changes_again(), CHANGES)


#: The same handed to `tried`, which gets a function.
GIVEN = {
    "a_write": "return jr.tried(Only.READS, lambda n: flash_detached.execute(plan, sectors, None), str)\n",
    "a_function_inside": "def once(n):\n        return flash_detached.execute(plan, sectors, None)\n"
                         "    return jr.tried(Only.READS, once, str)\n",
    "a_partial": "return jr.tried(Only.READS, partial(flash_detached.execute, plan), str)\n",
    "by_name": "return jr.tried(Only.READS, again=str, once=lambda n: guard_write(plan))\n",
    "between_two_tries": "return jr.tried(Only.READS, str, str, lambda last: guard_write(plan))\n",
    "a_load": "return jr.tried(Only.HALTS, lambda n: plan.load('x', None, None), str)\n",
    "a_reset": "runner = jr.JlinkRunner(None, '', '')\n    return jr.tried(\n"
               "        Only.HALTS, lambda n: runner.run(jr.Job(js.Kind.RESET, 'reset', 'r')), str)\n",
}


def test_a_change_that_tried_gets_is_found():
    planted = "tan/commands/planted_tries.py"
    head = (_WRITES + _LOADS + "from functools import partial\nfrom tan.core.jlink_read_script import Only\n"
            "def guard_write(plan):\n    with SectorGuard(plan) as guard:\n        guard.write(1, 2, 3)\n")
    code = "".join(
        f"def {name}(plan: RamSessions, sectors=None):\n    {body}\n" for name, body in GIVEN.items())
    owner = Owner({**_read(), planted: head + code}, OWNERS)
    found = owner.changes_in_tried()
    assert {f.function for f in found} == set(GIVEN) and {f.path for f in found} == {planted}


#: The four places of tan that start a write, a RAM load or a reset: (file, function, the call).
PLACES = {
    (FLASH, "_flash_entry_body", "sector_guard.write"), (RESET, "_pulse", "runner.run"),
    ("tan/commands/flash_raw.py", "_write", "flash_detached.execute"),
    ("tan/commands/flash_ram.py", "_load", "sessions.load"),
}


def _again_in(source: str, function: str, call: str, loop: bool) -> str:
    """`source`, with the statement around this call once more, or in a loop."""
    (body,) = [n for n in ast.walk(ast.parse(source))
               if isinstance(n, ast.FunctionDef) and n.name == function]
    (at,) = [n for n in ast.walk(body) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
             and ast.unparse(n.value.func) == call]
    lines = source.splitlines(keepends=True)
    text, first = "".join(lines[at.lineno - 1:at.end_lineno]), " " * at.col_offset
    new = f"{first}for _ in range(2):\n{textwrap.indent(text, '    ')}" if loop else text * 2
    return "".join([*lines[:at.lineno - 1], new, *lines[at.end_lineno:]])


@pytest.mark.parametrize("loop", [False, True])
def test_a_second_write_load_or_reset_at_the_real_places_is_found(loop):
    sources = _read()
    for path, function, call in PLACES:
        sources[path] = _again_in(sources[path], function, call, loop)
    owner = Owner(sources, OWNERS)
    found, known = (owner.repeats(), REPEATS) if loop else (owner.changes_again(), CHANGES)
    new = _count(found) - Counter(known.keys())
    assert {(path, function, what.partition("(")[0]) for path, function, what in new} == PLACES
    assert set(new.values()) == {1}


def test_a_second_reset_through_a_function_inside_is_found():
    """The job is a variable of `_pulse`, and only the function inside of it runs the session."""
    sources = _read()
    head, start, rest = sources[RESET].partition("    res = runner.run(jr.Job(")
    job, end, tail = rest.partition("))\n")
    assert start and end
    sources[RESET] = (f"{head}    job = jr.Job({job})\n    def once():\n        return runner.run(job)\n"
                      f"    res = once()\n    res = once()\n{tail}")
    ((key, count),) = (_count(Owner(sources, OWNERS).changes_again()) - Counter(CHANGES.keys())).items()
    assert key == (RESET, "_pulse", "once()") and count == 1


@pytest.mark.parametrize("more", [1, 2])
def test_one_more_write_in_the_guard_of_the_sectors_is_found(more):
    """Also with the same text as the call that is allowed."""
    source = (PYTHON / SECTORS).read_text(encoding="utf-8")
    allowed = "                attempt = self._attempt(plan, writes, inline_for, attempt)\n"
    assert source.count(allowed) == 1
    owner = Owner({**_read(), SECTORS: source.replace(allowed, allowed * (1 + more))}, OWNERS)
    ((key, count),) = (_count(owner.changes_again()) - Counter(CHANGES.keys())).items()
    assert key in CHANGES and count == more


#: Text for `Owner` alone, with a small J-Link of its own.
SMALL = {"tan/commands/jlink_process.py": "def spawn(*a, **k):\n    pass\n",
         RULES: "RETRY_DELAY_S = 2.0\ndef next_step(*a):\n    pass\n"}
_HEAD = "from tan.commands.jlink_process import spawn\nfrom tan.core import jlink_session as js\n"


def _small(source: str, owners=OWNERS) -> Owner:
    return Owner({**SMALL, "tan/commands/planted.py": _HEAD + source}, owners)


@pytest.mark.parametrize("source", [
    "def go():\n    spawn()\n    for x in range(3):\n        print(x)\n",
    "def go():\n    for line in spawn():\n        print(line)\n",  # one session, and its lines
    "def go():\n    for x in range(3):\n        def later():\n            spawn()\n",
    "def go(thread):\n    while thread.is_alive():\n        thread.join(1)\n    spawn()\n",
    "def one():\n    spawn()\ndef go():\n    one()\n",
    "# for x in y: spawn()\ndef go():\n    '''while True: spawn()'''\n",
])
def test_what_is_no_repeat(source):
    assert _small(source).repeats() == []


def test_a_choice_between_two_writes_is_no_second_one():
    writes = {"tan/commands/jlink_detached.py": "def run_write(*a):\n    pass\n"}
    head = "from tan.commands.jlink_detached import run_write\n"
    for body in ("if x:\n        run_write(1)\n    else:\n        run_write(2)\n",
                 "if x:\n        return run_write(1)\n    return run_write(2)\n",
                 "return run_write(1) if x else run_write(2)\n"):
        assert Owner({**writes, "a.py": f"{head}def go(x):\n    {body}"}).changes_again() == []
    body = "if x:\n        run_write(1)\n    return run_write(2)\n"
    assert len(Owner({**writes, "a.py": f"{head}def go(x):\n    {body}"}).changes_again()) == 1


def test_the_rules_and_numbers_of_tries():
    found = _small("MY_TRIES = 3\nRETRIES: int = 2\nONCE_TRIES = 1\nRETRIES_TEXT = 5\n"
                   "def go():\n    spawn()\n    js.next_step()\n    return js.RETRY_DELAY_S\n").rules()
    assert [f.what for f in found] == ["MY_TRIES", "RETRIES", "next_step", "RETRY_DELAY_S"]
    # Another function with this name, and tries of something else.
    other = "def next_step():\n    pass\ndef go():\n    next_step()\nLOGIN_TRIES = 3\n"
    assert Owner({**SMALL, "tan/core/planted.py": other}, OWNERS).rules() == []


def test_a_transcript():
    found = _small("def go(root, out):\n    '''In flash-logs, with ## stdout.'''\n"
                   "    path = root / 'flash-logs'\n"
                   "    path.write_text(f'## stdout\\n{out}')\n    print('see flash-logs')\n").transcripts()
    assert [(f.function, f.what) for f in found] == [("go", "flash-logs"), ("go", "## stdout")]
