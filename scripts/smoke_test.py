"""Smoke test for an installed wheel: standard library and bsonic only, no network.

    python -I scripts/smoke_test.py [3.14t]

The release workflow runs it against every wheel on every platform. The optional argument is the
interpreter the wheel was built for (``3.12``, ``3.14t``): the test fails on another one, so that
an environment created with the wrong interpreter cannot pass for that wheel's test.

Besides importing the native module, it checks what the wheel ships (``py.typed``, the stubs, the
usage guide and the ``bsonic`` command) and writes, reads, queries and aggregates models on the
in-memory MongoDB, which exercises the native module's encoding, decoding, query engine and
asyncio bridge without a server. A second pass touches each larger feature once: references,
partial and raw reads, ``distinct()`` and ``ids()``, stored properties, epoch-millisecond
datetimes, the default client and the rules across fields that ``update()`` runs.
"""

from __future__ import annotations

import asyncio
import platform
import subprocess
import sys
import sysconfig
from datetime import datetime  # noqa: TC003 (models read their annotations at run time)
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


class Customer(bsonic.Model, collection="customers"):
    name: Attr[str]
    country: Attr[str] = field(default="SE")


class Purchase(bsonic.Model, collection="purchases"):
    customer: Attr[bsonic.Ref[Customer]]
    title: Attr[str]
    seen: Attr[datetime] = field(default_factory=bsonic.EpochMillisCodec.now, codec=bsonic.EpochMillisCodec())

    @bsonic.stored
    def slug(self) -> str:
        return self.title.lower().replace(" ", "-")


class Booking(bsonic.Model, collection="bookings"):
    starts: Attr[int]
    ends: Attr[int]

    @bsonic.validator
    def ends_after_start(self) -> None:
        if self.ends <= self.starts:
            raise ValueError("ends must be after starts")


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


async def features() -> None:
    """Touches what 0.2.0 adds to 0.1.0: references, partial reads, stored properties and more."""
    async with bsonic.testing.memory_client() as client:
        ada = await Customer.create(client, name="Ada")
        grace = await Customer.create(client, name="Grace", country="US")
        # References, fetched one at a time and many at once.
        first = await Purchase.create(client, customer=bsonic.Ref(ada), title="First Edition")
        await Purchase.create(client, customer=bsonic.Ref(grace), title="Second Edition")
        bought = await client.model(Purchase).get_or_raise(first.id)
        assert await bought.customer.fetch() == ada
        purchases = await Purchase.find(client).sort(Purchase.title).all()
        customers = await bsonic.fetch_refs(purchases, Purchase.customer)
        assert [customers[item.customer].name for item in purchases] == ["Ada", "Grace"], customers
        # A stored property and an epoch-millisecond datetime, with "now" to the millisecond.
        assert first.slug == "first-edition", first.slug
        assert (await Purchase.find(client, Purchase.slug == "first-edition").one()).id == first.id
        assert first.seen.microsecond % 1000 == 0, first.seen
        assert first.seen.tzinfo is not None, first.seen
        stored = await Purchase.find(client).raw().first()
        assert stored is not None
        assert isinstance(stored["seen"], int), stored
        assert await Purchase.find(client, Purchase.seen <= bsonic.EpochMillisCodec.now()).count() == 2
        # distinct(), ids(), partial and raw reads.
        assert sorted(await Customer.find(client).distinct(Customer.country)) == ["SE", "US"]
        assert sorted(await Customer.find(client).ids()) == sorted([ada.id, grace.id])
        (partial,) = await Customer.find(client, Customer.name == "Ada").only(Customer.name).all()
        assert partial.name == "Ada"
        assert partial.id == ada.id
        try:
            _ = partial.country
        except bsonic.FieldNotLoadedError:
            pass
        else:
            raise AssertionError("a field that only() left out was readable")
        # The default client: model calls without passing it.
        with bsonic.use(client):
            assert await Customer.find(Customer.name == "Grace").count() == 1
        # update() of sets runs the rules across fields, and refuses what breaks them.
        stay = await Booking.create(client, starts=1, ends=5)
        bookings = client.model(Booking)
        await bookings.update(stay, Booking.ends.set(9))
        refused: bsonic.ValidationError | None = None
        try:
            await bookings.update(stay, Booking.ends.set(0))
        except bsonic.ValidationError as error:
            refused = error
        assert refused is not None, "an update that broke a rule was sent"
        assert (await bookings.get_or_raise(stay.id)).ends == 9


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

    def guide_page(*arguments: str) -> str:
        return subprocess.run(
            [sys.executable, "-I", "-m", "bsonic", "guide", *arguments],
            capture_output=True,
            encoding="utf-8",
            check=True,
        ).stdout

    usage = package.joinpath("AGENT_GUIDE.md").read_text(encoding="utf-8")
    assert guide_page("usage") == usage
    assert guide_page().endswith(usage), "a bare `bsonic guide` prints the usage guide, as 0.2.0 did"
    # The guides, the reference, the skill and the maps ship too, and `bsonic guide` lists and prints them.
    pages = guide_page("--list")
    for name, heading in (
        ("patterns", "# Application patterns"),
        ("errors", "# Errors"),
        ("skill", "---\nname: bsonic"),
        ("llms", "# bsonic"),
        ("index", "# bsonic documentation"),
    ):
        assert f"\n  {name} " in pages, pages
        assert guide_page(name).startswith(heading), (name, guide_page(name)[:100])
    assert guide_page("patterns#soft-deletes").startswith("## Soft deletes"), guide_page("patterns#soft-deletes")[:100]
    assert "](../" not in guide_page("modeling"), "a link of a shipped page still leads to the repository's files"
    asyncio.run(models())
    asyncio.run(features())
    if free_threaded and sys.version_info >= (3, 13):
        assert not sys._is_gil_enabled(), "using bsonic turned the GIL on"
    python = sys.version.split()[0] + ("t, without the GIL" if free_threaded else "")
    print(f"bsonic {bsonic.__version__} OK on {platform.system()} {platform.machine()} Python {python}")


if __name__ == "__main__":
    main(sys.argv[1:])
