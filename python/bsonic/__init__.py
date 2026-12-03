"""bsonic: a typed, async MongoDB ORM for Python, powered by a Rust core.

bsonic is at its beginning: this release holds the package, its native module and the tooling
around them. See the README for what exists so far.
"""

from __future__ import annotations

from bsonic._core import __version__ as __version__

__all__ = ["__version__"]
