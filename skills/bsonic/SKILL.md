---
name: bsonic
description: Build MongoDB data access in Python with bsonic (typed async ORM with a Rust core) - models, repositories, typed queries and updates, unique fields and indexes, version checks, batches, transactions, aggregations, change streams, tests with the in-memory MongoDB. Use when code imports bsonic or a Python service that uses bsonic needs to read or write MongoDB.
---

# Using bsonic

Before writing code, read the full usage guide that ships with the installed version:

```bash
uv run bsonic guide        # or: python -m bsonic guide
```

It is authoritative for the installed version; this skill only summarizes it.

## Non-negotiables

1. One `bsonic.Client` per process, created after `fork()`, shared, and closed at shutdown
   (`async with client:`). Tests use `bsonic.testing.memory_client()`. Environments sharing a
   deployment use `Client(collection_prefix="dev_")` or their own database (in the connection
   string, or `default_database=`), not per-environment names in models.
2. Models subclass `bsonic.Model` (or `bsonic.PydanticModel`) with `collection="..."`; fields are
   `Attr[T]` with `field(...)` (defaults in `field(default=...)`); embedded documents subclass
   `bsonic.Document`; automatic fields use `bsonic.created_at()`, `updated_at()`, `version()`,
   `ttl()`; the id is `id` (stored as `_id`), redeclared with `bsonic.id_field()`.
3. All access goes through the model's classmethods (`User.create(client, ...)`,
   `User.get(client, id)`, `User.find(client, ...)`, `User.aggregate(client)`), the client's
   repository (`client.model(User)`) or a `bsonic.Repository[User]` subclass with domain methods.
   Instances a repository read or wrote write themselves: `await user.save()`,
   `await user.update(*actions)`, `await user.increment(User.visits)`, `await user.delete()`.
   The client of model calls is optional: with one client per process,
   `bsonic.set_default_client(client)` where it is created (a web framework's lifespan; clear it
   with `None` before closing the client), and `with bsonic.use(client):` per test; then
   `await User.get(user_id)`. A client passed explicitly always wins; code with several clients
   passes them, and `run_transaction` functions pass their session.
4. Pick the write that states the intent: `create` (new only), `save` (what changed, version
   checked), `update` with typed actions (`User.visits.increment()`), `put` (replace), `delete`;
   `get_or_create` for find-or-insert on a unique key. `condition=` for business rules.
5. Conditions are typed paths (`User.age >= 18`, `&`, `|`, `~`), never dicts built from input.
   Values from requests go into typed conditions and actions, which check them by the field and
   compare with `$eq`; with collections of dicts, `{"$eq": value}` and `{"$literal": value}`.
   Sort or filter keys chosen by API clients go through `bsonic.path(Model, name, allow=(...))`.
   `bsonic.raw_filter/raw_update/raw_pipeline` only for what typed paths cannot say, reviewed.
6. Declare indexes on models (`field(unique=True)`, `field(index=True)`, `bsonic.Index(...)`) and
   run `await client.ensure_indexes(*models)` as a deployment step (and in test fixtures). A
   unique field without its index is not unique.
7. Paginate API results with keyset pages (`query.page_size(n).page()`, `.after(cursor)`), never
   `skip()`; never trust cursors for authorization. `all()` only for bounded results.
8. Multi-document invariants go in `async with client.transaction() as tx:` (model writes,
   `tx.check()` for documents read but not written) or `client.run_transaction(fn)` (reads and
   decisions inside; no side effects in `fn`: it may run again). Both need a replica set.
9. Catch specific errors: `DocumentNotFoundError`, `DocumentAlreadyExistsError`,
   `UniqueConstraintError` (`.field`, `.value`), `VersionConflictError` (refresh and retry),
   `ConditionalCheckFailedError`, `TransactionCanceledError`, `BatchWriteError` (`.failed`),
   `ValidationError` (`.errors`), and `WriteOutcomeUnknownError` for a write that may have been
   applied: read back before writing again, never repeat an increment blindly.
10. Never log document contents; use events (`client.on(...)`), `bsonic.collect()`, middleware
    and OpenTelemetry for observability. Error messages leave values out, so logging `str(error)`
    is safe.

## Skeleton

```python
from datetime import datetime

import bsonic
from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True, validators=(str.lower,))
    name: Attr[str] = field(min_length=1)
    visits: Attr[int] = field(default=0, ge=0)
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


class UserRepository(bsonic.Repository[User]):
    async def by_email(self, email: str) -> User | None:
        return await self.find(User.email == email.lower()).first()


async def main() -> None:
    async with bsonic.Client("mongodb://localhost:27017/app") as client:
        await client.ensure_indexes(User)  # a deployment step
        users = UserRepository(client)
        user = await users.create(User(email="ada@example.com", name="Ada"))
        user.name = "Ada Lovelace"
        await user.save()  # through UserRepository, with the version check
```

## Tests

```python
import pytest

import bsonic
from bsonic import testing


@pytest.fixture
async def client():
    async with testing.memory_client() as client:
        await client.ensure_indexes(User)
        yield client


async def test_emails_are_unique(client: bsonic.Client) -> None:
    await User.create(client, email="ada@example.com", name="Ada")
    with pytest.raises(bsonic.UniqueConstraintError):
        await User.create(client, email="ADA@example.com", name="Bob")
```

The in-memory MongoDB refuses what it does not implement (change streams, collations,
`$lookup` with a pipeline, text and geospatial queries, ...) with `UnsupportedFeatureError`:
test those against a server.
