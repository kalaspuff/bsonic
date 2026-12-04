"""Quickstart: connect, index, insert, query, update and delete documents.

Run against a local server: uv run python examples/quickstart.py
(``python scripts/mongodb.py run -- uv run python examples/quickstart.py`` starts one for it).
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime

import bsonic


async def main(client: bsonic.Client | None = None, database: str = "bsonic_examples") -> list[str]:
    """Runs on ``BSONIC_TEST_URI`` (else a local server) unless a client is given."""
    async with client or bsonic.Client(os.environ.get("BSONIC_TEST_URI", "mongodb://localhost:27017")) as db:
        users = db[database]["users"]
        await users.create_index("email", unique=True)

        ada = await users.insert_one({"email": "ada@example.com", "name": "Ada", "joined": datetime.now(UTC)})
        print(f"inserted {ada.inserted_id}")  # an ObjectId; the dict passed in is not changed
        await users.insert_many(
            [
                {"email": "grace@example.com", "name": "Grace", "logins": 3},
                {"email": "edsger@example.com", "name": "Edsger", "logins": 7},
            ]
        )

        # Filters are MongoDB's syntax. A value from user input goes in {"$eq": ...}, so that a
        # dict such as {"$ne": None} from a request body is compared, never run as an operator.
        email = "ada@example.com"
        found = await users.find_one({"email": {"$eq": email}}, projection=["name"])
        print(f"found {found}")

        await users.update_one({"_id": ada.inserted_id}, {"$set": {"name": "Ada Lovelace"}, "$inc": {"logins": 1}})
        active = users.find({"logins": {"$gte": 1}}, sort={"logins": -1}, limit=10)
        names = [user["name"] async for user in active]
        print(f"active users, most logins first: {names}")

        try:
            await users.insert_one({"email": "ada@example.com"})
        except bsonic.DuplicateKeyError as error:
            print(f"refused: {error.index_name} is unique")

        deleted = await users.delete_many({"logins": {"$lt": 5}})
        print(f"deleted {deleted.deleted_count}; {await users.count_documents()} left")
        await users.drop()
        return names


if __name__ == "__main__":
    asyncio.run(main())
