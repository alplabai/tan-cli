# SPDX-License-Identifier: Apache-2.0
"""`scripts/bench/tan-lease.sh acquire` against a fake `labgrid-client`
(tan-cli#1646, tan-cli#1457).

A place this user already holds is adopted without a release, so it is never
unreserved; another holder is refused and nothing is written."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "bench" / "tan-lease.sh"
PLACE = "e1m-aen-evk-02"

pytestmark = pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None,
    reason="the labgrid-client shim is a #!/bin/sh file that needs an executable bit",
)

#: `show` prints labgrid 26's shape; `acquire`/`release` log and flip the holder.
FAKE_LABGRID = """#!/bin/sh
state="$FAKE_LG_STATE"
echo "$*" >> "$state/calls"
case "$3" in
show)
    printf "Place '%s':\\n  acquired: %s\\n  acquired resources:\\n  changed: %s\\n" \\
        "$2" "$(cat "$state/holder")" "$(cat "$state/changed")"
    ;;
acquire)
    [ "$(cat "$state/holder")" = None ] || { echo "place is already acquired" >&2; exit 1; }
    echo "$FAKE_LG_ME" > "$state/holder"
    echo "2026-12-20 13:40:26.700000" > "$state/changed"
    ;;
release)
    echo None > "$state/holder"
    ;;
esac
"""


def _me() -> str:
    def run(*argv: str) -> str:
        return subprocess.run(argv, capture_output=True, text=True, check=True).stdout.strip()

    return f"{run('uname', '-n')}/{run('id', '-urn')}"


def _acquire(tmp_path: Path, holder: str):
    bin_dir, state, home = tmp_path / "bin", tmp_path / "state", tmp_path / "home"
    for d in (bin_dir, state, home):
        d.mkdir()
    shim = bin_dir / "labgrid-client"
    shim.write_text(FAKE_LABGRID, encoding="utf-8")
    shim.chmod(0o755)
    (state / "holder").write_text(holder + "\n", encoding="utf-8")
    (state / "changed").write_text("2026-12-20 13:40:21.800000\n", encoding="utf-8")
    (state / "calls").write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "FAKE_LG_STATE": str(state),
        "FAKE_LG_ME": _me(),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT), "acquire", PLACE],
        capture_output=True, text=True, env=env, timeout=60,
    )
    calls = (state / "calls").read_text(encoding="utf-8").split()
    lease = home / ".cache" / "alplab-leases" / f"{PLACE}.lease"
    return proc, calls, lease


def test_a_free_place_is_acquired_and_leased(tmp_path):
    proc, calls, lease = _acquire(tmp_path, "None")
    assert proc.returncode == 0, proc.stderr
    assert "acquire" in calls and "release" not in calls
    assert proc.stdout.startswith("export TAN_LEASE_NONCE=")
    assert "changed=2026-12-20 13:40:26.700000" in lease.read_text(encoding="utf-8")


def test_a_place_this_user_holds_is_adopted_without_a_release(tmp_path):
    proc, calls, lease = _acquire(tmp_path, _me())
    assert proc.returncode == 0, proc.stderr
    assert "acquire" not in calls and "release" not in calls
    assert "adopting" in proc.stderr
    nonce = proc.stdout.strip().removeprefix("export TAN_LEASE_NONCE=")
    text = lease.read_text(encoding="utf-8")
    assert f"nonce={nonce}\n" in text
    # The lease binds the CURRENT acquisition, which adopting did not change.
    assert "changed=2026-12-20 13:40:21.800000" in text


@pytest.mark.parametrize("holder", ["otherhost/someone", "alplab-gw/another-user"])
def test_a_place_held_by_anyone_else_is_refused(tmp_path, holder):
    proc, calls, lease = _acquire(tmp_path, holder)
    assert proc.returncode == 1
    assert holder in proc.stderr and "refusing" in proc.stderr
    assert "acquire" not in calls and "release" not in calls
    assert not lease.exists()
