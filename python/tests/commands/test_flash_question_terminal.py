# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the question of `tan flash` about the programs of the board, at a real terminal. The
whole command in its own process, with `fake_board_jlink.py` as J-Link."""
from __future__ import annotations

import io
import os
import re
import select
import time

import pytest

from tan.commands import flash_options
from tests.commands.detached_jlink import WAIT_S, posix
from tests.commands.test_flash_detached import _codes, write  # noqa: F401 -- a fixture

PROMPT = b"Continue? Type yes."


class _Screen:
    """The other side of the terminal: what a person sees and types."""

    def __init__(self, fd: int) -> None:
        self.fd, self.text = fd, b""

    def _more(self) -> bool:
        """`False` when tan has closed its side."""
        if not select.select([self.fd], [], [], 0.05)[0]:
            return True
        try:
            new = os.read(self.fd, 4096)
        except OSError:  # Linux: nobody has the terminal open any more
            return False
        self.text += new
        return bool(new)

    def until(self, what) -> None:
        end = time.monotonic() + WAIT_S
        while not what():
            assert time.monotonic() < end, self.text.decode()
            if not self._more():
                time.sleep(0.01)


@posix
@pytest.mark.parametrize("typed, code", [(b"yes\n", 0), (b"no\n", 1), (b"\x03", 130)],
                         ids=["yes", "no", "Ctrl-C"])
def test_the_question_at_a_real_terminal(write, typed, code):  # noqa: F811
    write.go()  # J-Link does not wait in the middle of the write
    write.what = "ask"
    ours, theirs = os.openpty()
    try:
        write.start("tty", stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True)
        os.close(theirs)
        screen = _Screen(ours)
        screen.until(lambda: PROMPT in screen.text)
        assert write.kinds() == ["id", "read"] and write.records() == []
        os.write(ours, typed)
        screen.until(lambda: write.tan.poll() is not None)
        while select.select([ours], [], [], 0)[0] and screen._more():
            pass
    finally:
        os.close(ours)
    said = re.sub(r"\s+", " ", screen.text.decode())
    assert write.tan.returncode == code, said
    assert "Traceback" not in said and said.count("Continue?") == 1
    assert ("write" in write.kinds()) == (code == 0)
    if code == 0:
        write.complete()
    else:
        assert write.kinds() == ["id", "read"] and write.records() == [] and write.sessions == []
        if code == 130:  # the message starts on its own line, also behind the `^C` of the terminal
            assert re.search(r"stops: (\^C)?\r?\n", screen.text.decode()), screen.text
        assert ("because the answer was not yes" if code == 1 else "wrote nothing") in said
    # The lock is free: the next flash starts at once.
    write.what, before = "write", write.kinds()
    write.env["TAN_TEST_WAIT_S"] = "0"
    again, envelope = write.again()
    assert again == 0 and "flash.probe-busy" not in _codes(envelope), envelope
    assert len(write.kinds()) > len(before)
    write.complete()


def test_a_ctrl_c_before_tan_waits_for_the_answer_also_ends_the_line(monkeypatch):
    class Screen(io.StringIO):
        def flush(self):  # the question is on the screen, and the wait has not started
            raise KeyboardInterrupt

    screen = Screen()
    monkeypatch.setattr(flash_options.sys, "stderr", screen)
    with pytest.raises(KeyboardInterrupt):
        flash_options.OldDataAnswer((), True, terminal=True).ask("Continue? ")
    assert screen.getvalue() == "Continue? \n"
