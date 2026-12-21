# SPDX-License-Identifier: Apache-2.0
"""Did Kconfig keep the `CONFIG_*` values the user passed with `-D`? (tan-cli#1649)

Zephyr's Kconfig drops an assignment whose dependencies are not met and only
warns on the configure output; the build goes on. This module compares what was
asked for with the final `.config`. Pure: text in, findings out.

Which define reaches which image follows Zephyr's `cmake/modules/kconfig.cmake`:
without sysbuild only `CONFIG_X` counts; with sysbuild `<image>_CONFIG_X` goes to
that image and a plain `CONFIG_X` to the main application only.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

_DEFINE = re.compile(r"-D([^:=]+)(?::[A-Za-z]+)?=(.*)", re.DOTALL)
_SET = re.compile(r"(CONFIG_\w+)=(.*)")
_NOT_SET = re.compile(r"# (CONFIG_\w+) is not set")
_ASSIGNED = ") was assigned the value '"
#: Longest Kconfig warning paragraph kept, in lines.
_MAX_PARAGRAPH = 200


@dataclass(frozen=True)
class DroppedDefine:
    name: str  # as typed, e.g. `CONFIG_LTO` or `mcuboot_CONFIG_LTO`
    symbol: str  # `CONFIG_LTO`
    requested: str
    got: str | None  # None: no line for the symbol in `.config`


@dataclass(frozen=True)
class KconfigDrop:
    """One "was assigned the value ... but got ..." warning of the configure."""

    symbol: str
    asked: str
    deps: str | None


def parse_dotconfig(text: str) -> dict[str, str]:
    """`CONFIG_X` -> value as spelled; `# CONFIG_X is not set` reads as `n`."""
    out: dict[str, str] = {}
    # Not `splitlines()`: a string value may hold U+2028, U+0085 or a form feed.
    for raw in text.split("\n"):
        line = raw.removesuffix("\r")
        if m := _SET.fullmatch(line):
            out[m.group(1)] = m.group(2)
        elif m := _NOT_SET.fullmatch(line):
            out[m.group(1)] = "n"
    return out


def parse_domains(domains_yaml: str) -> tuple[str, dict[str, str]] | None:
    """`(main image, {image: build dir})` of a sysbuild `domains.yaml`, else None."""
    import yaml  # noqa: PLC0415 -- `import tan.cli` must not pay for it (tan-cli#810)

    try:
        # BaseLoader: every scalar stays text, so an image named `01` keeps its name.
        doc = yaml.load(domains_yaml, Loader=yaml.BaseLoader)
        images = {d["name"]: d["build_dir"] for d in doc["domains"]}
        default = doc["default"]
    except (yaml.YAMLError, KeyError, TypeError, ValueError):
        return None
    texts = (default, *images, *images.values())
    if not all(isinstance(t, str) for t in texts) or default not in images:
        return None
    return default, images


def requested_symbols(
    defines: Iterable[str], image: str | None = None, *, main_app: bool = True
) -> dict[str, tuple[str, str]]:
    """`symbol -> (name as typed, value)` for the normalised `-D` args that reach
    one image. The last `-D` of a name wins. When a main application is given
    both `CONFIG_X` and `<image>_CONFIG_X`, the name sorting last wins, because
    Zephyr walks CMake's sorted cache variables."""
    by_name: dict[str, str] = {}
    for d in defines:
        if m := _DEFINE.fullmatch(d):
            by_name[m.group(1)] = m.group(2)
    out: dict[str, tuple[str, str]] = {}
    for name in sorted(by_name):
        if image is not None and name.startswith(f"{image}_CONFIG_"):
            out[name[len(image) + 1 :]] = (name, by_name[name])
        elif main_app and name.startswith("CONFIG_"):
            out[name] = (name, by_name[name])
    return out


def _unquote(value: str) -> tuple[str, bool]:
    """`(text, was a "..." string)`; CMake itself strips outer single quotes."""
    if len(value) >= 2 and value[0] == value[-1] == "'":
        value = value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r"\\(.)", r"\1", value[1:-1]), True
    return value, False


def _number(text: str, base: int) -> int | None:
    try:
        return int(text, base)
    except ValueError:
        return None


def same_value(requested: str, got: str | None) -> bool:
    """Whether `.config` holds the requested value. An absent symbol equals `n`
    and the empty string. A hex symbol may be spelled with or without `0x`."""
    want, _ = _unquote(requested)
    if got is None:
        return want in ("n", "")
    have, is_string = _unquote(got)
    if want == have:
        return True
    if is_string:
        return False
    base = 16 if have.lower().startswith("0x") or want.lower().startswith("0x") else 10
    number = _number(want, base)
    return number is not None and number == _number(have, base)


def dropped_defines(
    requested: Mapping[str, tuple[str, str]], config: Mapping[str, str]
) -> list[DroppedDefine]:
    return [
        DroppedDefine(name, symbol, value, config.get(symbol))
        for symbol, (name, value) in requested.items()
        if not same_value(value, config.get(symbol))
    ]


class KconfigDropWatcher:
    """Collects Kconfig's dropped-assignment warnings from a build's output.

    `kconfig.py` wraps each warning at 100 columns and ends it with a blank
    line, so lines are joined back into one text. Parsing is left to
    [`parse_kconfig_drop`]: this runs inside the build's output loop."""

    def __init__(self) -> None:
        self._paragraph: list[str] = []
        self._warnings: list[str] = []

    def feed(self, line: str) -> None:
        text = line.strip()
        if text.startswith("warning: "):
            self._flush()
            self._paragraph = [text]
        elif not text or len(self._paragraph) >= _MAX_PARAGRAPH:
            self._flush()
        elif self._paragraph:
            self._paragraph.append(text)

    def _flush(self) -> None:
        text = " ".join(self._paragraph)
        if _ASSIGNED in text:
            self._warnings.append(text)
        self._paragraph = []

    def warnings(self) -> tuple[str, ...]:
        self._flush()
        return tuple(self._warnings)


def parse_kconfig_drop(warning: str) -> KconfigDrop | None:
    """`warning: X (defined at ...) was assigned the value 'y' but got the value
    'n'. Check these unsatisfied dependencies: <deps>. See http...`. Split on the
    fixed phrases in order, not by regex: this text can be long, and a
    backtracking pattern is quadratic or worse on it."""
    name, _, rest = warning.removeprefix("warning: ").partition(" (")
    _, assigned, rest = rest.partition(_ASSIGNED)
    asked, got, rest = rest.partition("' but got the value '")
    if not (name and assigned and got):
        return None
    _, _, rest = rest.partition("'. Check these unsatisfied dependencies: ")
    deps, see, _ = rest.partition(". See http")
    return KconfigDrop(f"CONFIG_{name}", asked, deps if see else None)


def unsatisfied_dependencies(drop: DroppedDefine, warnings: Iterable[str]) -> str | None:
    """Kconfig's own dependency text for `drop`, out of ONE image's configure
    output. None when it printed none, or more than one different text."""
    asked, _ = _unquote(drop.requested)
    seen = (parse_kconfig_drop(w) for w in warnings)
    texts = {
        k.deps for k in seen if k and k.symbol == drop.symbol and same_value(asked, k.asked)
    }
    return texts.pop() if len(texts) == 1 else None


def dropped_define_message(
    core_id: str, image: str | None, drop: DroppedDefine, deps: str | None
) -> str:
    where = f"core `{core_id}`" + (f", image `{image}`" if image else "")
    got = (
        f"`{drop.symbol}={drop.got}`"
        if drop.got is not None
        else f"no `{drop.symbol}` (not set, or not defined for this build)"
    )
    message = (
        f"{where}: `-D {drop.name}={drop.requested}` was not applied; "
        f"the final `zephyr/.config` has {got}."
    )
    return f"{message} Kconfig's unsatisfied dependencies: {deps}" if deps else message
