# SPDX-License-Identifier: Apache-2.0
"""Which code starts J-Link (tan-cli#1693). It reads the syntax tree, so comments and docstrings do not
count. It follows the path of J-Link from the name, the call or the string that has it, through variables,
attributes, results and parameters, also from one file to another, to a start of a program.

What it cannot see: a path that goes through a dictionary, a file or the environment, a call through a
variable, and programs that start J-Link by themselves, such as `west` (`flash_west`)."""
from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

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

#: Where a value has the path from: `OWN`, or the name of a parameter of its function.
Origins = frozenset
OWN = ""
NONE: Origins = frozenset()
ITSELF: Origins = frozenset({OWN})


@dataclass(frozen=True, order=True)
class Start:
    path: str
    function: str
    line: int
    how: str


def _own(node: ast.AST) -> Iterable[ast.AST]:
    """What is in this function, without the functions in it."""
    todo = list(ast.iter_child_nodes(node))
    while todo:
        child = todo.pop()
        yield child
        if not isinstance(child, _FUNCTION):
            todo.extend(ast.iter_child_nodes(child))


@dataclass(eq=False)
class _Function:
    file: _File
    node: ast.AST
    name: str
    #: the function around this one
    outer: _Function | None = None
    has: dict[str, Origins] = field(default_factory=dict)
    returns: Origins = NONE
    #: parameters that get the path from a caller
    given: set[str] = field(default_factory=set)
    params: list[str] = field(default_factory=list)
    nodes: list[ast.AST] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.nodes = [n for n in _own(self.node) if isinstance(
            n, (ast.Assign, ast.AnnAssign, ast.NamedExpr, ast.Call, ast.Return))]
        if isinstance(self.node, _FUNCTION):
            a = self.node.args
            names = [p.arg for p in (*a.posonlyargs, *a.args)]
            self.params = names[1:] if names[:1] in (["self"], ["cls"]) else names
            self.has = {n: frozenset({n}) for n in (*self.params, *(p.arg for p in a.kwonlyargs))}


@dataclass(eq=False)
class _File:
    path: str
    module: str
    tree: ast.Module
    #: a local name -> the full name of what was imported
    imports: dict[str, str] = field(default_factory=dict)
    functions: list[_Function] = field(default_factory=list)
    #: attributes, such as `self.exe`, that get J-Link's path
    attributes: set[str] = field(default_factory=set)

    def called(self, name: str) -> _Function | None:
        return next((f for f in self.functions if f.name.rpartition(".")[2] == name), None)


def _file(path: str, source: str) -> _File:
    module = path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
    file = _File(path, module, ast.parse(source))
    for node in ast.walk(file.tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.partition(".")[0]
                file.imports[a.asname or top] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module:
            file.imports.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})

    def collect(node: ast.AST, prefix: str, outer: _Function) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _FUNCTION):
                new = _Function(file, child, f"{prefix}{child.name}", outer)
                file.functions.append(new)
                collect(child, f"{new.name}.", new)
            else:
                collect(child, f"{prefix}{child.name}." if isinstance(child, ast.ClassDef) else prefix,
                        outer)

    module_body = _Function(file, file.tree, "<module>")
    file.functions.append(module_body)
    collect(file.tree, "", module_body)
    return file


class _Search:
    def __init__(self, sources: Mapping[str, str]) -> None:
        self.files = [_file(path, text) for path, text in sources.items()]
        self.modules = {f.module: f for f in self.files}
        #: the fields that an object gets J-Link's path in when it is made
        self.fields: set[str] = set()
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
        return file.called(name) if module in ("", "self", "cls") else None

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
            if _NAME.match(node.attr) or node.attr in f.file.attributes or node.attr in self.fields:
                return ITSELF
            return self.origins(f, node.value)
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
        scope: _Function | None = f
        while scope is not None:
            if name in scope.has:
                own = scope.has[name]
                if scope is not f:  # a parameter of the function around this one
                    own = ITSELF if OWN in own or own & scope.given else NONE
                return own | (ITSELF if _NAME.match(name) else NONE)
            scope = scope.outer
        return ITSELF if _NAME.match(name) else NONE

    def _arguments(self, target: _Function, node: ast.Call) -> dict[str, ast.AST]:
        return {**dict(zip(target.params, node.args)),
                **{k.arg: k.value for k in node.keywords if k.arg}}

    def _result(self, f: _Function, node: ast.Call) -> Origins:
        module, _, name = self.full_name(f.file, node.func).rpartition(".")
        name = name or getattr(node.func, "attr", "")
        if _FINDER.match(name):
            return ITSELF
        if self._makes_an_object(name):
            return NONE  # one field of it has the path, see `_fields`
        target = self.function(f.file, node.func)
        if target is not None:
            found = target.returns & ITSELF
            for param, value in self._arguments(target, node).items():
                if param in target.returns:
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

    def _assign(self, f: _Function, target: ast.AST, origins: Origins) -> None:
        if isinstance(target, ast.Name) and not origins <= f.has.get(target.id, NONE):
            f.has[target.id] = f.has.get(target.id, NONE) | origins
            self.changed = True
        elif isinstance(target, ast.Attribute) and self._is_given(f, origins) and (
                target.attr not in f.file.attributes):
            f.file.attributes.add(target.attr)
            self.changed = True
        elif isinstance(target, (ast.Tuple, ast.List)):
            for one in target.elts:
                self._assign(f, one, origins)

    @staticmethod
    def _is_given(f: _Function, origins: Origins) -> bool:
        return OWN in origins or bool(origins & f.given)

    @staticmethod
    def _makes_an_object(name: str) -> bool:
        return name.lstrip("_")[:1].isupper() or name == "replace"

    def _fields(self, f: _Function, node: ast.Call) -> None:
        """`FlashPlan(argv=[exe])`: from here on, `.argv` has the path in every file."""
        for keyword in node.keywords:
            if keyword.arg and keyword.arg not in self.fields and (
                    self._is_given(f, self.origins(f, keyword.value))):
                self.fields.add(keyword.arg)
                self.changed = True

    def _pass_on(self, f: _Function, node: ast.Call) -> None:
        if self._makes_an_object(self.full_name(f.file, node.func).rpartition(".")[2]):
            self._fields(f, node)
        target = self.function(f.file, node.func)
        if target is None:
            return
        for param, value in self._arguments(target, node).items():
            if param not in target.given and self._is_given(f, self.origins(f, value)):
                target.given.add(param)
                self.changed = True

    def follow(self) -> None:
        while self.changed:
            self.changed = False
            for f in (f for file in self.files for f in file.functions):
                for node in f.nodes:
                    if isinstance(node, ast.Call):
                        self._pass_on(f, node)
                        continue
                    origins = self.origins(f, node.value)
                    if isinstance(node, ast.Return):
                        if not origins <= f.returns:
                            f.returns |= origins
                            self.changed = True
                    elif origins:
                        for target in getattr(node, "targets", None) or [node.target]:
                            self._assign(f, target, origins)

    # ── the starts ──

    def starts(self) -> list[Start]:
        self.follow()
        return sorted(
            Start(f.file.path, f.name, node.lineno, how)
            for file in self.files for f in file.functions for node in f.nodes
            if isinstance(node, ast.Call) and (how := self._starts(f, node)))

    def _starts(self, f: _Function, node: ast.Call) -> str:
        """The name of the call when it starts a program that is J-Link."""
        full = self.full_name(f.file, node.func)
        module, _, name = full.rpartition(".")
        named = {k.arg: k.value for k in node.keywords}
        if module == "subprocess" and name in _SUBPROCESS:
            programs = [*node.args[:1], named.get("args"), named.get("executable")]
        elif module == "os" and _OS.match(name) or (module, name) in _OTHER:
            programs = [*node.args, *named.values()]
        else:
            return ""
        for argv in [p for p in programs if isinstance(p, (ast.List, ast.Tuple))]:
            programs += argv.elts  # `["sudo", exe]`, `["sh", "-c", f"{exe} ..."]`
        return full if any(self._is_given(f, self.origins(f, p)) for p in programs) else ""


def jlink_starts(sources: Mapping[str, str]) -> list[Start]:
    """`sources`: path with `/` -> text. The module name of a file is its path."""
    return _Search(sources).starts()
