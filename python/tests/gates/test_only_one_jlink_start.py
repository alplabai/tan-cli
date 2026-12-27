# SPDX-License-Identifier: Apache-2.0
"""Only `commands/jlink_process.py` starts J-Link (tan-cli#1693), so that its rules hold for each start: the
marker, the environment, no terminal, the end of all its programs, and a write that nobody stops.

`_jlink_starts_core` finds the calls that hand J-Link to any other start, and says what it cannot see. A new
start of J-Link belongs in `jlink_process`. When something else is really needed, name that one call in
`ALLOWED` with the reason."""
from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError

import pytest

from tests.gates._jlink_starts_core import _file, jlink_starts, real_sources

ONLY = "tan/commands/jlink_process.py"
FLASH, RESET = "tan/commands/flash_cmd.py", "tan/commands/reset_cmd.py"
_PLAN = ("starts west, CMake and the other tools of `tan flash`. A plan with a J-Link script has gone to "
         "`flash_jlink` some lines before, and a J-Link plan without a script is a finding where it is made")
#: (file, function, call): the reason. The search cannot tell the plans of `_execute` apart.
ALLOWED = {
    (FLASH, "_execute", "_spawn(spawned, capture, _FLASH_TIMEOUT_S, on_path_bin, workspace, resolved[0])"):
        _PLAN,
    (FLASH, "_execute", "_spawn_pipeline(spawned[:cut], spawned[cut + 1:], capture, _FLASH_TIMEOUT_S, "
                        "on_path_bin, workspace, resolved[0], resolved[cut + 1])"): _PLAN,
}


@pytest.fixture(scope="module")
def sources() -> dict[str, str]:
    return real_sources("tan", "scripts")


def _others(sources):
    return [s for s in jlink_starts(sources, ONLY) if (s.path, s.function, s.call) not in ALLOWED]


def test_only_jlink_process_starts_jlink(sources):
    others = _others(sources)
    assert not others, f"these start J-Link outside of {ONLY}:\n" + "\n".join(
        f"  {s.path}:{s.line} {s.function}: {s.call}" for s in others)


def test_the_search_finds_the_real_starts(sources):
    """Else the test above proves nothing."""
    found = {(s.path, s.function) for s in jlink_starts(sources)}
    assert found >= {(ONLY, "start_detached.start"), ("tan/commands/jlink_runner.py", "JlinkRunner._spawn"),
                     ("tan/commands/flash_west.py", "_detached")}


def test_each_exception_is_still_needed(sources):
    assert {(s.path, s.function, s.call) for s in jlink_starts(sources, ONLY)} >= set(ALLOWED)
    assert all(len(reason) > 20 for reason in ALLOWED.values())


# ── the files are parsed only once ──────────────────────────────────────────


def test_a_planted_text_never_replaces_the_real_file(sources):
    real = _file(RESET, sources[RESET])
    planted = _file(RESET, sources[RESET] + "\nplanted = 1\n")
    assert planted is not real and len(planted.tree.body) == len(real.tree.body) + 1
    assert _file(RESET, sources[RESET]) is real
    sources = real_sources("tan")
    sources[RESET] = "planted = 1\n"  # a dictionary of its own
    assert real_sources("tan")[RESET] != sources[RESET]


def test_a_search_does_not_change_the_files_that_are_kept(sources):
    """All searches share them. A planted start must not leave anything for the next search."""
    few = {path: sources[path] for path in (FLASH, RESET, ONLY)}
    plan = "\n\ndef _quick(jlink_exe):\n    return FlashPlan(argv=[jlink_exe], jlink_script='x')\n"
    first, planted, last = (jlink_starts(code) for code in (few, {**few, RESET: few[RESET] + plan}, few))
    assert FLASH in {s.path for s in planted}  # its plans have J-Link now, but only in that search
    assert first == last == []
    for path in (FLASH, RESET):
        file = _file(path, sources[path])
        assert ast.dump(file.tree, include_attributes=True) == ast.dump(
            ast.parse(sources[path]), include_attributes=True)
    with pytest.raises(FrozenInstanceError):
        file.functions[1].name = "other"
    with pytest.raises(TypeError):
        file.imports["planted"] = "planted"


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
    "a function in a function": "def go(jlink_exe):\n    def start():\n"
        "        subprocess.Popen([jlink_exe])\n    start()\n",
    "an attribute": "class A:\n    def __init__(self, jlink_exe):\n        self.tool = jlink_exe\n"
        "    def go(self):\n        subprocess.run([self.tool])\n",
    "the result of a function": "def tool():\n    return find_jlink(None, None).path\n"
        "def go():\n    subprocess.run([tool()])\n",
    "a plan": "def go(jlink_exe):\n    plan = Plan(command=[jlink_exe])\n    subprocess.run(plan.command)\n",
    "a for loop": "def go():\n    for tool in ['openocd', 'JLinkExe']:\n        subprocess.run([tool])\n",
    "append": "def go(jlink_exe):\n    argv = []\n    argv.append(jlink_exe)\n    subprocess.run(argv)\n",
    "+=": "def go(jlink_exe):\n    argv = []\n    argv += [jlink_exe]\n    subprocess.run(argv)\n",
    "a method of another object": "class Tool:\n    def launch(self, program):\n"
        "        subprocess.run([program])\ndef go(tool, jlink_exe):\n    tool.launch(jlink_exe)\n",
    "the start of an object": "class Tool:\n    def __init__(self, program):\n"
        "        subprocess.run([program])\ndef go(jlink_exe):\n    Tool(jlink_exe)\n",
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
    (start,) = jlink_starts({"tan/commands/planted.py": FIND + PLANTED[name]})
    assert start.function in ("go", "A.go", "go.start")  # the caller, not the helper


def test_a_helper_in_another_file_is_found():
    helper = "import subprocess\ndef launch(program, *args):\n    return subprocess.run([program, *args])\n"
    for call in ("from tan.core.helper import launch\ndef go(jlink_exe):\n    launch(jlink_exe)\n",
                 "from tan.core import helper as h\ndef go(jlink_exe):\n    h.launch(program=jlink_exe)\n"):
        (start,) = jlink_starts({"tan/core/helper.py": helper, "tan/commands/planted.py": call})
        assert (start.path, start.function) == ("tan/commands/planted.py", "go")


@pytest.mark.parametrize("call", [
    "subprocess.run([jlink_exe, '-x'])",
    "fc._spawn([jlink_exe, '-x'], True, 900.0, None, None, jlink_exe)",
    "fc._spawn_pipeline([jlink_exe], ['x'], True, 900.0, None, None, jlink_exe, 'x')",
    "flash_captured_spawn.run([jlink_exe, '-x'])",
    "fc._execute(FlashPlan(argv=['JLinkExe', '-x']), True, None, None)",
    "fc._execute(FlashPlan(argv=[jlink_exe], jlink_script=''), True, None, None)",
    "fc._execute(replace(plan, jlink_script=None), True, None, None)",
    "fc._execute(replace(plan, argv=(jlink_exe,)), True, None, None)",
])
def test_a_call_that_is_planted_in_the_real_code_is_found(sources, call):
    """Also one that goes through a function that the exceptions name."""
    more = ("\n\ndef _quick(jlink_exe, plan):\n    import subprocess\n    from dataclasses import replace\n"
            "    from tan.commands import flash_captured_spawn\n"
            f"    from tan.core.flash_plan import FlashPlan\n    return {call}\n")
    planted = _others({**sources, RESET: sources[RESET] + more})
    assert planted and {(s.path, s.function) for s in planted} == {(RESET, "_quick")}, planted


@pytest.mark.parametrize("function", ["_spawn", "_spawn_pipeline", "_execute"])
def test_a_start_inside_an_excepted_function_is_found(sources, function):
    head, name, rest = sources[FLASH].partition(f"\ndef {function}(")
    before, end, body = rest.partition(") -> _Outcome:\n")
    assert name and end
    text = f"{head}{name}{before}{end}    subprocess.run(['JLinkExe'])\n{body}"
    (start,) = _others({**sources, FLASH: text})
    assert (start.path, start.function, start.call) == (FLASH, function, "subprocess.run(['JLinkExe'])")


def test_our_own_old_form_is_found():
    """v0.7.0 to v0.9.0-rc4: one helper with a time limit, and each command handed J-Link to it."""
    flash = ("import subprocess\ndef _spawn_jlink(argv, script, capture, timeout_s, bin, cwd, exe):\n"
             "    return _spawn([*argv, script], capture, timeout_s, bin, cwd, exe)\n"
             "def _spawn(argv, capture, timeout_s, bin, cwd, exe):\n"
             "    return subprocess.run(argv, executable=exe, timeout=timeout_s)\n")
    reset = ("from tan.commands import flash_cmd as fc\ndef _reset(jlink_exe, script):\n"
             "    return fc._spawn_jlink(['x'], script, True, 900.0, None, None, jlink_exe)\n")
    (start,) = _others({FLASH: flash, RESET: reset})
    assert (start.path, start.function) == (RESET, "_reset")


@pytest.mark.parametrize("source", [
    "# subprocess.run(['JLinkExe'])\ndef go():\n    '''os.system('JLinkExe')'''\n",
    "def go(jlink_exe):\n    print(f'J-Link is {jlink_exe}')\n    subprocess.run(['git', 'status'])\n",
    "def helper(program):\n    subprocess.run([program])\ndef go(jlink_exe):\n    helper('git')\n"
    "    print(jlink_exe)\n",
    "def go():\n    subprocess.run(['echo', 'connect the jlink probe'])\n",
    "def go(jlink_speed):\n    subprocess.run(['x', str(jlink_speed)])\n",
    "from tan.core.flash_plan import FlashPlan\ndef go(jlink_exe):\n"
    "    return FlashPlan(argv=[jlink_exe], jlink_script='x')\n",
])
def test_what_does_not_start_jlink(source):
    assert jlink_starts({"tan/commands/planted.py": FIND + source}) == []
