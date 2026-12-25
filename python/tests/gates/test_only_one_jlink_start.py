# SPDX-License-Identifier: Apache-2.0
"""Only `commands/jlink_process.py` starts J-Link (tan-cli#1693), so that its rules hold for each start: the
marker, the environment, no terminal, the end of all its programs, and a write that nobody stops.

`_jlink_starts_core` finds the starts. A new start of J-Link belongs in `jlink_process`. When something else
is really needed, name the function in `ALLOWED` with the reason."""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.gates._jlink_starts_core import jlink_starts

PYTHON = Path(__file__).resolve().parents[2]
ONLY = "tan/commands/jlink_process.py"
_PLAN = ("starts west, CMake and the other tools of `tan flash`. A plan with a J-Link script goes to "
         "`flash_jlink` in `_execute`, before this one is called")
#: (file, function): the reason. The search cannot tell the plans of `_execute` apart.
ALLOWED = {
    ("tan/commands/flash_cmd.py", "_spawn"): _PLAN,
    ("tan/commands/flash_cmd.py", "_spawn_pipeline"): _PLAN,
    ("tan/commands/flash_captured_spawn.py", "run"): _PLAN,
}


@pytest.fixture(scope="module")
def sources() -> dict[str, str]:
    return {
        path.relative_to(PYTHON).as_posix(): path.read_text(encoding="utf-8")
        for folder in ("tan", "scripts") for path in sorted((PYTHON / folder).rglob("*.py"))}


@pytest.fixture(scope="module")
def found(sources):
    return jlink_starts(sources)


def test_only_jlink_process_starts_jlink(found):
    others = [s for s in found if s.path != ONLY and (s.path, s.function) not in ALLOWED]
    assert not others, "these start J-Link outside of tan/commands/jlink_process.py:\n" + "\n".join(
        f"  {s.path}:{s.line} {s.function}: {s.how}" for s in others)


def test_the_search_finds_the_real_starts(found):
    """Else the test above proves nothing."""
    assert {s.function for s in found if s.path == ONLY} >= {"_start", "start_detached.start"}


def test_each_exception_is_still_needed(found):
    assert {(s.path, s.function) for s in found} >= set(ALLOWED)
    assert all(len(reason) > 20 for reason in ALLOWED.values())


# ── planted starts ──────────────────────────────────────────────────────────

#: Only text for the search. Nothing here is ever run.
FIND = "from tan.commands.jlink_runner import find_jlink\nimport os, subprocess\n"
PLANTED = {
    "run with the path that was found": "def go():\n    found = find_jlink(None, None)\n"
        "    subprocess.run([found.path, '-CommanderScript', 'x'], timeout=5)\n",
    "Popen with an argv variable": "def go(jlink_exe):\n    argv = [jlink_exe]\n    argv2 = list(argv)\n"
        "    subprocess.Popen(argv2)\n",
    "executable=": "def go(jlink):\n    subprocess.Popen(['x'], executable=str(jlink))\n",
    "another name for Popen": "from subprocess import Popen as start\n"
        "def go(jlink_path):\n    start([jlink_path])\n",
    "another name for subprocess": "import subprocess as sp\n"
        "def go(jlink_path):\n    sp.check_output(jlink_path)\n",
    "a helper that gets the program": "def helper(program, args):\n    subprocess.run([program, *args])\n"
        "def go(jlink_exe):\n    helper(jlink_exe, [])\n",
    "a helper behind a helper": "def low(cmd):\n    subprocess.run(cmd)\ndef high(tool):\n"
        "    low([tool, '-x'])\ndef go():\n    high(tool=find_jlink(None, None).path)\n",
    "a helper in a function": "def go(jlink_exe):\n    def start():\n        subprocess.Popen([jlink_exe])\n"
        "    start()\n",
    "an attribute": "class A:\n    def __init__(self, jlink_exe):\n        self.tool = jlink_exe\n"
        "    def go(self):\n        subprocess.run([self.tool])\n",
    "the result of a function": "def tool():\n    return find_jlink(None, None).path\n"
        "def go():\n    subprocess.run([tool()])\n",
    "a plan": "def go(jlink_exe):\n    plan = Plan(command=[jlink_exe])\n    subprocess.run(plan.command)\n",
    "os.execv": "def go(jlink_exe):\n    os.execv(jlink_exe, [jlink_exe])\n",
    "os.execvpe": "def go():\n    os.execvpe('JLinkExe', ['JLinkExe'], {})\n",
    "os.spawnv": "def go(jlink_exe):\n    os.spawnv(os.P_WAIT, jlink_exe, [])\n",
    "os.posix_spawn": "def go(jlink_exe):\n    os.posix_spawn(jlink_exe, [], {})\n",
    "a shell string": "def go():\n    subprocess.run('JLinkExe -device X', shell=True)\n",
    "a shell string with a path": "def go(tool):\n    tool = find_jlink(None, None).path\n"
        "    subprocess.run(f'\"{tool}\" -device X', shell=True)\n",
    "os.system after another command": "def go():\n    os.system('cd /x && exec /opt/SEGGER/JLinkExe -x')\n",
    "sh -c": "def go(jlink_exe):\n    subprocess.run(['sh', '-c', f'{jlink_exe} -x'])\n",
    "behind another program": "def go(jlink_exe):\n    subprocess.run(['sudo', jlink_exe])\n",
    "a literal on Windows": "def go():\n    subprocess.Popen([r'C:\\SEGGER\\JLink.exe'])\n",
}


@pytest.mark.parametrize("name", PLANTED)
def test_a_planted_start_is_found(name):
    planted = jlink_starts({"tan/commands/planted.py": FIND + PLANTED[name]})
    assert len(planted) == 1, planted


def test_a_helper_in_another_file_is_found():
    helper = "import subprocess\ndef launch(program, *args):\n    return subprocess.run([program, *args])\n"
    for call in ("from tan.core.helper import launch\ndef go(jlink_exe):\n    launch(jlink_exe)\n",
                 "from tan.core import helper as h\ndef go(jlink_exe):\n    h.launch(program=jlink_exe)\n"):
        (start,) = jlink_starts({"tan/core/helper.py": helper, "tan/commands/planted.py": call})
        assert (start.path, start.function) == ("tan/core/helper.py", "launch")


def test_a_start_that_is_planted_in_the_real_code_is_found(sources):
    path = "tan/commands/reset_cmd.py"
    more = "\n\ndef _quick(jlink_exe):\n    import subprocess\n    return subprocess.run([jlink_exe, '-x'])\n"
    planted = jlink_starts({**sources, path: sources[path] + more})
    assert [s.function for s in planted if s.path == path] == ["_quick"]


@pytest.mark.parametrize("source", [
    "# subprocess.run(['JLinkExe'])\ndef go():\n    '''os.system('JLinkExe')'''\n",
    "def go(jlink_exe):\n    print(f'J-Link is {jlink_exe}')\n    subprocess.run(['git', 'status'])\n",
    "def helper(program):\n    subprocess.run([program])\ndef go(jlink_exe):\n    helper('git')\n"
    "    print(jlink_exe)\n",
    "def go():\n    subprocess.run(['echo', 'connect the jlink probe'])\n",
    "def go(jlink_speed):\n    subprocess.run(['x', str(jlink_speed)])\n",
])
def test_what_does_not_start_jlink(source):
    assert jlink_starts({"tan/commands/planted.py": FIND + source}) == []
