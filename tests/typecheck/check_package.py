"""What type checkers infer for the package's public names (``scripts/check_typing.py``).

Each ``assert_type`` must hold for pyright, mypy and pyrefly, and each line marked
``# type: ignore[<mypy's code>]`` must be refused by all three.
"""

from __future__ import annotations

from typing import assert_type

import bsonic

assert_type(bsonic.__version__, str)
version: int = bsonic.__version__  # type: ignore[assignment]
