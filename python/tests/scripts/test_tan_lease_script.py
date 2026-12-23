# SPDX-License-Identifier: Apache-2.0
"""`scripts/bench/tan-lease.sh` against a fake `labgrid-client` (tan-cli#1646,
tan-cli#1457).

`hold` acquires a place and writes a 0600 hold record with a private hold nonce.
`acquire --adopt` leases a held place without a release only with that nonce
(`TAN_HOLD_NONCE`), the record's `changed:` still current and this
`<host>/<user>` the single holder. A plain `labgrid-client acquire` hold has no
record and can never be adopted; plain `acquire` refuses any held place."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "bench" / "tan-lease.sh"
PLACE = "e1m-aen-evk-02"
OLD_AT = "2026-12-20 13:40:21.800000"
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
    # Noise on stderr of a SUCCESSFUL show must never be parsed as place data.
    if [ -e "$state/show_noise" ]; then echo "  acquired: intruder/elsewhere" >&2; fi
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
    echo "$*" >> "$state/acquire_argv"
    if [ "$h" != None ]; then echo "place $2 is already acquired by $h" >&2; exit 1; fi
    if [ -e "$state/unmatched" ] && [ "${4:-}" != --allow-unmatched ]; then
        echo "labgrid-client: error: Match $(cat "$state/unmatched") has no matching remote resource" >&2
        exit 1
    fi
    echo "$FAKE_LG_ME" > "$state/holder"
    echo "2026-12-20 13:40:26.700000" > "$state/changed"
    ;;
release)
    echo None > "$state/holder"
    echo "2026-12-20 13:41:00.000000" > "$state/changed"
    ;;
esac
"""


def _run(*argv: str) -> str:
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()


#: The identity tan and the script compare: `uname -n` / the real uid's name.
HOST = _run("uname", "-n") if _POSIX else "host"
ME = f"{HOST}/{_run('id', '-urn')}" if _POSIX else "host/user"
OTHER_NONCE = "ab" * 24


class Bench:
    def __init__(self, tmp_path: Path, holder: str = "None", **knobs: str):
        self.bin, self.state, self.home = tmp_path / "bin", tmp_path / "state", tmp_path / "home"
        for d in (self.bin, self.state, self.home):
            d.mkdir()
        shim = self.bin / "labgrid-client"
        shim.write_text(FAKE_LABGRID, encoding="utf-8")
        shim.chmod(0o755)
        self.knob("holder", holder)
        self.knob("changed", OLD_AT)
        self.knob("calls", "")
        for name, value in knobs.items():
            self.knob(name, value)
        leases = self.home / ".cache" / "alplab-leases"
        self.lease, self.hold_record = leases / f"{PLACE}.lease", leases / f"{PLACE}.hold"

    def knob(self, name: str, value: str) -> None:
        text = value + ("\n" if value and name != "pad" else "")
        (self.state / name).write_text(text, encoding="utf-8")

    def drop(self, name: str) -> None:
        (self.state / name).unlink()

    def calls(self) -> list[str]:
        return (self.state / "calls").read_text(encoding="utf-8").split()

    def holder(self) -> str:
        return (self.state / "holder").read_text(encoding="utf-8").strip()

    def run(self, *args: str, **env_extra: str):
        env = {
            k: v for k, v in os.environ.items() if k not in ("TAN_LEASE_NONCE", "TAN_HOLD_NONCE")
        }
        env.update(
            PATH=f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
            HOME=str(self.home), FAKE_LG_STATE=str(self.state), FAKE_LG_ME=ME, **env_extra,
        )
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, timeout=60,
        )

    def hold(self) -> str:
        return _exported(self.run("hold", PLACE), "TAN_HOLD_NONCE")


def _exported(proc, name: str) -> str:
    assert proc.returncode == 0, proc.stderr
    prefix = f"export {name}="
    assert proc.stdout.startswith(prefix), proc.stdout
    return proc.stdout.strip().removeprefix(prefix)


def _refused(bench: Bench, proc, *needles: str) -> None:
    assert proc.returncode != 0
    assert "tan-lease:" in proc.stderr
    for needle in needles:
        assert needle in proc.stderr
    assert not bench.lease.exists()


def test_a_free_place_is_acquired_and_leased(tmp_path):
    bench = Bench(tmp_path)
    nonce = _exported(bench.run("acquire", PLACE), "TAN_LEASE_NONCE")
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


CONSOLE = f"lab-host/{PLACE}/NetworkSerialPort/console"


@pytest.mark.parametrize("cmd", ["acquire", "hold"])
def test_a_missing_resource_is_refused_and_named_with_the_option(tmp_path, cmd):
    """tan-cli#1707: labgrid's refusal stays the default."""
    bench = Bench(tmp_path, unmatched=CONSOLE)
    proc = bench.run(cmd, PLACE)
    _refused(bench, proc, f"'{CONSOLE}'", f"acquire --allow-unmatched {PLACE}")
    assert "has no matching remote resource" in proc.stderr  # labgrid's own words stay
    assert proc.stdout == ""
    assert bench.calls() == ["acquire"] and not bench.hold_record.exists()


def test_allow_unmatched_leases_a_place_with_a_missing_resource(tmp_path):
    bench = Bench(tmp_path, unmatched=CONSOLE)
    proc = bench.run("acquire", "--allow-unmatched", PLACE)
    nonce = _exported(proc, "TAN_LEASE_NONCE")
    argv = (bench.state / "acquire_argv").read_text(encoding="utf-8")
    assert argv == f"-p {PLACE} acquire --allow-unmatched\n"
    text = bench.lease.read_text(encoding="utf-8")
    assert text == f"place={PLACE}\nnonce={nonce}\nchanged={NEW_AT}\n"


def test_plain_acquire_never_passes_the_option(tmp_path):
    bench = Bench(tmp_path)
    _exported(bench.run("acquire", PLACE), "TAN_LEASE_NONCE")
    argv = (bench.state / "acquire_argv").read_text(encoding="utf-8")
    assert argv == f"-p {PLACE} acquire\n"


@pytest.mark.parametrize("holder", [ME, f"{HOST}/someone-else"], ids=["this-user", "other-user"])
def test_allow_unmatched_still_refuses_a_held_place(tmp_path, holder):
    bench = Bench(tmp_path, holder, unmatched=CONSOLE)
    proc = bench.run("acquire", "--allow-unmatched", PLACE)
    assert proc.returncode != 0 and "already acquired" in proc.stderr
    assert "--allow-unmatched" not in proc.stderr  # the option is no way around a holder
    assert bench.calls() == ["acquire"] and bench.holder() == holder
    assert not bench.lease.exists()


def test_allow_unmatched_still_refuses_an_existing_lease(tmp_path):
    bench = Bench(tmp_path)
    bench.lease.parent.mkdir(parents=True)
    bench.lease.write_text("place=x\nnonce=other\nchanged=y\n", encoding="utf-8")
    proc = bench.run("acquire", "--allow-unmatched", PLACE)
    assert proc.returncode == 1 and "exists" in proc.stderr
    assert bench.calls() == []


@pytest.mark.parametrize(
    "args",
    [
        ("hold", "--allow-unmatched", PLACE),
        ("release", "--allow-unmatched", PLACE),
        ("acquire", "--adopt", "--allow-unmatched", PLACE),
        ("acquire", "--allow-unmatched", "--adopt", PLACE),
        ("acquire", "--allow-unmatched"),
    ],
)
def test_allow_unmatched_belongs_to_a_fresh_acquire_only(tmp_path, args):
    bench = Bench(tmp_path)
    proc = bench.run(*args)
    assert proc.returncode == 2
    assert bench.calls() == []


def test_hold_writes_a_private_record(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    assert bench.calls() == ["acquire", "show"]
    assert stat.S_IMODE(bench.hold_record.stat().st_mode) == 0o600
    assert stat.S_IMODE(bench.hold_record.parent.stat().st_mode) == 0o700
    text = bench.hold_record.read_text(encoding="utf-8")
    assert text == f"place={PLACE}\nhold_nonce={hold_nonce}\nchanged={NEW_AT}\n"
    assert not bench.lease.exists()


def test_hold_adopt_and_both_releases(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    adopt = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    nonce = _exported(adopt, "TAN_LEASE_NONCE")
    assert bench.calls() == ["acquire", "show", "show"]  # one show, no acquire/release
    assert stat.S_IMODE(bench.lease.stat().st_mode) == 0o600
    text = bench.lease.read_text(encoding="utf-8")
    assert f"nonce={nonce}\n" in text and f"changed={NEW_AT}\n" in text and "adopted=1\n" in text

    first = bench.run("release", PLACE, TAN_LEASE_NONCE=nonce, TAN_HOLD_NONCE=hold_nonce)
    assert first.returncode == 0, first.stderr
    assert not bench.lease.exists() and bench.hold_record.exists()
    assert "release" not in bench.calls() and bench.holder() == ME

    second = bench.run("release", PLACE, TAN_HOLD_NONCE=hold_nonce)
    assert second.returncode == 0, second.stderr
    assert not bench.hold_record.exists()
    assert bench.calls()[-1] == "release" and bench.holder() == "None"


def test_adopt_without_a_hold_nonce_is_refused(tmp_path):
    bench = Bench(tmp_path)
    bench.hold()
    _refused(bench, bench.run("acquire", "--adopt", PLACE), "TAN_HOLD_NONCE")


def test_adopt_with_another_hold_nonce_is_refused(tmp_path):
    bench = Bench(tmp_path)
    bench.hold()
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=OTHER_NONCE)
    _refused(bench, proc, "not the nonce")


def test_adopt_after_the_place_changed_hands_is_refused(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    bench.knob("changed", "2026-12-20 13:45:00.000000")  # released + re-acquired since
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc, "released or re-acquired")


def test_a_plain_labgrid_hold_can_never_be_adopted(tmp_path):
    """Same host/user holder, no hold record: the #1457 shape."""
    bench = Bench(tmp_path, ME)
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=OTHER_NONCE)
    _refused(bench, proc, "no hold record")
    assert bench.calls() == []


def test_a_symlinked_hold_record_is_refused(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    real = bench.hold_record.with_name("elsewhere.hold")
    bench.hold_record.rename(real)
    bench.hold_record.symlink_to(real)
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc, "no hold record")


def test_a_hold_record_naming_another_place_is_refused(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    text = bench.hold_record.read_text(encoding="utf-8")
    bench.hold_record.write_text(text.replace(f"place={PLACE}", "place=e1m-aen-evk-01"),
                                 encoding="utf-8")
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc, "not the nonce")
    released = bench.run("release", PLACE, TAN_HOLD_NONCE=hold_nonce)
    assert released.returncode == 1 and bench.holder() == ME


@pytest.mark.parametrize(
    "holder",
    [f"{HOST}/someone-else", f"other-{HOST}/{ME.split('/', 1)[1]}", f"{ME}x", ME[:-1], "None"],
    ids=["other-user", "other-host", "extension", "prefix", "free"],
)
def test_adopt_refuses_any_other_holder(tmp_path, holder):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    bench.knob("holder", holder)
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc, "refusing to adopt")


def test_adopt_refuses_several_acquired_values(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    bench.knob("second_holder", f"{HOST}/someone-else")
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc, "refusing to adopt")


@pytest.mark.parametrize("knobs", [{"pad": "  "}, {"crlf": "1"}, {"crlf": "1", "pad": " \t"}])
def test_hold_and_adopt_tolerate_trailing_whitespace_and_cr(tmp_path, knobs):
    bench = Bench(tmp_path, **knobs)
    hold_nonce = bench.hold()
    _exported(bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce), "TAN_LEASE_NONCE")
    for record in (bench.hold_record, bench.lease):
        text = record.read_text(encoding="utf-8")
        assert f"changed={NEW_AT}\n" in text and "\r" not in text


def test_stderr_of_a_successful_show_is_not_parsed(tmp_path):
    bench = Bench(tmp_path, show_noise="1")
    hold_nonce = bench.hold()
    _exported(bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce), "TAN_LEASE_NONCE")


@pytest.mark.parametrize("args", [("acquire", PLACE), ("acquire", "--adopt", PLACE)])
def test_an_existing_lease_file_is_refused(tmp_path, args):
    bench = Bench(tmp_path, ME)
    bench.lease.parent.mkdir(parents=True)
    bench.lease.write_text("place=x\nnonce=other\nchanged=y\n", encoding="utf-8")
    proc = bench.run(*args, TAN_HOLD_NONCE=OTHER_NONCE)
    assert proc.returncode == 1 and "exists" in proc.stderr
    assert bench.calls() == []
    assert bench.lease.read_text(encoding="utf-8") == "place=x\nnonce=other\nchanged=y\n"


def test_an_existing_hold_record_is_refused(tmp_path):
    bench = Bench(tmp_path)
    bench.hold()
    proc = bench.run("hold", PLACE)
    assert proc.returncode == 1 and "exists" in proc.stderr
    assert bench.calls() == ["acquire", "show"]


def test_a_missing_changed_value_adopts_nothing(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    bench.knob("no_changed", "1")
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc)
    assert "release" not in bench.calls() and bench.holder() == ME


@pytest.mark.parametrize("cmd", ["hold", "acquire"])
def test_a_missing_changed_value_after_a_fresh_acquire_releases_it(tmp_path, cmd):
    bench = Bench(tmp_path, no_changed="1")
    proc = bench.run(cmd, PLACE)
    assert proc.returncode == 1
    assert bench.calls() == ["acquire", "show", "release"]
    assert not bench.lease.exists() and not bench.hold_record.exists()


def test_a_failing_show_names_the_cause(tmp_path):
    bench = Bench(tmp_path)
    hold_nonce = bench.hold()
    bench.knob("show_fail", "1")
    proc = bench.run("acquire", "--adopt", PLACE, TAN_HOLD_NONCE=hold_nonce)
    _refused(bench, proc, "could not connect to coordinator", "failed")


def test_a_hold_is_released_only_with_its_nonce(tmp_path):
    bench = Bench(tmp_path)
    bench.hold()
    proc = bench.run("release", PLACE, TAN_HOLD_NONCE=OTHER_NONCE)
    assert proc.returncode == 1 and "not yours to release" in proc.stderr
    assert bench.hold_record.exists() and bench.holder() == ME


def test_releasing_an_acquired_lease_releases_the_place(tmp_path):
    bench = Bench(tmp_path)
    nonce = _exported(bench.run("acquire", PLACE), "TAN_LEASE_NONCE")
    proc = bench.run("release", PLACE, TAN_LEASE_NONCE=nonce)
    assert proc.returncode == 0, proc.stderr
    assert bench.calls()[-1] == "release"
    assert not bench.lease.exists()
