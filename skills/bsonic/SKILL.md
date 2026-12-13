---
name: bsonic
description: Build MongoDB data access in Python with bsonic (typed async ODM with a Rust core) - models, repositories, typed queries and updates, unique fields and indexes, version checks, batches, transactions, aggregations, change streams, tests with the in-memory MongoDB. Use when code imports bsonic or a Python service that uses bsonic needs to read or write MongoDB.
---

# Using bsonic

Before writing code, read the full usage guide that ships with the installed version:

```bash
uv run bsonic guide        # or: python -m bsonic guide
uv run bsonic guide --list # the other pages that ship with the package
```

It is authoritative for the installed version; this skill only summarizes it. Its section 18 has the
recipes of a web application (FastAPI, soft delete, versions from a client, filters and pages from
query parameters, a job claim, GridFS, GraphQL, tests). The guides, the reference and this skill
ship in the package too: `bsonic guide patterns`, `bsonic guide errors`, and
`bsonic guide patterns#soft-deletes` for one section. The usage guide is long: read its section 1,
then the sections a task needs (`bsonic guide usage#4-queries-and-paths`; its contents table lists
each command).

## Non-negotiables

1. One `bsonic.Client` per process, created after `fork()`, shared, and closed at shutdown
   (`async with client:`). Tests use the pytest plugin (`bsonic.testing.pytest`). Environments sharing a
   deployment use `Client(collection_prefix="dev_")` or their own database (in the connection
   string, or `default_database=`), not per-environment names in models.
2. Models subclass `bsonic.Model` (or `bsonic.PydanticModel`) with `collection="..."`; fields are
   `Attr[T]` with `field(...)` (defaults in `field(default=...)`); embedded documents subclass
   `bsonic.Document`; automatic fields use `bsonic.created_at()`, `updated_at()`, `version()`,
   `ttl()`; the id is `id` (stored as `_id`), redeclared with `bsonic.id_field()`, or another
   field made the id (`sku: Attr[str] = bsonic.id_field()`; a field named `id` is then an ordinary one).
3. All access goes through the model's classmethods (`User.create(client, ...)`,
   `User.get(client, id)`, `User.get_or_raise(client, id)`, `User.find(client, ...)`,
   `User.find_one(client, ...)`, `User.aggregate(client)`), the client's repository (`client.model(User)`, for every other
   operation: `delete(id)`, ...; its `create()` takes an instance) or a `bsonic.Repository[User]` subclass with domain methods (name it with `repository=` in the
   model's class keywords, and `client.model(User)` and `User.find()` use it).
   Instances a repository read or wrote write themselves: `await user.save()`,
   `await user.update(*actions)`, `await user.increment(User.visits)`, `await user.delete()`.
   The client of model calls is optional: with one client per process,
   `bsonic.set_default_client(client)` where it is created (a web framework's lifespan; clear it
   with `None` before closing the client), and `with bsonic.use(client):` per test; then
   `await User.get(user_id)`. A client passed explicitly always wins; code with several clients
   passes them, and `run_transaction` functions pass their session, also first to the writes of an
   instance read outside it (`await user.save(session)`, `put`, `update(session, ...)`, `delete`,
   `refresh`), which otherwise run outside the transaction. A model's own `delete()` (or `save()`,
   `refresh()`) override keeps that client first: `async def delete(self, client=None, /, *, soft=False, **options)`.
4. Pick the write that states the intent: `create` (new only), `save` (what changed, version
   checked), `update` with typed actions (`User.visits.increment()`), `put` (replace), `delete`;
   `get_or_create` for find-or-insert on a unique key. `condition=` for business rules (rules across
   fields, `@bsonic.validator`, guard `create`/`save`/`put` and an instance's `update()` of
   `set()`/`remove()` actions only, not increments and other actions or writes by id or filter).
5. On a `PydanticModel` a class attribute is a plain value to type checkers: write
   `bsonic.attr(Task.status) == "done"` and `bsonic.Ref(Project, project_id)` (a bare id runs and
   pyright refuses it), and `bsonic.attr()` wherever a path goes (`fetch()`, `through=`,
   `lookup()`, `group()`, `bsonic.sum(...)`, `sort()`). `bsonic.strawberry` takes `PydanticModel`s;
   `refs=` makes references objects, a native target with a type written by hand and its builder
   (`refs={"venue": (VenueType, VenueType.of)}`); convert with `bsonic.strawberry.from_pydantic(Type,
   doc)` and `to_pydantic(obj, Model)`, which type checkers type (the methods are seen by none). Conditions are typed paths (`User.age >= 18`, `&`, `|`, `~`), never dicts built from input.
   Values from requests go into typed conditions and actions, which check them by the field and
   compare with `$eq`; with collections of dicts, `{"$eq": value}` and `{"$literal": value}`.
   Sort or filter keys chosen by API clients go through `bsonic.path(Model, name, allow=(...))`.
   `bsonic.raw_filter/raw_update/raw_pipeline` only for what typed paths cannot say, reviewed.
6. Declare indexes on models (`field(unique=True)`, `field(index=True)`, `bsonic.Index(...)`; on a
   `PydanticModel`, `name: ClassVar[bsonic.Index] = bsonic.Index(...)`, which pydantic's mypy plugin
   needs) and run `await client.ensure_indexes(*models)` as a deployment step (and in test
   fixtures). A unique field without its index is not unique.
7. Paginate API results with keyset pages (`query.page_size(n).page()`, `.after(cursor)`;
   `query.pages()` for every page), never `skip()`; never trust cursors for authorization. `all()` only for bounded results.
8. Multi-document invariants go in `async with client.transaction() as tx:` (model writes,
   `tx.check()` for documents read but not written) or `client.run_transaction(fn)` (reads and
   decisions inside; no side effects in `fn`: it may run again). Both need a replica set.
9. Catch specific errors: `DocumentNotFoundError`, `DocumentAlreadyExistsError`,
   `UniqueConstraintError` (`.field`, `.value`), `VersionConflictError` (refresh and retry),
   `ConditionalCheckFailedError`, `TransactionCanceledError`, `BatchWriteError` (`.failed`),
   `InvalidCursorError` (a cursor from a request),
   `ValidationError` (`.errors`), and `WriteOutcomeUnknownError` for a write that may have been
   applied: read back before writing again, never repeat an increment blindly.
10. Never log document contents; use events (`client.on(...)`), `bsonic.collect()`, middleware
    and OpenTelemetry for observability. Error messages leave values out, so logging `str(error)`
    is safe.
11. Files stored in MongoDB go in a GridFS bucket (`client.gridfs("avatars")`): upload a file or an
    async iterator of its bytes (`await bucket.upload(name, source)`) and stream downloads
    (`async for chunk in bucket.download(file_id)`) rather than holding whole files; a model keeps
    the id in an `Attr[bsonic.ObjectId]` field. A document that owns its file says so,
    `field(owns_files="avatars")`: every delete of the model layer, a delete rule's cascade too,
    deletes the files of the documents it deletes once it is applied (`bsonic guide
    gridfs#files-and-models`). Don't delete such files in an `after_delete` hook: hooks run for
    writes of instances only, never for writes by id or filter, nor for a cascade's documents
    unless its rule says `hooks=True` (which reads them whole).

## Skeleton

<!-- check: alone -->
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

Enable the opt-in plugin and let it make the clients: no fixtures for clients, databases or
indexes, and no calls "to make sure a collection exists".

<!-- check: script -->
```python
# conftest.py (the root of the tests)
pytest_plugins = ["bsonic.testing.pytest"]
```

```toml
# pyproject.toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
bsonic_use = true                        # every test runs inside bsonic.use(its client)
bsonic_index_modules = ["myapp.models"]  # their indexes are ensured for each test
```

<!-- check-setup
import pytest

import bsonic
from bsonic import Attr, field


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str]
-->
<!-- check: script -->
```python
async def test_emails_are_unique() -> None:  # a fresh in-memory MongoDB for each test
    await User.create(email="ada@example.com", name="Ada")
    with pytest.raises(bsonic.UniqueConstraintError):
        await User.create(email="ada@example.com", name="Bob")
```

`bsonic_client` and `bsonic_use` are the fixtures (a test that needs the client takes one);
`--bsonic-uri` or `BSONIC_TEST_URI` runs the same tests on a server, each in a database it finds as new.
`client.ensure_indexes()` with no models takes every model defined so far.

The in-memory MongoDB answers change streams as a replica set does (with resume tokens of its
own), and refuses what it does not implement (collations, `$lookup` with a pipeline, text search,
`near()`, ...) with `UnsupportedFeatureError`: test those against a server.
