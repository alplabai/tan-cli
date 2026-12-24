# SPDX-License-Identifier: Apache-2.0
"""A J-Link probe on USB with its own clock (tan-cli#1731). It leaves USB some time after a
J-Link that was stopped or crashed, and comes back later (`TIMES`). A session that starts in between, or
runs until then, would be cut off: `bad` has each of them."""
from __future__ import annotations

from types import SimpleNamespace

from tan.commands import flash_cmd, jlink_notes, jlink_runner
from tan.core.jlink_probe import JLinkProbe

LEAVES_S, AWAY_S = 3.0, 1.2
#: When it leaves, and for how long. Measured: about 3 s, and back after 5.5 s at the latest; but only
#: 9 stops were measured, and none during a write. So one is much later.
TIMES = {"3.0": (LEAVES_S, AWAY_S), "3.1": (3.1, 1.2), "back at 5.5": (3.1, 2.4), "late": (8.5, 1.2)}
SERIAL = "000999000001"


class Probe:
    #: The time that one session takes.
    SESSION_S = 0.5

    def __init__(self, monkeypatch, *, visible=True, times=TIMES["3.0"]) -> None:
        self.leaves, self.away = times
        self.now, self.visible = 1_700_000_000.0, visible
        self.stops: list[float] = []
        self.starts: list[tuple[str, float]] = []
        self.bad: list[tuple[str, float]] = []
        self.info = JLinkProbe("3-4.3", SERIAL)
        for module in (jlink_runner, jlink_notes):
            monkeypatch.setattr(module, "_sleep", self.passes)
        monkeypatch.setattr(jlink_runner, "_clock", lambda: self.now)
        monkeypatch.setattr(jlink_notes, "time", SimpleNamespace(time=lambda: self.now))
        monkeypatch.setattr(flash_cmd, "enumerate_jlinks", self.on_usb)

    def passes(self, seconds: float) -> None:
        self.now += seconds

    def on_usb(self) -> list[JLinkProbe]:
        away = any(self.leaves <= self.now - s < self.leaves + self.away for s in self.stops)
        return [] if away or not self.visible else [self.info]

    def stopped(self, seconds_ago: float = 0.0) -> None:
        self.stops.append(self.now - seconds_ago)

    def starts_one(self, what: str) -> None:
        self.starts.append((what, self.now))
        since = [self.now - s for s in self.stops]
        if any(0 <= s < self.leaves + self.away for s in since):
            self.bad.append((what, round(min(since), 2)))
        self.now += self.SESSION_S

    def bad_on_the_board(self) -> list[tuple[str, float]]:
        """Without the lists of the probes, which do not touch the board. tan looks at the record of
        an earlier write only after the first one."""
        return [b for b in self.bad if b[0] != "list"]

    def watches(self, monkeypatch) -> None:
        """Every session that `flash_cmd._spawn_jlink` starts now, also the write and the list of
        the probes."""
        real = flash_cmd._spawn_jlink

        def spawn(argv, script, *a, **k):
            self.starts_one("list" if "ShowEmuList" in script else
                            "write" if "loadbin" in script else "read")
            return real(argv, script, *a, **k)

        monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
