"""Smoke test for an installed wheel: standard library and bsonic only, no network.

    python -I scripts/smoke_test.py [3.14t]

The release workflow runs it against every wheel on every platform. The optional argument is the
interpreter the wheel was built for (``3.12``, ``3.14t``): the test fails on another one, so that
an environment created with the wrong interpreter cannot pass for that wheel's test.

Besides importing the native module, it checks what the wheel ships (``py.typed``, the stubs, the
usage guide and the ``bsonic`` command) and writes, reads, queries and aggregates models on the
in-memory MongoDB, which exercises the native module's encoding, decoding, query engine and
asyncio bridge without a server.
"""

from __future__ import annotations

import asyncio
import platform
import subprocess
import sys
import sysconfig
from importlib import resources
from pathlib import Path

import bsonic
from bsonic import Attr, _core, field


class Address(bsonic.Document):
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str] = field(min_length=1)
    visits: Attr[int] = field(default=0, ge=0)
    tags: Attr[set[str]] = field(default_factory=set)
    address: Attr[Address | None] = field(default=None)
    version: Attr[str] = bsonic.version()


async def models() -> None:
    """Writes, reads, queries and aggregates models on the in-memory MongoDB."""
    async with bsonic.testing.memory_client() as client:
        await client.ensure_indexes(User)
        users = client.model(User)
        ada = await users.create(User(email="ada@example.com", name="Ada", address=Address(city="London")))
        await ada.increment(User.visits)
        ada.tags = {"admin"}
        await ada.save()
        await User.create(client, email="grace@example.com", name="Grace", address=Address(city="Arlington"))
        refused: bsonic.UniqueConstraintError | None = None
        try:
            await users.create(User(email="ada@example.com", name="Imposter"))
        except bsonic.UniqueConstraintError as error:
            refused = error
        assert refused is not None, "a duplicate email was stored"
        assert refused.field == "email", refused.field
        found = await users.find(User.visits >= 1).sort(User.name).all()
        assert [(user.name, user.visits, user.tags) for user in found] == [("Ada", 1, {"admin"})], found
        assert await users.get(ada.id) == ada
        cities = await User.aggregate(client).group(User.address.city, users=bsonic.count()).all()
        assert sorted((row["_id"], row["users"]) for row in cities) == [("Arlington", 1), ("London", 1)], cities


def main(argv: list[str]) -> None:
    assert bsonic.__version__ == _core.CORE_VERSION, (_core.CORE_VERSION, bsonic.__version__)
    # The wheel is the one built for this interpreter (version-specific, not abi3).
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    assert (_core.__file__ or "").endswith(f"_core{suffix}"), (_core.__file__, suffix)
    # Free-threaded interpreters keep running without the GIL: an extension that needs it would
    # turn it back on when imported.
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    if free_threaded and sys.version_info >= (3, 13):  # free-threaded builds start at 3.13
        assert not sys._is_gil_enabled(), "importing bsonic turned the GIL on"
    running = f"{sys.version_info.major}.{sys.version_info.minor}{'t' if free_threaded else ''}"
    if argv:
        assert running == argv[0], f"the smoke test of the Python {argv[0]} wheel runs on Python {running}"
    # What type checkers and agents read ships with the package.
    package = resources.files("bsonic")
    for name in ("py.typed", "_core.pyi", "AGENT_GUIDE.md"):
        assert package.joinpath(name).is_file(), f"the wheel lacks bsonic/{name}"
    # The `bsonic` command is installed, and prints the version and the usage guide.
    command = Path(sysconfig.get_path("scripts"), "bsonic.exe" if sys.platform == "win32" else "bsonic")
    assert command.is_file(), f"the wheel did not install the bsonic command ({command})"
    version = subprocess.run([command, "version"], capture_output=True, text=True, check=True).stdout
    assert version.startswith(f"bsonic {bsonic.__version__} "), version
    guide = subprocess.run(
        [sys.executable, "-I", "-m", "bsonic", "guide"], capture_output=True, encoding="utf-8", check=True
    ).stdout
    assert guide == package.joinpath("AGENT_GUIDE.md").read_text(encoding="utf-8"), guide[:200]
    asyncio.run(models())
    if free_threaded and sys.version_info >= (3, 13):
        assert not sys._is_gil_enabled(), "using bsonic turned the GIL on"
    python = sys.version.split()[0] + ("t, without the GIL" if free_threaded else "")
    print(f"bsonic {bsonic.__version__} OK on {platform.system()} {platform.machine()} Python {python}")


if __name__ == "__main__":
    main(sys.argv[1:])
