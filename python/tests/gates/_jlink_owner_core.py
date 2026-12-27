# SPDX-License-Identifier: Apache-2.0
"""Which code repeats a J-Link session, uses the rules for repeats, or writes a J-Link transcript
(tan-cli#1693). It reads the syntax tree, so comments and docstrings do not count.

It follows the calls from the functions that run a session (`SESSIONS`) back to their callers: through
other files, functions inside functions, `lambda`, `partial`, a function that is given as an argument or
kept in a variable, `map`, and methods of an object whose class the code names: in an annotation, in the
call or the `with` that makes it, or in what a function of tan says that it returns.

What it cannot see:
* a call through a dictionary, a list or `getattr`, a function that only a thread or a pool gets
  (`Thread(target=run)`, `pool.submit(run)`), or an object without a named class whose method has the name
  of a method of another class too;
* a job that changes the board, when its kind comes from a parameter, a dictionary or an attribute;
* a transcript in another folder than `flash-logs` whose text has no `## stdout`;
* a session that reads and that a function starts a second time without a loop. For a session that
  changes the board it does see that (`changes_again`);
* a number of tries that is no plain constant of its own, such as `range(3)`. The loop is found;
* a repeat that a program outside of tan makes, such as a wrapper."""
from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

from tests.gates._jlink_starts_core import _File, _file, _Function

#: (file, function): it runs one session, whatever the session does.
SESSIONS = {
    ("tan/commands/jlink_process.py", "spawn"),
    ("tan/commands/jlink_process.py", "start_detached"),
    ("tan/commands/jlink_detached.py", "run_read"),
    ("tan/commands/jlink_detached.py", "run_write"),
    ("tan/commands/jlink_runner.py", "JlinkRunner.run"),
}
#: The function that repeats a session for its callers.
TRIED = ("tan/commands/jlink_runner.py", "tried")
WRITE = ("tan/commands/jlink_detached.py", "run_write")
#: A session with a job of one of these kinds changes the board.
_CHANGES = {f"tan.core.jlink_session.Kind.{kind}" for kind in ("RAM_LOAD", "MRAM_WRITE", "RESET")}
_JOB = "tan.commands.jlink_runner.Job"
_RULES = {f"tan.core.jlink_session.{name}" for name in ("next_step", "RETRY_DELAY_S", "_TRIES", "_REPEAT")}
_TRIES = re.compile(r"(^|_)(TRIES|RETRIES|ATTEMPTS|REPEATS)$", re.I)
_TRANSCRIPT = re.compile(r"^flash-logs$|## stdout\b")
_MAPS = {"map", "imap", "imap_unordered", "starmap", "filter"}
_LOOPS = (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _arms(nodes: list[ast.AST]) -> list[tuple[set[ast.AST], set[ast.AST], bool]]:
    """For each `if`: what is in it, what is in its other arm, and whether the function ends in it."""
    found = []
    for node in (n for n in nodes if isinstance(n, (ast.If, ast.IfExp))):
        both = [part if isinstance(part, list) else [part] for part in (node.body, node.orelse)]
        for arm, other in (both, both[::-1]):
            found.append((set(_inside(arm)), set(_inside(other)),
                          bool(arm) and isinstance(arm[-1], (ast.Return, ast.Raise))))
    return found


def _only_one(first: ast.AST, second: ast.AST, arms: list[tuple[set[ast.AST], set[ast.AST], bool]]) -> bool:
    """Only one of the two calls can run."""
    return any(first in arm and (second in other or ends and second not in arm)
               for arm, other, ends in arms)


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    function: str
    line: int
    #: the code that it is about, without its position
    what: str


def _inside(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """These nodes and what is in them, without the functions in them: those run when they are called."""
    todo = list(nodes)
    while todo:
        node = todo.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            todo.extend(ast.iter_child_nodes(node))


def _again(loop: ast.AST) -> list[ast.AST]:
    """What a loop runs more than once."""
    if isinstance(loop, (ast.For, ast.AsyncFor)):
        return list(loop.body)
    if isinstance(loop, ast.While):
        return [loop.test, *loop.body]
    first, *others = loop.generators
    made = [loop.key, loop.value] if isinstance(loop, ast.DictComp) else [loop.elt]
    return [*made, *first.ifs, *others]


class Owner:
    """`sources`: path with `/` -> text. `owners`: the files that may repeat."""

    def __init__(self, sources: Mapping[str, str], owners: Iterable[str] = ()) -> None:
        self.files = [_file(path, text) for path, text in sources.items()]
        self.owners = frozenset(owners)
        self.modules = {f.module: f for f in self.files}
        self.functions = [f for file in self.files for f in file.functions]
        self.by_name = {(f.file.path, f.name): f for f in self.functions}
        self.methods: dict[str, list[_Function]] = {}
        self.classes: dict[str, tuple[_File, ast.ClassDef]] = {}
        for file in self.files:
            for node in file.tree.body:
                if isinstance(node, ast.ClassDef):
                    self.classes[f"{file.module}.{node.name}"] = file, node
                    for part in node.body:
                        if isinstance(part, _FUNCTIONS):
                            self.methods.setdefault(part.name, []).append(
                                self.by_name[file.path, f"{node.name}.{part.name}"])
        self.known: dict[tuple[_Function, ast.AST], _Function | tuple[_Function, str] | None] = {}
        self.body = {f: list(_inside(ast.iter_child_nodes(f.node))) for f in self.functions}
        #: the names in a function and in the functions inside of it
        self.used = {f: {n.id for n in ast.walk(f.node) if isinstance(n, ast.Name)} if f.outer else set()
                     for f in self.functions}
        self.assigned: dict[_Function, dict[str, list[ast.AST]]] = {f: {} for f in self.functions}
        for f, nodes in self.body.items():
            for node in nodes:
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                    for to in getattr(node, "targets", None) or [node.target]:
                        if isinstance(to, ast.Name):
                            self.assigned[f].setdefault(to.id, []).append(node.value)
                elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                    self.assigned[f].setdefault(node.optional_vars.id, []).append(node.context_expr)
        self.runs = self._reach({self.by_name[key] for key in SESSIONS if key in self.by_name})
        changing = {f for f in self.functions if (f.file.path, f.name) == WRITE or any(
            self._gets_a_change(f, node) for node in self.body[f])}
        self.changes = self._reach(changing)
        #: Not through `TRIED`: else one wrong caller of it makes all the others look wrong.
        self.changing = self._reach(changing, self.by_name.get(TRIED))

    # ── names ──

    def full_name(self, f: _Function, node: ast.AST) -> str:
        """`js.next_step` -> `tan.core.jlink_session.next_step`; empty for what is not a plain name."""
        if isinstance(node, ast.Name):
            own = f"{f.file.module}.{node.id}"
            return f.file.imports.get(node.id) or (own if own in self.classes else node.id)
        if isinstance(node, ast.Attribute) and (base := self.full_name(f, node.value)):
            return f"{base}.{node.attr}"
        return ""

    def _class_of(self, f: _Function, node: ast.AST) -> str:
        """The class of an object, from an annotation or from the call that makes it."""
        if isinstance(node, ast.Call):
            name, made = self.full_name(f, node.func), self._called(f, node.func)
            if name in self.classes or not isinstance(made, _Function):
                return name if name in self.classes else ""
            return self._annotated(made.file.functions[0], getattr(made.node, "returns", None))
        if isinstance(node, ast.Attribute):
            file, made = self.classes.get(self._class_of(f, node.value), (None, None))
            field = next((p for p in made.body if isinstance(p, ast.AnnAssign) and isinstance(
                p.target, ast.Name) and p.target.id == node.attr), None) if made else None
            return self._annotated(file.functions[0], field.annotation) if field else ""
        if not isinstance(node, ast.Name):
            return ""
        scope: _Function | None = f
        while scope is not None:
            if isinstance(scope.node, _FUNCTIONS):
                a = scope.node.args
                every = [*a.posonlyargs, *a.args, *a.kwonlyargs]
                if node.id == "self" and every and every[0].arg == "self":
                    return f"{f.file.module}.{scope.name.partition('.')[0]}"
                for one in every:
                    if one.arg == node.id:
                        return self._annotated(scope, one.annotation)
            for value in self.assigned[scope].get(node.id, ()):
                if isinstance(value, ast.Call) and (name := self._class_of(scope, value)):
                    return name
            scope = scope.outer
        return ""

    def _annotated(self, f: _Function, note: ast.AST | None) -> str:
        """`RamSessions`, `"RamSessions | None"`: the class of tan that an annotation names."""
        if isinstance(note, ast.Constant) and isinstance(note.value, str):
            note = ast.parse(note.value, mode="eval").body
        for node in ast.walk(note) if note is not None else ():
            if (name := self.full_name(f, node)) in self.classes:
                return name
        return ""

    def _called(self, f: _Function, node: ast.AST) -> _Function | tuple[_Function, str] | None:
        """The function that `node` names, or `(function, parameter)` when the caller gives it."""
        if (key := (f, node)) not in self.known:
            self.known[key] = None  # for `x = x.next()`
            self.known[key] = self._look_up(f, node)
        return self.known[key]

    def _look_up(self, f: _Function, node: ast.AST) -> _Function | tuple[_Function, str] | None:
        if isinstance(node, ast.Name):
            scope: _Function | None = f
            while scope is not None:
                inner = next((g for g in f.file.functions if g.outer is scope and g is not scope
                              and g.name.rpartition(".")[2] == node.id
                              and (scope.outer is not None or "." not in g.name)), None)
                if inner is not None:
                    return inner
                if node.id in scope.has:
                    return scope, node.id
                scope = scope.outer
        elif isinstance(node, ast.Attribute):
            file, made = self.classes.get(self._class_of(f, node.value), (None, None))
            if made is not None:
                return self.by_name.get((file.path, f"{made.name}.{node.attr}"))
        name = self.full_name(f, node)
        module, _, last = name.rpartition(".")
        if module in self.modules:
            return self.by_name.get((self.modules[module].path, last))
        if name in self.classes:
            return self.by_name.get((self.classes[name][0].path, f"{last}.__init__"))
        if not isinstance(node, ast.Attribute) or module.partition(".")[0] in f.file.imports.values():
            return None  # of the standard library
        same = self.methods.get(node.attr, [])
        return same[0] if len(same) == 1 else None

    # ── who comes to a session? ──

    def _hot(self, f: _Function, node: ast.AST, reach: set, seen: frozenset[str] = frozenset()) -> bool:
        """`node` is a function that comes to a session when somebody calls it."""
        if isinstance(node, ast.Lambda):
            return any(self._calls(f, n, reach) for n in _inside([node.body]))
        if isinstance(node, ast.Call):  # `partial(run, job)`
            return self.full_name(f, node.func).rpartition(".")[2] == "partial" and bool(
                node.args) and self._hot(f, node.args[0], reach, seen)
        if self._called(f, node) in reach:
            return True
        return isinstance(node, ast.Name) and node.id not in seen and any(
            self._hot(f, value, reach, seen | {node.id})
            for value in self.assigned[f].get(node.id, ()) if isinstance(
                value, (ast.Name, ast.Attribute, ast.Lambda, ast.Call)))

    def _calls(self, f: _Function, node: ast.AST, reach: set) -> bool:
        return isinstance(node, ast.Call) and (
            self._hot(f, node.func, reach) or self._maps(f, node, reach))

    def _maps(self, f: _Function, node: ast.Call, reach: set) -> bool:
        """`map(run, jobs)`, `pool.map(run, jobs)`: a loop."""
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        return name in _MAPS and bool(node.args) and self._hot(f, node.args[0], reach)

    def _reach(self, reach: set, but: _Function | None = None) -> set:
        """`reach`, with every function and every parameter that comes to one of these functions. What
        `but` gets does not count."""
        reach = set(reach)
        calls = [(f, n) for f in self.functions for n in self.body[f] if isinstance(n, ast.Call)]
        before = -1
        while len(reach) != before:
            before = len(reach)
            for f, node in calls:
                if self._calls(f, node, reach):
                    reach.add(f)
                    if isinstance(to := self._called(f, node.func), tuple):
                        reach.add(to)
                target = self._called(f, node.func)
                if not isinstance(target, _Function) or target is but:
                    continue
                given = {**dict(zip(target.params, node.args)),
                         **{k.arg: k.value for k in node.keywords if k.arg}}
                reach |= {(target, name) for name, value in given.items()
                          if name in target.has and self._hot(f, value, reach) and name in self.used[target]}
            # A function inside of another one can call its parameter.
            for f, node in calls:
                if isinstance(to := self._called(f, node.func), tuple) and to in reach:
                    reach.add(f)
        return reach

    def _gets_a_change(self, f: _Function, node: ast.AST) -> bool:
        """`node` comes to a session, and hands it a job that changes the board."""
        return self._calls(f, node, self.runs) and any(
            self._is_a_change(f, value, frozenset())
            for value in (*node.args, *(k.value for k in node.keywords)))

    def _is_a_change(self, f: _Function, node: ast.AST, seen: frozenset) -> bool:
        """The job, or its kind; also in a variable, from a function of tan, or as `replace(job, ...)`."""
        if self.full_name(f, node) in _CHANGES:
            return True
        if isinstance(node, ast.IfExp):
            return any(self._is_a_change(f, part, seen) for part in (node.body, node.orelse))
        if isinstance(node, ast.Name):
            scope: _Function | None = f  # the variable can be one of a function around this one
            while scope is not None and node.id not in self.assigned[scope]:
                scope = None if node.id in scope.has else scope.outer
            return scope is not None and (scope, node.id) not in seen and any(
                self._is_a_change(scope, value, seen | {(scope, node.id)})
                for value in self.assigned[scope][node.id])
        if not isinstance(node, ast.Call):
            return False
        name = self.full_name(f, node.func)
        if name == _JOB or name.rpartition(".")[2] == "replace":
            return any(self._is_a_change(f, part, seen)
                       for part in (*node.args[:1], *(k.value for k in node.keywords if k.arg == "kind")))
        to = self._called(f, node.func)
        return isinstance(to, _Function) and to not in seen and any(
            self._is_a_change(to, n.value, seen | {to}) for n in self.body[to]
            if isinstance(n, ast.Return) and n.value is not None)

    # ── the findings ──

    def _finding(self, f: _Function, node: ast.AST, what: str = "") -> Finding:
        return Finding(f.file.path, f.name, node.lineno, what or ast.unparse(node))

    def _others(self) -> list[_Function]:
        return [f for f in self.functions if f.file.path not in self.owners]

    def repeats(self) -> list[Finding]:
        """The calls in a loop that come to a session, and those with which a function comes to itself."""
        found = set()
        for f in self._others():
            for loop in (n for n in self.body[f] if isinstance(n, _LOOPS)):
                found |= {self._finding(f, node) for node in _inside(_again(loop))
                          if self._calls(f, node, self.runs)}
            found |= {self._finding(f, node) for node in self.body[f]
                      if isinstance(node, ast.Call) and self._maps(f, node, self.runs)}
            if f in self.runs:
                found |= {self._finding(f, node) for node in self.body[f] if isinstance(node, ast.Call)
                          and isinstance(to := self._called(f, node.func), _Function)
                          and to in self.runs and self._comes_to(to, f)}
        return sorted(found)

    def _comes_to(self, start: _Function, end: _Function) -> bool:
        seen, todo = set(), [start]
        while todo:
            f = todo.pop()
            if f is end:
                return True
            if f not in seen:
                seen.add(f)
                todo += [to for n in self.body[f] if isinstance(n, ast.Call)
                         and isinstance(to := self._called(f, n.func), _Function) and to in self.runs]
        return False

    def changes_again(self) -> list[Finding]:
        """Each call that comes to a write, a RAM load or a reset when another such call of the same
        function can have run before it. A loop is a repeat, see `repeats`."""
        found = []
        for f in self._others():
            calls = sorted((n for n in self.body[f] if self._calls(f, n, self.changes)
                            or self._gets_a_change(f, n)),
                           key=lambda n: (n.lineno, n.col_offset))
            arms = _arms(self.body[f]) if len(calls) > 1 else []
            found += [self._finding(f, node) for n, node in enumerate(calls)
                      if not all(_only_one(before, node, arms) for before in calls[:n])]
        return sorted(found)

    def changes_in_tried(self) -> list[Finding]:
        """Each call of `TRIED` that gets a function which comes to a write, a RAM load or a reset."""
        return sorted(
            self._finding(f, node, "tried") for f in self.functions for node in self.body[f]
            if isinstance(node, ast.Call) and self._called(f, node.func) is self.by_name.get(TRIED)
            and any(self._hot(f, value, self.changing) or self._makes_a_change(f, value)
                    for value in (*node.args, *(k.value for k in node.keywords))))

    def _makes_a_change(self, f: _Function, node: ast.AST) -> bool:
        """The same for a `lambda` that hands the job over itself."""
        return isinstance(node, ast.Lambda) and any(
            self._gets_a_change(f, n) for n in _inside([node.body]))

    def tried(self) -> set[tuple[str, str]]:
        """(file, function) of each call of `TRIED`."""
        return {(f.file.path, f.name) for f in self.functions for node in self.body[f]
                if isinstance(node, ast.Call) and self._called(f, node.func) is self.by_name.get(TRIED)}

    def rules(self) -> list[Finding]:
        """The use of the rules for repeats, and a number of tries of its own beside a session."""
        near = {f.file.path for f in self.runs if isinstance(f, _Function)}
        found = set()
        for f in self._others():
            for node in self.body[f]:
                if isinstance(node, (ast.Name, ast.Attribute)) and (
                        name := self.full_name(f, node)) in _RULES:
                    found.add(self._finding(f, node, name.rpartition(".")[2]))
                elif f.file.path in near and isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(
                        node.value, ast.Constant) and type(node.value.value) is int and node.value.value > 1:
                    found |= {self._finding(f, node, to.id)
                              for to in getattr(node, "targets", None) or [node.target]
                              if isinstance(to, ast.Name) and _TRIES.search(to.id)}
        return sorted(found)

    def transcripts(self) -> list[Finding]:
        """The folder of the transcripts, or the text in one."""
        return sorted({
            self._finding(f, node, found[0]) for f in self._others()
            for node in self._strings(self.body[f]) if (found := _TRANSCRIPT.search(node.value))})

    @staticmethod
    def _strings(nodes: list[ast.AST]) -> Iterator[ast.Constant]:
        said = {id(n.value) for n in nodes if isinstance(n, ast.Expr)}
        return (n for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                and id(n) not in said)
