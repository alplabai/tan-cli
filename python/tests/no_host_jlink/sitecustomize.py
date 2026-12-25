# SPDX-License-Identifier: Apache-2.0
"""No `tan` that a test starts finds the J-Link software or the probes of the host (tan-cli#1712).

`tests/child_guard.py` puts this folder first on the `PYTHONPATH` of every child process, so Python
loads this file at the start. It changes two functions when a child imports their modules. tan itself
has no switch for this. Nothing is imported here: most children are not tan."""
import importlib.util
import sys


def _no_probes(root=None):
    # The real one says None ("cannot enumerate") on macOS and Windows.
    return [] if root or sys.platform.startswith("linux") else None


_CHANGES = {
    "tan.core.jlink_binary": {"_install_roots": lambda env, platform: []},
    "tan.core.jlink_probe": {"enumerate_jlinks": _no_probes},
}


class _Finder:
    def find_spec(self, name, path=None, target=None):
        changes = _CHANGES.pop(name, None)
        if changes is None:
            return None
        spec = importlib.util.find_spec(name)  # asks this finder again, which now says None
        if spec is None:
            return None
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            vars(module).update(changes)

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, _Finder())
