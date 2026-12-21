# SPDX-License-Identifier: Apache-2.0
"""`scripts/bench/tan-lease.sh` against a fake `labgrid-client` (tan-cli#1646,
tan-cli#1457).

Plain `acquire` still refuses any held place. `acquire --adopt <changed>` leases
a place this `<host>/<user>` holds only with proof of the acquisition: the
`changed:` value it recorded must still be labgrid's. An adopted lease's
`release` leaves the labgrid place acquired."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "bench" / "tan-lease.sh"
PLACE = "e1m-aen-evk-02"
HELD_AT = "2026-12-20 13:40:21.800000"
NEW_AT = "2026-12-20 13:40:26.700000"

_POSIX = os.name == "posix" and shutil.which("bash") is not None
pytestmark = pytest.mark.skipif(
    not _POSIX,
    reason="the labgrid-client shim is a #!/bin/sh file that needs an executable bit",
)

#: `show` prints labgrid 26's place block (the real lines, including `allowed:`,
#: `reservation:` and an `Acquired resource 'swd'` block); `acquire` refuses a held
#: place like labgrid does; every call is logged. Knobs are files in `$FAKE_LG_STATE`.
FAKE_LABGRID = r"""#!/bin/sh
state="$FAKE_LG_STATE"
echo "$3" >> "$state/calls"
h="$(cat "$state/holder")"
case "$3" in
show)
    if [ -e "$state/show_fail" ]; then echo "could not connect to coordinator" >&2; exit 1; fi
    if [ -e "$state/crlf" ]; then eol="$(printf '\r')"; else eol=""; fi
    pad="$(cat "$state/pad" 2>/dev/null || true)"
    echo "Place '$2':$eol"
    echo "  comment: AEN EVK slot 2$eol"
    echo "  matches:$eol"
    echo "    alplab-gw/$2/NetworkUSBDebugger/swd$eol"
    echo "  acquired: $h$pad$eol"
    if [ -e "$state/second_holder" ]; then echo "  acquired: $(cat "$state/second_holder")$eol"; fi
    echo "  acquired resources:$eol"
    if [ "$h" != None ]; then echo "    alplab-gw/$2/NetworkUSBDebugger/swd/NetworkUSBDebugger$eol"; fi
    echo "  allowed: $FAKE_LG_ME$eol"
    echo "  created: 2026-07-03 14:22:14.112250$eol"
    if [ ! -e "$state/no_changed" ]; then echo "  changed: $(cat "$state/changed")$pad$eol"; fi
    echo "  reservation: None$eol"
    echo "Acquired resource 'swd' (alplab-gw/$2/NetworkUSBDebugger/swd/NetworkUSBDebugger):$eol"
    echo "  {'acquired': '$h',$eol"
    echo "   'avail': True,$eol"
    echo "   'params': {'busnum': 3, 'path': '3-4.2'}}$eol"
    ;;
acquire)
    if [ "$h" != None ]; then echo "place $2 is already acquired by $h" >&2; exit 1; fi
    echo "$FAKE_LG_ME" > "$state/holder"
    echo "2026-12-20 13:40:26.700000" > "$state/changed"
    ;;
release)
    echo None > "$state/holder"
    ;;
esac
"""


def _run(*argv: str) -> str:
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()


#: The identity tan and the script compare: `uname -n` / the real uid's name.
HOST = _run("uname", "-n") if _POSIX else "host"
ME = f"{HOST}/{_run('id', '-urn')}" if _POSIX else "host/user"


class Bench:
    def __init__(self, tmp_path: Path, holder: str, **knobs: str):
        self.bin, self.state, self.home = tmp_path / "bin", tmp_path / "state", tmp_path / "home"
        for d in (self.bin, self.state, self.home):
            d.mkdir()
        shim = self.bin / "labgrid-client"
        shim.write_text(FAKE_LABGRID, encoding="utf-8")
        shim.chmod(0o755)
        self.knob("holder", holder)
        self.knob("changed", HELD_AT)
        self.knob("calls", "")
        for name, value in knobs.items():
            self.knob(name, value)
        self.lease = self.home / ".cache" / "alplab-leases" / f"{PLACE}.lease"

    def knob(self, name: str, value: str) -> None:
        (self.state / name).write_text(value + ("\n" if value and name != "pad" else ""),
                                       encoding="utf-8")

    def calls(self) -> list[str]:
        return (self.state / "calls").read_text(encoding="utf-8").split()

    def run(self, *args: str, nonce: str | None = None):
        env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(self.home),
            "FAKE_LG_STATE": str(self.state),
            "FAKE_LG_ME": ME,
        }
        if nonce is not None:
            env["TAN_LEASE_NONCE"] = nonce
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60,
        )


def _nonce(proc) -> str:
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("export TAN_LEASE_NONCE=")
    return proc.stdout.strip().removeprefix("export TAN_LEASE_NONCE=")


def test_a_free_place_is_acquired_and_leased(tmp_path):
    bench = Bench(tmp_path, "None")
    nonce = _nonce(bench.run("acquire", PLACE))
    assert bench.calls() == ["acquire", "show"]
    text = bench.lease.read_text(encoding="utf-8")
    assert f"nonce={nonce}\n" in text and f"changed={NEW_AT}\n" in text
    assert "adopted" not in text


def test_plain_acquire_still_refuses_a_place_this_user_holds(tmp_path):
    bench = Bench(tmp_path, ME)
    proc = bench.run("acquire", PLACE)
    assert proc.returncode != 0
    assert bench.calls() == ["acquire"]
    assert not bench.lease.exists()


def test_adopt_with_the_acquisitions_changed_value_leases_without_a_release(tmp_path):
    bench = Bench(tmp_path, ME)
    nonce = _nonce(bench.run("acquire", "--adopt", HELD_AT, PLACE))
    assert bench.calls() == ["show"]  # one show, no acquire, no release
    text = bench.lease.read_text(encoding="utf-8")
    assert f"nonce={nonce}\n" in text and f"changed={HELD_AT}\n" in text
    assert "adopted=1\n" in text


@pytest.mark.parametrize("proof", ["2026-12-20 13:40:21.799999", NEW_AT, " "])
def test_adopt_without_the_right_proof_is_refused(tmp_path, proof):
    """Same host/user holder and no lease file, but not this acquisition."""
    bench = Bench(tmp_path, ME)
    proc = bench.run("acquire", "--adopt", proof, PLACE)
    assert proc.returncode != 0 and "tan-lease:" in proc.stderr
    assert "acquire" not in bench.calls() and "release" not in bench.calls()
    assert not bench.lease.exists()


def test_adopt_with_no_proof_argument_is_a_usage_error(tmp_path):
    bench = Bench(tmp_path, ME)
    proc = bench.run("acquire", "--adopt", PLACE)
    assert proc.returncode == 2 and "usage:" in proc.stderr
    assert bench.calls() == [] and not bench.lease.exists()


def _other_holders() -> list[str]:
    user = ME.split("/", 1)[1]
    return [
        f"{HOST}/someone-else",  # another user on this host
        f"other-{HOST}/{user}",  # this user on another host
        f"{ME}x",  # an extension of our holder
        ME[:-1],  # a prefix of it
        "None",
    ]


@pytest.mark.parametrize("index", range(5))
def test_adopt_refuses_any_other_holder(tmp_path, index):
    holder = _other_holders()[index]
    bench = Bench(tmp_path, holder)
    proc = bench.run("acquire", "--adopt", HELD_AT, PLACE)
    assert proc.returncode == 1 and "refusing to adopt" in proc.stderr
    assert bench.calls() == ["show"]
    assert not bench.lease.exists()


def test_adopt_refuses_several_acquired_values(tmp_path):
    bench = Bench(tmp_path, ME, second_holder=f"{HOST}/someone-else")
    proc = bench.run("acquire", "--adopt", HELD_AT, PLACE)
    assert proc.returncode == 1 and "refusing to adopt" in proc.stderr
    assert not bench.lease.exists()


@pytest.mark.parametrize("knobs", [{"pad": "  "}, {"crlf": "1"}, {"crlf": "1", "pad": " \t"}])
def test_adopt_tolerates_trailing_whitespace_and_cr(tmp_path, knobs):
    bench = Bench(tmp_path, ME, **knobs)
    _nonce(bench.run("acquire", "--adopt", HELD_AT + "\r", PLACE))
    text = bench.lease.read_text(encoding="utf-8")
    assert f"changed={HELD_AT}\n" in text and "\r" not in text


@pytest.mark.parametrize("args", [("acquire", PLACE), ("acquire", "--adopt", HELD_AT, PLACE)])
def test_an_existing_lease_file_is_refused(tmp_path, args):
    bench = Bench(tmp_path, ME)
    bench.lease.parent.mkdir(parents=True)
    bench.lease.write_text("place=x\nnonce=other\nchanged=y\n", encoding="utf-8")
    proc = bench.run(*args)
    assert proc.returncode == 1 and "exists" in proc.stderr
    assert bench.calls() == []
    assert bench.lease.read_text(encoding="utf-8") == "place=x\nnonce=other\nchanged=y\n"


def test_a_missing_changed_value_adopts_nothing(tmp_path):
    bench = Bench(tmp_path, ME, no_changed="1")
    proc = bench.run("acquire", "--adopt", HELD_AT, PLACE)
    assert proc.returncode == 1
    assert bench.calls() == ["show"]  # and the held place is not released
    assert not bench.lease.exists()


def test_a_missing_changed_value_after_a_fresh_acquire_releases_it(tmp_path):
    bench = Bench(tmp_path, "None", no_changed="1")
    proc = bench.run("acquire", PLACE)
    assert proc.returncode == 1
    assert bench.calls() == ["acquire", "show", "release"]
    assert not bench.lease.exists()


def test_a_failing_show_names_the_cause(tmp_path):
    bench = Bench(tmp_path, ME, show_fail="1")
    proc = bench.run("acquire", "--adopt", HELD_AT, PLACE)
    assert proc.returncode == 1
    assert "tan-lease:" in proc.stderr and "could not connect to coordinator" in proc.stderr
    assert not bench.lease.exists()


def test_releasing_an_adopted_lease_keeps_the_labgrid_place(tmp_path):
    bench = Bench(tmp_path, ME)
    nonce = _nonce(bench.run("acquire", "--adopt", HELD_AT, PLACE))
    proc = bench.run("release", PLACE, nonce=nonce)
    assert proc.returncode == 0, proc.stderr
    assert "release" not in bench.calls()
    assert not bench.lease.exists()
    assert (bench.state / "holder").read_text(encoding="utf-8").strip() == ME


def test_releasing_an_acquired_lease_releases_the_place(tmp_path):
    bench = Bench(tmp_path, "None")
    nonce = _nonce(bench.run("acquire", PLACE))
    proc = bench.run("release", PLACE, nonce=nonce)
    assert proc.returncode == 0, proc.stderr
    assert bench.calls()[-1] == "release"
    assert not bench.lease.exists()
