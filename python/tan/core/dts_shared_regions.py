# SPDX-License-Identifier: Apache-2.0
"""The memory that a Zephyr build uses by its address only, read from `zephyr.dts` (tan-cli#1734).
Pure: no IO.

An ELF file does not show a buffer that has no section, such as the RPMsg memory of alp-sdk's
`aen-alp-rpc`. The devicetree of the build names it: the chosen node `zephyr,ipc-shm`, and the
`memory-region` of the enabled nodes. Nothing else is counted, so a region that is only declared
does not stop a run.

This reads the form that Zephyr writes, with all includes, labels and overlays resolved. Anything
else gives `problem`: the caller then says that it cannot tell, and keeps what it knows from the
ELF file."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_TOKEN = re.compile(
    r"(?P<skip>\s+|/\*.*?\*/|//[^\n]*)"
    r'|(?P<tok>"(?:\\.|[^"\\])*"|&\{[^{}]*\}|[{};=<>\[\]()]|(?!/\*)[^\s{};=<>\[\]()"]+)',
    re.DOTALL,
)
_PUNCTUATION = ("<", ">", ",")


class _Strange(Exception):
    pass


@dataclass(frozen=True)
class DtsRegions:
    """`ranges`: `[start, end)` as the CPU sees them. `problem`: why some may be missing."""

    ranges: tuple[tuple[int, int], ...] = ()
    problem: str | None = None


@dataclass
class _Node:
    name: str
    parent: _Node | None = None
    #: property name -> the tokens of its value
    props: dict[str, list[str]] = field(default_factory=dict)
    children: dict[str, _Node] = field(default_factory=dict)


def _tokens(text: str) -> list[str]:
    found, at = [], 0
    while at < len(text):
        match = _TOKEN.match(text, at)
        if match is None:
            raise _Strange("it has a comment or a string without an end")
        if match.lastgroup == "tok":
            found.append(match.group())
        at = match.end()
    return found


def _parse(text: str) -> tuple[_Node, list[_Node], dict[str, _Node]]:
    """The root, every node, and the nodes by label."""
    root: _Node | None = None
    nodes: list[_Node] = []
    labels: dict[str, _Node] = {}
    stack: list[_Node] = []
    words: list[str] = []
    for token in _tokens(text):
        if token == "{":
            if not words:
                raise _Strange("it has a node without a name")
            *marks, name = words
            if stack:
                node = stack[-1].children.get(name)
                if node is None:
                    node = stack[-1].children[name] = _Node(name, stack[-1])
                    nodes.append(node)
            elif name == "/":
                if root is None:
                    root = _Node(name)
                    nodes.append(root)
                node = root
            else:
                raise _Strange(f"it has the node {name[:40]} outside the root node")
            labels.update((m[:-1], node) for m in marks if m.endswith(":"))
            stack.append(node)
            words = []
        elif token == "}":
            if words or not stack:
                raise _Strange("its braces or semicolons do not match")
            stack.pop()
        elif token == ";":
            if words and stack:
                cut = words.index("=") if "=" in words else len(words)
                if not cut or any(w.startswith("/") for w in words[:cut]):
                    raise _Strange("it has a property or a directive that tan does not know")
                stack[-1].props[words[cut - 1]] = words[cut + 1 :]
            words = []
        else:
            words.append(token)
    if stack or words or root is None:
        raise _Strange("it ends in the middle, or has no root node")
    return root, nodes, labels


def _numbers(value: list[str]) -> list[int]:
    try:
        found = [int(t, 0) for t in value if t not in _PUNCTUATION]
    except ValueError as err:
        raise _Strange("it has an address or a size that is not a number") from err
    if not all(0 <= number <= 0xFFFFFFFF for number in found):
        raise _Strange("it has a cell outside 0..0xFFFFFFFF")
    return found


def _cells(node: _Node, name: str, default: int) -> int:
    if name not in node.props:
        return default
    found = _numbers(node.props[name])
    if len(found) != 1 or not 0 <= found[0] <= 4:
        raise _Strange(f"it has a {name} that tan cannot use")
    return found[0]


def _number(cells: list[int]) -> int:
    value = 0
    for cell in cells:
        value = value << 32 | cell
    return value


def _rows(value: list[int], widths: tuple[int, ...], what: str) -> list[list[int]]:
    step = sum(widths)
    if not all(widths) or not value or len(value) % step:
        raise _Strange(f"it has a {what} that does not fit its #address-cells and #size-cells")
    rows = []
    for start in range(0, len(value), step):
        row, at = [], start
        for width in widths:
            row.append(_number(value[at : at + width]))
            at += width
        rows.append(row)
    return rows


def _translate(address: int, node: _Node) -> int:
    """`address` of a child of `node` as the CPU sees it. As Zephyr does it: a node without
    `ranges`, with an empty one, or with none that has the address changes nothing."""
    while node.parent is not None:
        if value := node.props.get("ranges"):
            widths = (_cells(node, "#address-cells", 2), _cells(node.parent, "#address-cells", 2),
                      _cells(node, "#size-cells", 1))
            for child, parent, size in _rows(_numbers(value), widths, "ranges"):
                if child <= address < child + size:
                    address += parent - child
                    break
        node = node.parent
    return address


def _spans(node: _Node) -> list[tuple[int, int]]:
    """Every entry of the `reg` of `node`."""
    parent = node.parent
    if parent is None or "reg" not in node.props:
        raise _Strange(f"the memory region {node.name[:40]} has no reg")
    widths = (_cells(parent, "#address-cells", 2), _cells(parent, "#size-cells", 1))
    found = []
    for address, size in _rows(_numbers(node.props["reg"]), widths, "reg"):
        if not size:
            raise _Strange(f"the memory region {node.name[:40]} has a size of 0")
        start = _translate(address, parent)
        found.append((start, start + size))
    return found


def _targets(
    value: list[str], root: _Node, labels: dict[str, _Node], phandles: dict[int, _Node]
) -> list[_Node]:
    """The nodes that a property names: `&label`, `&{/path}`, `"/path"` or a phandle number."""
    found = []
    for token in value:
        if token in _PUNCTUATION:
            continue
        node: _Node | None = None
        if token.startswith(("&{", '"')):
            path = token[2:-1] if token.startswith("&") else token[1:-1]
            node = root
            for part in filter(None, path.split("/")):
                node = node.children.get(part) if node else None
            if not path.startswith("/"):
                node = None
        elif token.startswith("&"):
            node = labels.get(token[1:])
        else:
            node = phandles.get(_numbers([token])[0])
        if node is None:
            raise _Strange(f"tan cannot find the node that {token[:40]} names")
        found.append(node)
    if not found:
        raise _Strange("it has a reference to a memory region that names no node")
    return found


def shared_regions(text: str) -> DtsRegions:
    """The ranges of the `zephyr,ipc-shm` chosen node and of every `memory-region` of an enabled
    node. The status of the region itself does not matter: the program gets its address anyway."""
    ranges: list[tuple[int, int]] = []
    problem = None
    try:
        if not text.lstrip().startswith("/dts-v1/;"):
            raise _Strange("it does not start with /dts-v1/")
        root, nodes, labels = _parse(text)
        phandles = {
            _numbers(n.props["phandle"])[0]: n for n in nodes if _numbers(n.props.get("phandle", []))
        }
        chosen = root.children.get("chosen")
        wanted = [chosen.props["zephyr,ipc-shm"]] if chosen and "zephyr,ipc-shm" in chosen.props else []
        wanted += [
            n.props["memory-region"] for n in nodes
            if "memory-region" in n.props and n.props.get("status", ['"okay"']) in (['"okay"'], ['"ok"'])
        ]
        for value in wanted:
            # One strange region must not hide the others.
            try:
                for node in _targets(value, root, labels, phandles):
                    ranges += _spans(node)
            except _Strange as err:
                problem = problem or str(err)
    except _Strange as err:
        problem = str(err)
    return DtsRegions(tuple(sorted(set(ranges))), problem)
