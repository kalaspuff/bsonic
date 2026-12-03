"""Smoke test for an installed wheel: standard library and bsonic only, no network.

    python -I scripts/smoke_test.py

The release workflow runs it against every wheel on every platform.
"""

from __future__ import annotations

import platform
import sys

import bsonic
from bsonic import _core


def main() -> None:
    assert bsonic.__version__ == _core.CORE_VERSION, (_core.CORE_VERSION, bsonic.__version__)
    python = sys.version.split()[0]
    print(f"bsonic {bsonic.__version__} OK on {platform.system()} {platform.machine()} Python {python}")


if __name__ == "__main__":
    main()
