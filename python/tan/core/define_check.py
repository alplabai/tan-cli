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
_KCONFIG_DROP = re.compile(
    r"warning: (?P<name>\w+) \(.*?was assigned the value '(?P<asked>.*?)' but got the value"
    r" '.*?'\.(?: Check these unsatisfied dependencies: (?P<deps>.*?)\. See http)?"
)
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
    for raw in text.splitlines():
        line = raw.strip()
        if m := _SET.fullmatch(line):
            out[m.group(1)] = m.group(2)
        elif m := _NOT_SET.fullmatch(line):
            out[m.group(1)] = "n"
    return out


def parse_domains(domains_yaml: str) -> tuple[str, dict[str, str]] | None:
    """`(main image, {image: build dir})` of a sysbuild `domains.yaml`, else None."""
    import yaml  # noqa: PLC0415 -- `import tan.cli` must not pay for it (tan-cli#810)

    try:
        doc = yaml.safe_load(domains_yaml)
        images = {d["name"]: d["build_dir"] for d in doc["domains"]}
        default = str(doc["default"])
    except (yaml.YAMLError, KeyError, TypeError):
        return None
    if default not in images or not all(isinstance(v, str) for kv in images.items() for v in kv):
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
    line, so lines are joined back into a paragraph before matching."""

    def __init__(self) -> None:
        self._paragraph: list[str] = []
        self._drops: list[KconfigDrop] = []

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
        if self._paragraph and (m := _KCONFIG_DROP.match(" ".join(self._paragraph))):
            self._drops.append(KconfigDrop(f"CONFIG_{m['name']}", m["asked"], m["deps"]))
        self._paragraph = []

    def drops(self) -> tuple[KconfigDrop, ...]:
        self._flush()
        return tuple(self._drops)


def unsatisfied_dependencies(drop: DroppedDefine, seen: Iterable[KconfigDrop]) -> str | None:
    """Kconfig's own dependency text for `drop`. None when it printed none, or
    when two sysbuild images printed different ones: the output does not say
    which image a warning belongs to."""
    asked, _ = _unquote(drop.requested)
    texts = {k.deps for k in seen if k.symbol == drop.symbol and same_value(asked, k.asked)}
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
