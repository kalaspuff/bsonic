"""Models: indexes, create, read, query, page, save with a version check, update atomically, batches.

Run against a local server: uv run python examples/models.py
(``python scripts/mongodb.py run -- uv run python examples/models.py`` starts one for it).
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from typing import Any

import bsonic
from bsonic import Attr, field


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str]


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    name: Attr[str] = field(min_length=1)
    age: Attr[int | None] = field(default=None, ge=0)
    visits: Attr[int] = field(default=0, ge=0, le=1000)
    tags: Attr[list[str]] = field(default_factory=list, max_length=10)
    address: Attr[Address | None] = field(default=None)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    by_age_newest = bsonic.Index("age", bsonic.desc("created_at"))


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> dict[str, Any]:
    """Runs on ``BSONIC_TEST_URI`` (else a local server) unless a client is given.

    Models are stored in the client's default database: ``Client(default_database=...)``, else
    the connection string's (``mongodb://host/app``).
    """
    uri = os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")
    async with client or bsonic.Client(uri, default_database=database) as app:
        users = app.model(User)  # the repository of User on this client: the same one on every call
        # A deployment step in an application: creates the indexes the models declare and lack.
        report = await app.ensure_indexes(User)

        ada = await User.create(app, email="ada@example.com", name="Ada", age=36)
        try:
            await User.create(app, email="ADA@example.com", name="Another Ada")
        except bsonic.UniqueConstraintError as error:
            print(f"{error.field} is taken")  # the value is in error.value, never in the message
        grace, created = await users.get_or_create(User.email == "grace@example.com", name="Grace", age=85)
        assert created
        await grace.update(User.tags.append(["navy"]))
        # Batches: one request, and an outcome for each write.
        batched = await users.batch_create(
            [User(email=f"user{number}@example.com", name=f"User {number}", age=20 + number) for number in range(4)]
        )
        failures: list[str] = []
        try:
            async with app.batch_writer() as batch:  # writes of any models, sent as the block ends
                batch.update(grace, User.visits.increment())
                batch.create(User(email="grace@example.com", name="Grace again"))
        except bsonic.BatchWriteError as error:  # not atomic: the update was made
            failures.extend(f"{failed.kind}: {type(failed.error).__name__}" for failed in error.failed)
            batched += error.result

        # Instances that a repository read or wrote write themselves. save() sends $set and $unset
        # of what changed, and only if nobody wrote the document since it was read.
        ada.name = "Ada Lovelace"
        ada.address = Address(street="St James's Square", city="London")
        await ada.save()

        earlier = await users.get_or_raise(ada.id)
        await ada.increment(User.visits)  # {"$inc": {"visits": 1}}: ada holds the stored result
        earlier.age = 37
        try:
            await earlier.save()
        except bsonic.VersionConflictError:
            print("written by another writer since it was read: read it again and apply the change again")
            await earlier.refresh()
            earlier.age = 37
            await earlier.save()

        # A guard keeps visits within le=1000 on the server, where the stored value is.
        try:
            await users.update(ada.id, User.visits.increment(1000))
        except bsonic.ValidationError as error:
            print(f"refused: {error}")

        # A condition: the write changes nothing unless the document meets it.
        try:
            await users.update(ada.id, User.tags.append(["regular"]), condition=User.visits >= 10)
        except bsonic.ConditionalCheckFailedError as error:
            print(f"not yet: {error.document.visits} visits")

        # Typed queries: values are checked by their fields, and compared, never run as operators.
        oldest = await users.find(User.age >= 21).sort(User.age.desc()).first()
        londoners = await users.find(User.address.city == "London").count()
        async for user in users.find(User.age < 30).sort(User.age):  # the next batch is read ahead
            print(f"{user.name} is {user.age}")

        # Pages for API clients: the cursor is opaque text that continues after the last document.
        by_name = users.find().sort(User.name).page_size(4)
        page = await by_name.page()
        pages = [[user.name for user in page]]
        while page.cursor is not None:
            page = await by_name.after(page.cursor).page()
            pages.append([user.name for user in page])

        removed = await users.delete_many(User.age < 22)
        stored = await users.get_or_raise(ada.id)
        await users.collection.drop()
        return {
            "oldest": oldest.name if oldest else None,
            "londoners": londoners,
            "pages": pages,
            "removed": removed,
            "ada": (stored.name, stored.age, stored.visits, stored.tags),
            "indexes": sorted(entry.name for entry in report.created),
            "batched": (batched.created, batched.updated, failures),
        }


if __name__ == "__main__":
    asyncio.run(main())
