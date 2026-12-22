# SPDX-License-Identifier: Apache-2.0
"""The part of the board repeat test that decides whether a run was good (tan-cli#1693).

`board_repeat_test.py` runs `tan`; this module only reads what `tan` reported and starts nothing.
A value that is missing, or not of the expected type, is "not known" and never counts as good.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

#: The J-Link sessions a run needs, as `kind` in `data.connection.attempts`, in this order.
NEEDED_SESSIONS = {"connections": ("identify",), "ram": ("ram-load",),
                   "flash": ("mram-write", "read")}

OK, FAILED, MISMATCH = "ok", "failed", "read-back mismatch"


# ── reading what tan reported ───────────────────────────────────────────────


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]] | None:
    """A list that holds only objects, else `None`: one odd row makes the list unusable."""
    if isinstance(value, list) and all(isinstance(v, dict) for v in value):
        return value
    return None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _match(pattern: str, value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _address(value: Any) -> int | None:
    return int(value, 16) if _match(r"0x[0-9A-Fa-f]{1,16}", value) else None


def _sha256(value: Any) -> str | None:
    return value.lower() if _match(r"[0-9A-Fa-f]{64}", value) else None


def file_sha256(path: Any) -> str | None:
    if not isinstance(path, (str, Path)):  # `open` takes a number for one of our own open files
        return None
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except (OSError, ValueError):
        return None


def parse_envelope(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and "exitCode" in value else None


def issue_codes(envelope: Any, severity: str | None = None) -> list[str]:
    return [i["code"] for i in _rows(_dict(envelope).get("issues")) or []
            if isinstance(i.get("code"), str) and severity in (None, i.get("severity"))]


def entries_of(envelope: Any) -> list[dict[str, Any]] | None:
    return _rows(_dict(_dict(envelope).get("data")).get("entries"))


def chip_id(value: Any) -> str | None:
    """A SW-DP ID a chip can answer with: all zeros or all ones means that none did."""
    text = _match(r"0x[0-9A-Fa-f]{8}", value)
    return None if text is None or int(text, 16) in (0, 0xFFFFFFFF) else text.upper()


def board_ids(kind: str, envelope: Any) -> dict[str, str | None]:
    """Which chip and probe answered: `{chip, serial, usbPath}`, `None` where tan does not say."""
    data = _dict(_dict(envelope).get("data"))
    if kind == "connections":
        rows = [(_dict(data.get("identity")).get("dpidr"), _dict(data.get("probe")))]
    else:
        rows = [(_dict(e.get("jlink")).get("dpidr"), _dict(e.get("probe")))
                for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
    found = [{"chip": chip_id(chip), "serial": _match(r".+", probe.get("serial")),
              "usbPath": _match(r".+", probe.get("usbPath"))} for chip, probe in rows]
    if not found or any(f != found[0] for f in found):
        return {"chip": None, "serial": None, "usbPath": None}
    return found[0]


def hidden_retries(kind: str, envelope: Any) -> int | None:
    """How often tan repeated a J-Link session in this run, or `None` when that is not known.

    Only a complete `data.connection.attempts` counts: it must also hold every session this
    kind of run needs, or tan ran J-Link somewhere without listing it."""
    data = _dict(_dict(envelope).get("data"))
    attempts = _rows(_dict(data.get("connection")).get("attempts"))
    if not attempts:
        return None
    if any(not _match(r"(?s).+", a.get("session")) or not isinstance(a.get("kind"), str)
           or _count(a.get("attempt")) is None for a in attempts):
        return None
    kinds = iter(a["kind"] for a in attempts)
    if not all(needed in kinds for needed in NEEDED_SESSIONS[kind]):  # `in` moves `kinds` on
        return None
    return sum(1 for a in attempts if a["attempt"] > 1)


def transcript_paths(value: Any) -> Iterator[str]:
    """Every transcript file the JSON names, in order."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("transcriptPath", "transcript") and isinstance(item, str):
                yield item
            else:
                yield from transcript_paths(item)
    elif isinstance(value, list):
        for item in value:
            yield from transcript_paths(item)


def jlink_facts(text: str) -> tuple[set[str], set[str], set[str]]:
    """`(versions, firmware strings, probe serial numbers)` in one transcript."""
    versions = re.findall(r"^(?:SEGGER J-Link Commander|DLL version) (V\d+\.\d+[a-z]?)\b", text, re.M)
    firmware = re.findall(r"^Firmware: (.+?)\s*$", text, re.M)
    serials = re.findall(r"^S/N: (\d+)\s*$", text, re.M)
    return set(versions), {without_serials(f) for f in firmware}, set(serials)


def without_serials(text: str) -> str:
    """`text` without any number that is long enough to be a serial number. Paths stay whole."""
    return re.sub(r"(?<![\w/\\.\-])\d{6,}(?![\w/\\.\-])", "<number>", text)


# ── judging a run ───────────────────────────────────────────────────────────


@dataclass
class Image:
    """What one flash project writes, as tan's preview named it."""

    project: str
    statuses: dict[str, str]  # entry -> status
    sizes: dict[int, int]  # address -> bytes
    hashes: dict[int, str]  # address -> SHA-256; without the part tan signs anew each time
    rows: list[dict[str, Any]]  # to print


def _statuses(entries: list[dict[str, Any]]) -> dict[str, str] | None:
    pairs = [(e.get("id"), e.get("status")) for e in entries]
    if not all(isinstance(a, str) and isinstance(b, str) for a, b in pairs):
        return None
    return dict(pairs) if len(dict(pairs)) == len(pairs) else None


def _writes(entries: list[dict[str, Any]]) -> dict[int, dict[str, Any]] | None:
    """`{address: row}` of everything the entries write. `signed` marks the boot list that tan
    signs itself: its file exists only while the flash runs."""
    out: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if entry.get("status") == "skipped":
            continue
        plan = _dict(entry.get("plan"))
        atoc = _dict(plan.get("atoc"))
        rows = _rows(plan.get("writes"))
        if not rows:
            return None
        for row in rows:
            address = _address(row.get("address"))
            if address is None or address in out or _count(row.get("size")) is None:
                return None
            signed = atoc.get("signedByTan") is True and _address(atoc.get("address")) == address
            out[address] = {**row, "signed": signed}
    return out or None


def read_image(project: str, envelope: Any) -> Image | None:
    """The preview (`--dry-run`) of one flash project, or `None` when it leaves anything open."""
    entries = entries_of(envelope)
    if not entries or _dict(envelope).get("ok") is not True or _dict(envelope).get("command") != "flash":
        return None
    if "flash.preview-sign-skipped" in issue_codes(envelope):  # the boot list is not in the preview
        return None
    statuses, writes = _statuses(entries), _writes(entries)
    if statuses is None or writes is None or set(statuses.values()) - {"ok", "skipped"}:
        return None
    hashes: dict[int, str] = {}
    for address, row in writes.items():
        digest = file_sha256(row.get("path"))
        if digest is not None:
            hashes[address] = digest
        elif not row["signed"]:
            return None
    if not hashes:
        return None
    return Image(project, statuses, {a: r["size"] for a, r in writes.items()}, hashes,
                 list(writes.values()))


def judge(kind: str, returncode: int, envelope: Any, image: Image | None = None,
          previous: dict[int, str] | None = None) -> tuple[str, str, dict[int, str]]:
    """`(result, reason, what the flash now holds)` for a run that ended by itself."""
    if envelope is None:
        return FAILED, "tan printed no JSON result", {}
    if envelope.get("command") != ("probe" if kind == "connections" else "flash"):
        return FAILED, "the JSON result belongs to another command", {}
    if "flash.readback-mismatch" in issue_codes(envelope):
        return MISMATCH, "the board does not hold the image that was written", {}
    code = envelope.get("exitCode")
    if returncode != 0 or envelope.get("ok") is not True or code != 0 or isinstance(code, bool):
        return FAILED, "tan reported an error", {}
    if board_ids(kind, envelope)["chip"] is None:
        return FAILED, "tan reported success but no chip ID", {}
    if kind == "connections":
        if _dict(envelope.get("data")).get("verb") == "identify":
            return OK, "", {}
        return FAILED, "the JSON result belongs to another command", {}
    if kind == "ram":
        done = [e for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
        if done and all(e.get("status") == "ok" and e.get("method") == "ram_run"
                        and _dict(e.get("ram")).get("loaded") is True for e in done):
            return OK, "", {}
        return FAILED, "tan reported success but no program loaded into RAM", {}
    if image is None:
        return FAILED, "the image is not known", {}
    return _judge_flash(entries_of(envelope) or [], image, previous or {})


def _judge_flash(entries: list[dict[str, Any]], image: Image,
                 previous: dict[int, str]) -> tuple[str, str, dict[int, str]]:
    """Exactly the planned parts were written, read back in a new J-Link session, match the image
    (compared here, not only by tan) and differ from what the flash before left there."""
    writes = _writes(entries)
    if _statuses(entries) != image.statuses:
        return FAILED, "tan did not flash the parts that its preview named", {}
    if writes is None or {a: w["size"] for a, w in writes.items()} != image.sizes:
        return FAILED, "tan did not write what its preview named", {}
    held: dict[int, str] = {}
    for entry in entries:
        if entry.get("status") == "skipped":
            continue
        jlink = _dict(entry.get("jlink"))
        readback, fresh = _dict(jlink.get("readback")), _dict(jlink.get("freshReadback"))
        if fresh.get("state") == "differs":
            return MISMATCH, "a second read-back after the reset gave different data", {}
        for region in _rows(readback.get("regions")) or []:
            address = _address(region.get("address"))
            expected, actual = _sha256(region.get("sha256Expected")), _sha256(region.get("sha256Actual"))
            if region.get("match") is False or (expected and actual and expected != actual):
                return MISMATCH, "the board does not hold the image that was written", {}
            if (address is None or address in held or expected is None or actual is None
                    or region.get("match") is not True
                    or _count(region.get("size")) != image.sizes.get(address)):
                return FAILED, "the read-back is incomplete", {}
            held[address] = actual
        # J-Link may answer a read inside the write session from its cache.
        if (readback.get("ok") is not True or fresh.get("state") != "verified"
                or jlink.get("verification") != "readback-verified"):
            return FAILED, "the flash was not confirmed by a read-back in a new session", held
    if set(held) != set(image.sizes):
        return FAILED, "the flash was not read back completely", held
    for address, actual in held.items():
        now = file_sha256(writes[address].get("path"))
        if now is None and not writes[address]["signed"]:
            return FAILED, "an image file is gone, so the read-back cannot be checked", held
        if now not in (None, actual) or image.hashes.get(address, actual) != actual:
            return FAILED, "an image file changed during the test", held
        if previous.get(address) == actual:
            return FAILED, "this flash changed nothing, so it proves no write", held
    return OK, "", held
