# SPDX-License-Identifier: Apache-2.0
"""Which code starts J-Link (tan-cli#1693). It reads the syntax tree, so comments and docstrings do not
count. It follows the path of J-Link from the name, the call or the string that has it, through variables,
attributes, results and parameters, also from one file to another, to a start of a program. When a helper
gets the program as an argument, the finding is the call that hands J-Link to it, not the helper.

What it cannot see: a path that goes through a dictionary, a comprehension, a file or the environment, a
call through a variable, a method whose name more than one class has, an argument by position of a
dataclass, and programs that start J-Link by themselves, such as `west` (`flash_west`)."""
from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache, cached_property
from pathlib import Path
from types import MappingProxyType

#: A variable, an attribute or a parameter with the path of J-Link.
_NAME = re.compile(r"_?j_?link(_?(exe|path|bin|binary|program|tool|cmd|command|argv|commander))?$", re.I)
#: A function that finds it, for example `resolve_jlink`.
_FINDER = re.compile(r"(find|resolve|which|get|locate)_\w*(jlink|commander)\w*$", re.I)
#: A string that is a program or a shell command: `C:/x/JLink.exe -device ...`, `cd x && exec JLinkExe`.
#: Not a sentence that names J-Link.
_PROGRAM = re.compile(
    r"(^|[;&|(]\s*|\bexec\s+)\s*[\"']?([^\s\"']*[/\\])?jlink(exe|gdbserver\w*|rttlogger\w*)?(\.exe)?"
    r"($|[\s\"';&|)])", re.I)
_SUBPROCESS = {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"}
_OS = re.compile(r"(system|popen|startfile|posix_spawnp?|exec[lv]p?e?|spawn[lv]p?e?)$")
_OTHER = {("pty", "spawn"), ("asyncio", "create_subprocess_exec"), ("asyncio", "create_subprocess_shell")}
_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
#: `flash_cmd._execute` gives a plan with a script to the J-Link code, and starts every other one.
_PLAN, _SCRIPT = "FlashPlan", "jlink_script"

#: Where a value has the path from: `OWN`, or `(function, parameter)`.
Origins = frozenset
OWN = ""
NONE: Origins = frozenset()
ITSELF: Origins = frozenset({OWN})


@dataclass(frozen=True, order=True)
class Start:
    path: str
    function: str
    line: int
    #: the call, as the code has it
    call: str


# ── the code: read and parsed once in a test process, and never changed ─────

PYTHON = Path(__file__).resolve().parents[2]


@cache
def _texts(folder: str) -> Mapping[str, str]:
    return MappingProxyType({
        path.relative_to(PYTHON).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted((PYTHON / folder).rglob("*.py"))})


def real_sources(*folders: str) -> dict[str, str]:
    """The files of these folders: path with `/` -> text. The dictionary belongs to the caller."""
    return {path: text for folder in folders for path, text in _texts(folder).items()}


def _own(node: ast.AST) -> Iterable[ast.AST]:
    """What is in this function, without the functions in it."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        yield child
        if not isinstance(child, _FUNCTION):
            todo.extend(ast.iter_child_nodes(child))


@dataclass(frozen=True, eq=False)
class _Function:
    """The searches share it, so what a search finds out belongs in the search and not in here."""

    file: _File
    node: ast.AST
    name: str
    #: the function around this one
    outer: _Function | None = None

    @cached_property
    def params(self) -> tuple[str, ...]:
        """Those that can come by position, without `self`."""
        if not isinstance(self.node, _FUNCTION):
            return ()
        names = tuple(p.arg for p in (*self.node.args.posonlyargs, *self.node.args.args))
        return names[1:] if names[:1] in (("self",), ("cls",)) else names

    @cached_property
    def names(self) -> tuple[str, ...]:
        """All parameters."""
        return (*self.params, *(p.arg for p in self.node.args.kwonlyargs)) if isinstance(
            self.node, _FUNCTION) else ()

    @cached_property
    def body(self) -> tuple[ast.AST, ...]:
        return tuple(_own(self.node))

    @cached_property
    def calls(self) -> tuple[ast.Call, ...]:
        return tuple(n for n in self.body if isinstance(n, ast.Call))

    @cached_property
    def nodes(self) -> tuple[ast.AST, ...]:
        """What can move a path."""
        return tuple(n for n in self.body if isinstance(n, (
            ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr, ast.Call, ast.Return, ast.For)))

    @cached_property
    def used(self) -> frozenset[str]:
        """The names in this function and in the functions inside of it."""
        return frozenset(n.id for n in ast.walk(self.node) if isinstance(n, ast.Name))

    @cached_property
    def assigned(self) -> Mapping[str, tuple[ast.AST, ...]]:
        """What the variables of this function get."""
        found: dict[str, tuple[ast.AST, ...]] = {}
        for node in self.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                for to in getattr(node, "targets", None) or [node.target]:
                    if isinstance(to, ast.Name):
                        found[to.id] = (*found.get(to.id, ()), node.value)
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                name = node.optional_vars.id
                found[name] = (*found.get(name, ()), node.context_expr)
        return MappingProxyType(found)


@dataclass(frozen=True, eq=False)
class _File:
    path: str
    module: str
    tree: ast.Module
    #: a local name -> the full name of what was imported
    imports: Mapping[str, str]

    @cached_property
    def functions(self) -> tuple[_Function, ...]:
        """The first one is the module itself."""
        found = [_Function(self, self.tree, "<module>")]

        def collect(node: ast.AST, prefix: str, outer: _Function) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, _FUNCTION):
                    new = _Function(self, child, f"{prefix}{child.name}", outer)
                    found.append(new)
                    collect(child, f"{new.name}.", new)
                else:
                    collect(child, f"{prefix}{child.name}." if isinstance(child, ast.ClassDef) else prefix,
                            outer)

        collect(self.tree, "", found[0])
        return tuple(found)

    def called(self, name: str) -> _Function | None:
        """A function, or the `__init__` of a class."""
        return next((f for f in self.functions if f.name.rpartition(".")[2] == name), None) or next(
            (f for f in self.functions if f.name == f"{name}.__init__"), None)


def _parse(path: str, source: str) -> _File:
    module = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
    tree, imports = ast.parse(source), {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.partition(".")[0]
                imports[a.asname or top] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
    return _File(path, module, tree, MappingProxyType(imports))


@cache
def _real_file(path: str) -> _File:
    return _parse(path, _texts(path.partition("/")[0])[path])


def _file(path: str, source: str) -> _File:
    """An unchanged file of tan is parsed only once. Planted text never comes from there."""
    if _texts(path.partition("/")[0]).get(path) == source:
        return _real_file(path)
    return _parse(path, source)


class _Search:
    def __init__(self, sources: Mapping[str, str], trusted: str) -> None:
        self.files = [_file(path, text) for path, text in sources.items()]
        self.trusted = trusted
        self.modules = {f.module: f for f in self.files}
        self.functions = [f for file in self.files for f in file.functions]
        #: what each function has the path in, and what it returns
        self.has = {f: {n: frozenset({(f, n)}) for n in f.names} for f in self.functions}
        self.returns = dict.fromkeys(self.functions, NONE)
        #: attributes, such as `self.exe`, that get J-Link's path, for each file
        self.attributes: dict[_File, dict[str, Origins]] = {file: {} for file in self.files}
        #: the methods of all classes by name, for a call on an object of another file
        self.methods: dict[str, list[_Function]] = {}
        for f in self.functions:
            if "." in f.name and isinstance(f.node, _FUNCTION) and f.outer is f.file.functions[0]:
                self.methods.setdefault(f.name.rpartition(".")[2], []).append(f)
        #: the fields that an object gets J-Link's path in when it is made
        self.fields: dict[str, Origins] = {}
        self.changed = True

    # ── names ──

    def full_name(self, file: _File, node: ast.AST) -> str:
        """`sp.Popen` -> `subprocess.Popen`; empty for what is not a plain name."""
        if isinstance(node, ast.Name):
            return file.imports.get(node.id, node.id)
        if isinstance(node, ast.Attribute) and (base := self.full_name(file, node.value)):
            return f"{base}.{node.attr}"
        return ""

    def function(self, file: _File, node: ast.AST) -> _Function | None:
        module, _, name = self.full_name(file, node).rpartition(".")
        if module in self.modules:
            return self.modules[module].called(name)
        if isinstance(node, ast.Name) or module in ("self", "cls"):
            found = file.called(name) if module in ("", "self", "cls") else None
            if found is not None or isinstance(node, ast.Name):
                return found
        if not isinstance(node, ast.Attribute) or module.partition(".")[0] in file.imports.values():
            return None  # of the standard library
        same = self.methods.get(node.attr, [])
        return same[0] if len(same) == 1 else None

    # ── where has it J-Link's path from? ──

    def origins(self, f: _Function, node: ast.AST | None) -> Origins:
        if node is None or isinstance(node, (ast.Compare, ast.Lambda, ast.Dict)):
            return NONE
        if isinstance(node, ast.Constant):
            return ITSELF if isinstance(node.value, str) and _PROGRAM.search(node.value) else NONE
        if isinstance(node, ast.Name):
            return self._name(f, node.id)
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "sys":
                return NONE  # `sys.executable` is no field of tan
            if _NAME.match(node.attr):
                return ITSELF
            known = self.attributes[f.file].get(node.attr, NONE) | self.fields.get(node.attr, NONE)
            return known or self.origins(f, node.value)
        if isinstance(node, ast.Call):
            return self._result(f, node)
        if isinstance(node, (ast.List, ast.Tuple)):  # an argv: the program comes first
            return self.origins(f, node.elts[0]) if node.elts else NONE
        if isinstance(node, ast.JoinedStr):
            return self._text(f, node)
        if isinstance(node, ast.IfExp):
            return self.origins(f, node.body) | self.origins(f, node.orelse)
        found = NONE
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                found |= self.origins(f, child)
        return found

    def _text(self, f: _Function, node: ast.JoinedStr) -> Origins:
        """`f"{exe} -device ..."` is a command, and `f"J-Link is {exe}."` is a message."""
        text, found = "", NONE
        for part in node.values:
            here = self.origins(f, part.value) if isinstance(part, ast.FormattedValue) else NONE
            found |= here
            text += "JLinkExe" if here else str(getattr(part, "value", "")) if isinstance(
                part, ast.Constant) else "_"
        return (found or ITSELF) if _PROGRAM.search(text) else NONE

    def _name(self, f: _Function, name: str) -> Origins:
        if _NAME.match(name):
            return ITSELF
        scope: _Function | None = f
        while scope is not None:
            if name in self.has[scope]:
                return self.has[scope][name]
            scope = scope.outer
        return NONE

    def _arguments(self, target: _Function, node: ast.Call) -> dict[str, ast.AST]:
        return {**dict(zip(target.params, node.args)),
                **{k.arg: k.value for k in node.keywords if k.arg}}

    def _result(self, f: _Function, node: ast.Call) -> Origins:
        module, _, name = self.full_name(f.file, node.func).rpartition(".")
        name = name or getattr(node.func, "attr", "")
        if _FINDER.match(name):
            return ITSELF
        if self._makes_an_object(name):
            return NONE  # one field of it has the path, see `_call`
        target = self.function(f.file, node.func)
        if target is not None:
            found = self.returns[target] & ITSELF
            for param, value in self._arguments(target, node).items():
                if (target, param) in self.returns[target]:
                    found |= self.origins(f, value)
            return found
        if module == "subprocess":
            return NONE
        # `str(exe)`, `os.fspath(exe)`, `" ".join(argv)`, `text.format(exe)`
        found = self.origins(f, node.func.value) if isinstance(node.func, ast.Attribute) else NONE
        for value in (*node.args, *(k.value for k in node.keywords)):
            found |= self.origins(f, value)
        return found

    # ── where does it go? ──

    def _add(self, to: dict[str, Origins], name: str, origins: Origins) -> None:
        if not origins <= to.get(name, NONE):
            to[name] = to.get(name, NONE) | origins
            self.changed = True

    def _assign(self, f: _Function, target: ast.AST, origins: Origins) -> None:
        if isinstance(target, ast.Name):
            self._add(self.has[f], target.id, origins)
        elif isinstance(target, ast.Attribute):
            self._add(self.attributes[f.file], target.attr, origins)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for one in target.elts:
                self._assign(f, one, origins)

    @staticmethod
    def _makes_an_object(name: str) -> bool:
        return name.lstrip("_")[:1].isupper() or name == "replace"

    def _call(self, f: _Function, node: ast.Call) -> None:
        if self._makes_an_object(self.full_name(f.file, node.func).rpartition(".")[2]):
            for keyword in node.keywords:  # `FlashPlan(argv=[exe])`: `.argv` has it in every file
                if keyword.arg:
                    self._add(self.fields, keyword.arg, self.origins(f, keyword.value))
        elif isinstance(node.func, ast.Attribute) and node.func.attr in ("append", "extend", "insert"):
            for value in node.args:
                self._assign(f, node.func.value, self.origins(f, value))

    def _follow(self) -> None:
        while self.changed:
            self.changed = False
            for f in self.functions:
                for node in f.nodes:
                    if isinstance(node, ast.Call):
                        self._call(f, node)
                    elif isinstance(node, ast.For):
                        several = node.iter.elts if isinstance(node.iter, (ast.List, ast.Tuple)) else [
                            node.iter]
                        for one in several:
                            self._assign(f, node.target, self.origins(f, one))
                    elif isinstance(node, ast.Return):
                        if not (origins := self.origins(f, node.value)) <= self.returns[f]:
                            self.returns[f] |= origins
                            self.changed = True
                    elif origins := self.origins(f, node.value):
                        for target in getattr(node, "targets", None) or [node.target]:
                            self._assign(f, target, origins)

    # ── the starts ──

    def starts(self) -> list[Start]:
        """The calls that hand J-Link to a start. From there back through the parameters."""
        self._follow()
        found: set[Start] = set()
        reach: set[tuple[_Function, str]] = set()  # these parameters come to a start
        calls = [(f, n) for f in self.functions if f.file.path != self.trusted for n in f.calls]
        while True:
            before = len(reach)
            for f, node in calls:
                for value in self._programs(f, node, reach):
                    origins = self.origins(f, value)
                    reach |= origins - ITSELF
                    if OWN in origins:
                        found.add(Start(f.file.path, f.name, node.lineno, ast.unparse(node)))
            if len(reach) == before:
                return sorted(found)

    def _programs(
        self, f: _Function, node: ast.Call, reach: set[tuple[_Function, str]],
    ) -> list[ast.AST | None]:
        """What this call starts, by itself or through the function that it calls."""
        module, _, name = self.full_name(f.file, node.func).rpartition(".")
        named = {k.arg: k.value for k in node.keywords}
        if module == "subprocess" and name in _SUBPROCESS:
            programs = [*node.args[:1], named.get("args"), named.get("executable")]
        elif module == "os" and _OS.match(name) or (module, name) in _OTHER:
            programs = [*node.args, *named.values()]
        elif name in (_PLAN, "replace"):
            return self._plan(name, node, named)
        else:
            target = self.function(f.file, node.func)
            programs = [] if target is None else [
                value for param, value in self._arguments(target, node).items() if (target, param) in reach]
        for argv in [p for p in programs if isinstance(p, (ast.List, ast.Tuple))]:
            programs += argv.elts  # `["sudo", exe]`, `["sh", "-c", f"{exe} ..."]`
        return programs

    @staticmethod
    def _plan(name: str, node: ast.Call, named: Mapping[str | None, ast.AST]) -> list[ast.AST | None]:
        """A plan without a J-Link script is a start of its program."""
        script = named.get(_SCRIPT)
        without = isinstance(script, ast.Constant) and not script.value  # `None` or `""`
        if script is not None and not without:
            return []
        if name == "replace" and without:
            return [ast.Constant("JLinkExe")]  # a J-Link plan loses its script
        argv = named.get("argv") or (node.args[0] if name == _PLAN and node.args else None)
        if name == "replace" and isinstance(argv, ast.Tuple) and argv.elts and isinstance(
                argv.elts[0], ast.Starred):
            return []  # `(*plan.argv, "--more")` keeps the program of its plan
        return [argv]


def jlink_starts(sources: Mapping[str, str], trusted: str = "") -> list[Start]:
    """`sources`: path with `/` -> text. The module name of a file is its path. `trusted`: the file that may
    start J-Link; handing J-Link to it is no finding."""
    return _Search(sources, trusted).starts()
