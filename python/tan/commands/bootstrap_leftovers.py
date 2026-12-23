# SPDX-License-Identifier: Apache-2.0
"""Delete what an earlier, interrupted `tan bootstrap` left under the toolchain
root. A dry run only records it (tan-cli#1716)."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from tan.core import toolchain_provision

if TYPE_CHECKING:  # bootstrap_cmd imports THIS module, so no runtime import back
    from tan.commands.bootstrap_cmd import Runner


def _delete_leftovers(runner: Runner, root: Path, pattern: str) -> None:
    """Delete tan's own leftover directories that match `pattern`; a dry run
    only records them. Never raises."""
    # Late import: `bootstrap_cmd` imports this module, so a top-level import
    # would be circular.
    from tan.commands.bootstrap_cmd import _native

    try:
        for candidate in root.glob(pattern):
            try:
                if candidate.is_dir():
                    runner.outside.add(_native(candidate), "deleted, a leftover of an earlier tan run")
                    if not runner.dry_run:
                        shutil.rmtree(candidate)
            except OSError:
                pass
    except OSError:
        pass


def reclaim_sdk_credential_wreckage(runner: Runner, root: Path) -> None:
    """Delete any private netrc a tan before tan-cli#1556 staged for `west sdk
    install` and could not clean up (SIGKILL, power loss). tan stages none any
    more, so nothing found here can be live; this only stops old secrets
    lingering under the toolchain root. Never raises."""
    _delete_leftovers(runner, root, toolchain_provision.netrc_scratch_glob_pattern())


def reclaim_toolchain_wreckage(runner: Runner, root: Path, leaf: str) -> None:
    """Best-effort cleanup of a PRIOR interrupted attempt's `.tmp-*` sibling,
    before a new one starts. Never raises, and only ever touches a name
    matching `wreckage_glob_pattern` -- nothing else under this root ever
    produces that suffix, so this can never delete a directory tan did not
    create for exactly this purpose. Applied even under `$ALP_TOOLCHAIN_ROOT`
    (`adopted`): the naming pattern itself is proof of provenance, unlike a
    bare unstamped `store_dir`, which is NOT reclaimed under an adopted root
    -- see `bootstrap_cmd._finish_toolchain_install`.
    """
    _delete_leftovers(runner, root, toolchain_provision.wreckage_glob_pattern(leaf))
