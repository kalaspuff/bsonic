"""Smoke test for an installed wheel: standard library and bsonic only, no network.

    python -I scripts/smoke_test.py

The release workflow runs it against every wheel on every platform.
"""

from __future__ import annotations

import platform
import sys
import sysconfig

import bsonic
from bsonic import _core


def main() -> None:
    assert bsonic.__version__ == _core.CORE_VERSION, (_core.CORE_VERSION, bsonic.__version__)
    # The wheel is the one built for this interpreter (version-specific, not abi3).
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    assert (_core.__file__ or "").endswith(f"_core{suffix}"), (_core.__file__, suffix)
    # Free-threaded interpreters keep running without the GIL: an extension that needs it would
    # turn it back on when imported.
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    if free_threaded and sys.version_info >= (3, 13):  # free-threaded builds start at 3.13
        assert not sys._is_gil_enabled(), "importing bsonic turned the GIL on"
    python = sys.version.split()[0] + ("t, without the GIL" if free_threaded else "")
    print(f"bsonic {bsonic.__version__} OK on {platform.system()} {platform.machine()} Python {python}")


if __name__ == "__main__":
    main()
